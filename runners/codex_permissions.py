"""Relay native Codex edit approvals to the current AgentGate turn."""
from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from core import approvals
from core.config import BLOCKED_PATTERNS
from runners.base import PlatformConfig, check_blocked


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
async def approval_bridge(thread_id: str, workspace: Path, platform: PlatformConfig, post_fn):
    """Expose a private, turn-scoped endpoint to the trusted hook helper."""
    token = secrets.token_urlsafe(32)
    clients: set[asyncio.Task] = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        clients.add(task)
        approved = False
        try:
            async with asyncio.timeout(5):
                request = json.loads(await reader.readline())
            if secrets.compare_digest(request["token"], token):
                event = request["event"]
                patch = _workspace_patch(event, workspace)
                if patch:
                    approved = await _ask_for_patch(reader, thread_id, platform, post_fn, patch)
                    approved = approved and _workspace_patch(event, workspace) is not None
        except (KeyError, AttributeError, OSError, ValueError, TypeError, RuntimeError):
            approved = False
        finally:
            try:
                writer.write(b"allow\n" if approved else b"deny\n")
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


async def _ask_for_patch(reader, thread_id, platform: PlatformConfig, post_fn, patch: str) -> bool:
    async def post_approval(message):
        preview = patch[:2000].replace("```", "``\u200b`")
        suffix = "\n[Patch preview truncated]" if len(patch) > 2000 else ""
        await post_fn(f"{message}\n\n```\n{preview}{suffix}\n```")

    decision = asyncio.create_task(approvals.request(
        thread_id, "Apply a Codex workspace patch?", post_approval,
        platform.reply_hint, session_store=platform.session_store,
    ))
    disconnected = asyncio.create_task(reader.read(1))
    try:
        await asyncio.wait((decision, disconnected), return_when=asyncio.FIRST_COMPLETED)
        return not disconnected.done() and decision.result()
    finally:
        decision.cancel()
        disconnected.cancel()
        await asyncio.gather(decision, disconnected, return_exceptions=True)
