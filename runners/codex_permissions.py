"""Authorize Codex terminal commands and native patches for the current turn."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shlex
import signal
import stat
import tomllib
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from core import approvals
from core.config import APPROVAL_TIMEOUT_SECONDS, BLOCKED_PATTERNS
from runners.base import PlatformConfig, check_blocked


_PATH_HEADERS = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
_PROTECTED_DIRS = {".agents", ".codex", ".git"}
_MAX_REQUEST_BYTES = 1024 * 1024
_APPROVAL_CHUNK_CHARS = 2000
_TERMINAL_OUTPUT_BYTES = 24_000
TERMINAL_TIMEOUT_SECONDS = 120
_TERMINAL_ENV = {
    "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SSH_AUTH_SOCK",
    "TERM", "TMPDIR", "TZ", "USER", "XDG_CONFIG_HOME",
}
_REQUIREMENTS = Path("/etc/codex/requirements.toml")
_HOOK_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/codex_permission_hook.py"


def _trusted_file(path: Path) -> bool:
    resolved = path.resolve(strict=True)
    return resolved.is_file() and all(
        (info := entry.stat()).st_uid == 0
        and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        for entry in {path, *path.parents, resolved, *resolved.parents}
    )


def require_managed_hook() -> None:
    """Check the fail-closed host policy before exposing writable native tools."""
    try:
        if _trusted_file(_REQUIREMENTS):
            config = tomllib.loads(_REQUIREMENTS.read_text())
            features = config["features"]
            hooks = config["hooks"]
            managed_dir = Path(hooks["managed_dir"])
            helper = managed_dir / _HOOK_SCRIPT.name
            group, = hooks["PreToolUse"]
            handler, = group["hooks"]
            if (
                config["allow_managed_hooks_only"] is True
                and features["hooks"] is True
                and features["shell_tool"] is True
                and features["unified_exec"] is False
                and group["matcher"] == "^(Bash|apply_patch)$"
                and handler["type"] == "command"
                and handler["onFailure"] == "block"
                and handler.get("async", False) is False
                and handler["timeout"] > APPROVAL_TIMEOUT_SECONDS
                and managed_dir.is_absolute()
                and shlex.split(handler["command"]) == ["/usr/bin/python3", "-I", str(helper)]
                and _trusted_file(helper)
                and helper.read_bytes() == _HOOK_SCRIPT.read_bytes()
            ):
                return
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
        pass
    raise RuntimeError("Codex needs the managed AgentGate PreToolUse hook. Follow the Codex setup in the README.")


def _workspace_patch(event: dict, workspace: Path) -> str | None:
    if Path(event["cwd"]).resolve() != workspace:
        return None
    patch = event["tool_input"]["command"]
    if not isinstance(patch, str) or check_blocked(patch, BLOCKED_PATTERNS):
        return None
    # Codex's native patch grammar uses LF. Keep path checks aligned with that
    # grammar instead of accepting extra line boundaries from str.splitlines.
    lines = patch.strip("\n").split("\n")
    if lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch" or "\r" in patch:
        return None
    headers = [line.strip() for line in lines[1:-1] if line.strip().startswith("*** ")]
    if any(header != "*** End of File" and not header.startswith(_PATH_HEADERS) for header in headers):
        return None
    paths = [
        Path(line[len(header):].strip())
        for line in headers
        for header in _PATH_HEADERS
        if line.startswith(header)
    ]
    if not paths:
        return None
    for path in paths:
        if path.is_absolute():
            if not path.is_relative_to(workspace):
                return None
            path = path.relative_to(workspace)
        parts = tuple(part.casefold() for part in path.parts)
        if not parts or any(
            part in _PROTECTED_DIRS or part in {"..", ".env"} or part.startswith(".env.")
            for part in parts
        ):
            return None
        target = workspace / path
        if target.resolve() != target or (target.is_file() and target.stat().st_nlink > 1):
            return None
    return patch


@asynccontextmanager
async def approval_bridge(thread_id: str, workspace: Path, platform: PlatformConfig, post_fn, *,
                          additional_dirs: tuple[str, ...] = (), local_terminal: bool = False):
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
                elif local_terminal:
                    terminal = request["terminal"]
                    command = terminal["command"]
                    cwd, error = await _authorize_shell(
                        command, terminal["cwd"], roots, authorize, thread_id, platform,
                        description="Run a Codex terminal command on the AgentGate host?",
                    )
                    if cwd is not None:
                        result = await _while_connected(reader, _run_terminal(command, cwd))
                        reply = json.dumps(result).encode() + b"\n"
                    else:
                        reply = json.dumps({"error": error}).encode() + b"\n"
                else:
                    if await _authorize_native(request["event"], workspace, roots, authorize, thread_id, platform):
                        reply = b"allow\n"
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
        scratch = turn_dir / "scratch"
        scratch.mkdir()
        path = str(turn_dir / "approval")
        server = await asyncio.start_unix_server(handle, path, limit=_MAX_REQUEST_BYTES)
        try:
            yield ({
                "AGENTGATE_CODEX_APPROVAL_SOCKET": path,
                "AGENTGATE_CODEX_APPROVAL_TOKEN": token,
            }, scratch)
        finally:
            server.close()
            active = tuple(clients)
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
            await server.wait_closed()


async def _authorize_native(event, workspace, roots, authorize, thread_id, platform):
    if event["hook_event_name"] != "PreToolUse" or event.get("tool_target_is_remote"):
        return False
    match event["tool_name"]:
        case "Bash":
            cwd, _ = await _authorize_shell(
                event["tool_input"]["command"], event["cwd"], roots, authorize, thread_id, platform,
            )
            return cwd is not None
        case "apply_patch":
            patch = _workspace_patch(event, workspace)
            return (
                patch is not None
                and await authorize("Apply a Codex workspace patch?", patch)
                and _workspace_patch(event, workspace) is not None
            )
        case _:
            return False


async def _run_terminal(command: str, cwd: Path) -> dict:
    try:
        process = await asyncio.create_subprocess_exec(
            "/bin/bash", "-c", command, cwd=cwd, start_new_session=True,
            env={key: value for key, value in os.environ.items() if key in _TERMINAL_ENV},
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
                           description="Run a Codex shell command?") -> tuple[Path | None, str | None]:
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
    if not supplied.is_absolute() or not any(cwd.is_relative_to(root) for root in roots):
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
