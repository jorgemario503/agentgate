"""Authorize Codex terminal commands for the current turn."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import signal
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from core import approvals
from core.config import BLOCKED_PATTERNS
from core.tools.sandbox import sandbox_command
from runners.base import PlatformConfig, check_blocked


_MAX_REQUEST_BYTES = 1024 * 1024
_APPROVAL_CHUNK_CHARS = 2000
_TERMINAL_OUTPUT_BYTES = 24_000
TERMINAL_TIMEOUT_SECONDS = 120
_TERMINAL_ENV = {
    "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SSH_AUTH_SOCK",
    "TERM", "TMPDIR", "TZ", "USER", "XDG_CONFIG_HOME",
}


@asynccontextmanager
async def approval_bridge(thread_id: str, workspace: Path, platform: PlatformConfig, post_fn, *,
                          additional_dirs: tuple[str, ...] = (), restrict_cwd: bool = True,
                          sandbox_executable: str | None = None):
    """Expose a private turn endpoint for approvals and questions."""
    token = secrets.token_urlsafe(32)
    clients: set[asyncio.Task] = set()
    roots = (workspace, *(Path(path).resolve() for path in additional_dirs))

    async def handle(reader, writer):
        task = asyncio.current_task()
        clients.add(task)
        reply = b"deny\n"
        try:
            async with asyncio.timeout(5):
                request = json.loads(await reader.readline())
            if secrets.compare_digest(request["token"], token):
                async def authorize(description, action):
                    if approvals.is_auto_approved(thread_id):
                        return True
                    return await _ask_for_action(reader, thread_id, platform, post_fn, description, action)

                if "question" in request:
                    question = request["question"]
                    if (
                        isinstance(question, str) and question.strip() and len(question) <= 2000
                        and not check_blocked(question, BLOCKED_PATTERNS)
                    ):
                        answer = await _while_connected(reader, approvals.request_answer(
                            thread_id, question.strip(), post_fn, session_store=platform.session_store,
                        ))
                        reply = json.dumps({"answer": answer}).encode() + b"\n"
                else:
                    terminal = request["terminal"]
                    command = terminal["command"]
                    cwd, error = await _authorize_shell(
                        command, terminal["cwd"], roots, authorize, thread_id, platform,
                        restrict_cwd=restrict_cwd or sandbox_executable is not None,
                        description=("Run a Codex command in the workspace sandbox?" if sandbox_executable
                                     else "Run a Codex terminal command on the AgentGate host?"),
                    )
                    if cwd is not None:
                        result = await _while_connected(reader, _run_terminal(command, cwd, roots, sandbox_executable))
                        reply = json.dumps(result).encode() + b"\n"
                    else:
                        reply = json.dumps({"error": error}).encode() + b"\n"
        except (KeyError, AttributeError, OSError, ValueError, TypeError, RuntimeError):
            pass
        finally:
            try:
                writer.write(reply)
                with suppress(OSError):
                    await writer.drain()
            finally:
                writer.close()
                clients.discard(task)

    with TemporaryDirectory(prefix="agentgate-codex-", dir="/tmp") as directory:
        turn_dir = Path(directory).resolve()
        path = str(turn_dir / "approval")
        server = await asyncio.start_unix_server(handle, path, limit=_MAX_REQUEST_BYTES)
        try:
            yield {
                "AGENTGATE_CODEX_APPROVAL_SOCKET": path,
                "AGENTGATE_CODEX_APPROVAL_TOKEN": token,
            }
        finally:
            server.close()
            active = tuple(clients)
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
            await server.wait_closed()


async def _run_terminal(command: str, cwd: Path, roots: tuple[Path, ...], sandbox_executable: str | None) -> dict:
    argv = ["/bin/bash", "-c", command]
    if sandbox_executable is not None:
        with sandbox_command(sandbox_executable, roots, argv) as (args, env):
            return await _execute(args, cwd, env)
    env = {key: value for key, value in os.environ.items() if key in _TERMINAL_ENV}
    return await _execute(argv, cwd, env)


async def _execute(argv: list[str], cwd: Path, env: dict[str, str]) -> dict:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, start_new_session=True, env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
    except OSError:
        return {"error": "Could not start the terminal command in the approved directory."}

    output = bytearray()
    truncated = False
    timed_out = False
    try:
        async with asyncio.timeout(TERMINAL_TIMEOUT_SECONDS):
            while chunk := await process.stdout.read(8192):
                remaining = _TERMINAL_OUTPUT_BYTES - len(output)
                output.extend(chunk[:remaining])
                truncated |= len(chunk) > remaining
            await process.wait()
    except TimeoutError:
        timed_out = True
    finally:
        # End any remaining children on timeout, turn cancellation, or shell exit.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        # Drain any unread subprocess output so pipe backpressure cannot delay wait().
        with suppress(TimeoutError):
            async with asyncio.timeout(2):
                while await process.stdout.read(8192):
                    pass
                await process.wait()
    return {
        "exit_code": process.returncode,
        "output": output.decode(errors="replace"),
        "truncated": truncated,
        "timed_out": timed_out,
    }


async def _ask_for_action(reader, thread_id, platform: PlatformConfig, post_fn,
                          description: str, action: str) -> bool | None:
    async def post_approval(message):
        preview = action.replace("```", "``\u200b`")
        await post_fn(f"{message}\n\n```\n{preview}\n```")

    async def post_details():
        total = (len(action) + _APPROVAL_CHUNK_CHARS - 1) // _APPROVAL_CHUNK_CHARS
        for part, start in enumerate(range(0, len(action), _APPROVAL_CHUNK_CHARS), 1):
            preview = action[start:start + _APPROVAL_CHUNK_CHARS].replace("```", "``\u200b`")
            await post_fn(f"Approval details ({part}/{total}). Wait for the approval prompt.\n```\n{preview}\n```")

    multipart = len(action) > _APPROVAL_CHUNK_CHARS
    return await _while_connected(reader, approvals.request(
        thread_id, description, post_fn if multipart else post_approval, platform.reply_hint,
        session_store=platform.session_store, before_prompt=post_details if multipart else None,
    ))


async def _while_connected(reader, operation):
    task = asyncio.create_task(operation)
    disconnected = asyncio.create_task(reader.read(1))
    try:
        await asyncio.wait((task, disconnected), return_when=asyncio.FIRST_COMPLETED)
        return None if disconnected.done() else task.result()
    finally:
        task.cancel()
        disconnected.cancel()
        await asyncio.gather(task, disconnected, return_exceptions=True)


async def _authorize_shell(command, workdir, roots, authorize, thread_id, platform: PlatformConfig, *,
                           restrict_cwd=True, description="Run a Codex shell command?") -> tuple[Path | None, str | None]:
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        return None, "Terminal command was blocked because the command was invalid."

    def audit(decision, reason=None):
        payload = {
            "tool": "Bash", "decision": decision,
            "command_sha256": hashlib.sha256(command.encode()).hexdigest(),
        }
        if reason is not None:
            payload["reason"] = reason
        platform.session_store.append_audit_log(thread_id, "tool_call", payload)

    if check_blocked(command, BLOCKED_PATTERNS):
        audit("blocked", "command_policy")
        return None, "Terminal command was blocked by command policy."

    try:
        supplied = Path(workdir)
        cwd = supplied.resolve(strict=True)
    except (OSError, ValueError, TypeError, RuntimeError):
        audit("blocked", "invalid_working_directory")
        return None, "Terminal command was blocked because the working directory could not be resolved."
    if not supplied.is_absolute():
        audit("blocked", "invalid_working_directory")
        return None, "Terminal command requires an absolute working directory."
    if restrict_cwd and not any(cwd.is_relative_to(root) for root in roots):
        audit("blocked", "working_directory_outside_roots")
        return None, "Terminal command was blocked because its working directory is outside the session workspace and ADDITIONAL_DIRS."
    if not cwd.is_dir():
        audit("blocked", "invalid_working_directory")
        return None, "Terminal command was blocked because the working directory is not a directory."

    action = f"Working directory: {cwd}\n{command}"
    allowed = await authorize(description, action)
    if allowed is None:
        audit("deny", "client_disconnected")
        return None, "The terminal client disconnected while waiting for approval."
    if not allowed:
        audit("deny")
        return None, "Terminal approval was declined or expired."
    if supplied.resolve() != cwd or not cwd.is_dir():
        audit("deny", "working_directory_changed")
        return None, "The working directory changed during approval."
    audit("allow")
    return cwd, None
