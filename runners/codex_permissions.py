"""Relay native Codex edit approvals to the current AgentGate turn."""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from core import approvals
from core.config import BLOCKED_PATTERNS
from runners.base import PlatformConfig, check_blocked
from runners.codex_shell import run_shell


_PATH_HEADERS = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
_PROTECTED_DIRS = {".agents", ".codex", ".git"}
_MAX_REQUEST_BYTES = 1024 * 1024


def _workspace_patch(event: dict, workspace: Path) -> str | None:
    if event.get("hook_event_name") != "PermissionRequest" or event.get("tool_name") != "apply_patch":
        return None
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
        if not path.parts or any(part == ".." or part.casefold() in _PROTECTED_DIRS for part in path.parts):
            return None
        target = workspace / path
        if target.resolve() != target or (target.is_file() and target.stat().st_nlink > 1):
            return None
    return patch


@asynccontextmanager
async def approval_bridge(thread_id: str, workspace: Path, platform: PlatformConfig, post_fn, *,
                          executable: str | None = None, additional_dirs: tuple[str, ...] = ()):
    """Expose a private, turn-scoped endpoint to the trusted hook helper."""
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
                if executable and "shell" in request:
                    result = await _shell_request(
                        request["shell"], reader, thread_id, platform, post_fn, executable, roots,
                    )
                    reply = json.dumps(result).encode() + b"\n"
                elif "event" in request:
                    event = request["event"]
                    patch = _workspace_patch(event, workspace)
                    if patch:
                        approved = await _ask_for_action(
                            reader, thread_id, platform, post_fn, "Apply a Codex workspace patch?", patch,
                        )
                        if approved and _workspace_patch(event, workspace) is not None:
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
        path = str(Path(directory) / "approval")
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


async def _ask_for_action(reader, thread_id, platform: PlatformConfig, post_fn,
                          description: str, action: str) -> bool | None:
    async def post_approval(message):
        preview = action[:2000].replace("```", "``\u200b`")
        suffix = "\n[Preview truncated]" if len(action) > 2000 else ""
        await post_fn(f"{message}\n\n```\n{preview}{suffix}\n```")

    return await _while_connected(reader, approvals.request(
        thread_id, description, post_approval, platform.reply_hint,
        session_store=platform.session_store,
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


async def _shell_request(request, reader, thread_id, platform, post_fn, executable, roots):
    command = request["command"]
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        return {"status": "denied", "message": "Provide a nonempty shell command."}
    def audit(decision, reason=None):
        payload = {
            "tool": "Bash", "decision": decision,
            "command_sha256": hashlib.sha256(command.encode()).hexdigest(),
        }
        if reason is not None:
            payload["reason"] = reason
        platform.session_store.append_audit_log(thread_id, "tool_call", payload)

    if check_blocked(command, BLOCKED_PATTERNS):
        audit("blocked")
        return {"status": "denied", "message": "Command blocked by AgentGate policy."}

    supplied = Path(request.get("cwd") or ".")
    candidate = roots[0] / supplied
    cwd = candidate.resolve()
    matches = [root for root in roots if cwd.is_relative_to(root)]
    if not matches or not cwd.is_dir():
        audit("blocked")
        return {"status": "denied", "message": "Choose a working directory inside the session workspace or ADDITIONAL_DIRS."}
    scope = max(matches, key=lambda root: len(root.parts))

    action = f"Working directory: {cwd}\n{command}"
    if len(action) > 2000:
        return {"status": "denied", "message": "Command and working directory are too long to show for approval."}
    auto = approvals.is_auto_approved(thread_id)
    allowed = auto or await _ask_for_action(
        reader, thread_id, platform, post_fn, "Run a Codex shell command?",
        action,
    )
    if allowed is None:
        audit("deny", "client_disconnected")
        return {"status": "denied", "message": "Codex ended its approval request before a reply arrived."}
    if not allowed or candidate.resolve() != cwd or not cwd.is_dir():
        audit("deny")
        return {"status": "denied", "message": "Command approval denied or working directory changed."}
    audit("auto_allow" if auto else "allow")
    result = await _while_connected(reader, run_shell(executable, command, cwd, scope))
    return result or {"status": "cancelled"}
