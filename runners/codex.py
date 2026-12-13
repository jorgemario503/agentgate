"""Run local Codex CLI turns and let Codex persist its conversation history."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from core.approvals import is_auto_approved
from core.commands import reasoning_state_for
from core.config import ADDITIONAL_DIRS, APPROVAL_TIMEOUT_SECONDS, BLOCKED_PATTERNS
from core.prompts import build_codex_instructions
from runners.base import PlatformConfig, TaskInterrupted, check_blocked
from runners.codex_permissions import approval_bridge
from runners.codex_shell import SHELL_TIMEOUT


def _thread_id(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _read_result(output: bytes) -> tuple[str, str]:
    session_id = None
    answer = ""
    completed = False
    for line in output.splitlines():
        event = json.loads(line)
        match event.get("type"):
            case "thread.started":
                session_id = _thread_id(event.get("thread_id"))
            case "item.completed":
                item = event.get("item", {})
                if item.get("type") == "agent_message":
                    answer = item.get("text", "")
            case "turn.completed":
                completed = True
            case "turn.failed":
                raise RuntimeError("Codex reported a failed turn.")
    if not completed or not session_id or not isinstance(answer, str) or not answer.strip():
        raise RuntimeError("Codex did not return a complete reply and session ID.")
    return answer, session_id


@dataclass
class _Turn:
    interrupt: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)


class CodexRunner:
    name = "codex"

    def __init__(self, model: str | None = None):
        executable = shutil.which("codex")
        if executable is None:
            raise RuntimeError("Codex CLI is required. Install codex and put it on PATH.")
        self._executable = executable
        self._model = model
        self._active: dict[str, _Turn] = {}
        self._sessions: dict[str, str] = {}

    @property
    def current_model_id(self) -> str:
        return self._model or ""

    def has_client(self, thread_id: str) -> bool:
        return thread_id in self._active or thread_id in self._sessions

    def init_agentdb(self, db, platform: PlatformConfig) -> None:
        """Codex owns its session history."""

    def list_pending_conflicts(self) -> list:
        return []

    async def cancel(self, thread_id: str) -> bool:
        turn = self._active.get(thread_id)
        if turn is None:
            return False
        turn.interrupt.set()
        return True

    async def close_client(self, thread_id: str) -> None:
        turn = self._active.get(thread_id)
        if turn is not None:
            turn.interrupt.set()
            await turn.done.wait()
        self._sessions.pop(thread_id, None)

    async def close_all(self) -> None:
        threads = self._active.keys() | self._sessions.keys()
        await asyncio.gather(*(self.close_client(thread_id) for thread_id in threads))

    def _argv(
        self, resume_id: str | None, workspace: Path, *,
        auto_approved: bool, reasoning_effort: str | None = None, approval_hook: bool = False,
        platform: PlatformConfig | None = None, shell_bridge: bool = False,
    ) -> list[str]:
        sandbox = "workspace-write" if auto_approved else "read-only"
        policy = "on-request" if approval_hook else "never"
        # PermissionRequest only sees commands Codex already wants to escalate.
        argv = [
            self._executable, "exec",
            "--sandbox", sandbox, "--ignore-user-config", "--cd", str(workspace),
            "-c", f'approval_policy="{policy}"',
            "-c", 'approvals_reviewer="user"',
            "-c", "sandbox_workspace_write.writable_roots=[]",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c", "sandbox_workspace_write.network_access=false",
            "--disable", "shell_tool", "--disable", "shell_snapshot",
            "--disable", "request_permissions_tool",
            "--enable" if approval_hook else "--disable", "hooks",
            "--disable", "plugins", "--disable", "apps",
            "--disable", "image_generation", "--disable", "skill_mcp_dependency_install",
            "--disable", "multi_agent", "--disable", "multi_agent_v2",
            "-c", 'web_search="disabled"',
            "-c", "developer_instructions=" + json.dumps(build_codex_instructions(), ensure_ascii=False),
        ]
        if reasoning_effort is not None:
            argv.extend(("-c", "model_reasoning_effort=" + json.dumps(reasoning_effort)))
        if platform is not None:
            mcp_args = [
                "-m", "core.tools.directory_mcp", str(Path(platform.session_store.base).resolve()),
                str(workspace), *ADDITIONAL_DIRS,
            ]
            project_root = Path(__file__).resolve().parents[1]
            argv.extend((
                "-c", "mcp_servers.agentgate_directories.command=" + json.dumps(sys.executable),
                "-c", "mcp_servers.agentgate_directories.args=" + json.dumps(mcp_args),
                "-c", "mcp_servers.agentgate_directories.cwd=" + json.dumps(str(project_root)),
            ))
            if shell_bridge:
                # This only admits the MCP RPC. The server waits for AgentGate
                # approval before it starts the shell process.
                argv.extend((
                    "-c", 'mcp_servers.agentgate_directories.tools.run_command.approval_mode="approve"',
                    # Code Mode can yield a long-running tool call and finish
                    # the turn before the chat user has answered.
                    "-c", 'mcp_servers.agentgate_directories.omit_tools_from=["code_mode","deferred"]',
                    "-c", "mcp_servers.agentgate_directories.env_vars="
                    '["AGENTGATE_CODEX_APPROVAL_SOCKET","AGENTGATE_CODEX_APPROVAL_TOKEN"]',
                    "-c", "mcp_servers.agentgate_directories.tool_timeout_sec="
                    + str(APPROVAL_TIMEOUT_SECONDS + SHELL_TIMEOUT + 30),
                ))
        if resume_id:
            argv.append("resume")
        argv.extend(("--json", "--skip-git-repo-check"))
        if self._model:
            argv.extend(("--model", self._model))
        if resume_id:
            argv.append(resume_id)
        return [*argv, "-"]

    async def _invoke(
        self, turn: _Turn, workspace: Path, prompt: str, resume_id: str | None,
        *, auto_approved: bool, reasoning_effort: str | None, approval_env: dict | None,
        platform: PlatformConfig | None,
    ) -> bytes:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._argv(
                    resume_id, workspace, auto_approved=auto_approved, reasoning_effort=reasoning_effort,
                    approval_hook=approval_env is not None and not auto_approved,
                    platform=platform, shell_bridge=approval_env is not None,
                ), cwd=workspace, env={**os.environ, **approval_env} if approval_env else None,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            raise RuntimeError("Could not start Codex CLI in the session workspace.") from None

        io = asyncio.create_task(process.communicate(prompt.encode("utf-8")))
        interrupt = asyncio.create_task(turn.interrupt.wait())
        try:
            await asyncio.wait((io, interrupt), return_when=asyncio.FIRST_COMPLETED)
            if turn.interrupt.is_set():
                raise TaskInterrupted()
            output, _ = io.result()
            if process.returncode:
                raise RuntimeError(
                    f"Codex CLI exited with status {process.returncode}. "
                    "Check Codex authentication, model access, and saved session availability."
                )
            return output
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            interrupt.cancel()
            await asyncio.gather(io, interrupt, return_exceptions=True)

    async def run_prompt(
        self, thread_id: str, workspace_path: str, prompt: str,
        resume_session_id: str | None, post_fn, message_id=None,
        platform: PlatformConfig | None = None,
    ) -> tuple[str, str]:
        if check_blocked(prompt, BLOCKED_PATTERNS):
            raise RuntimeError("Prompt blocked by AgentGate security policy.")
        if thread_id in self._active:
            raise RuntimeError("A Codex turn is already running in this thread.")

        # Tag Codex UUIDs so a Claude UUID from an earlier backend cannot be
        # mistaken for a local Codex session.
        stored = self._sessions.get(thread_id, resume_session_id) or ""
        prefix = "codex:"
        resume_id = _thread_id(stored[len(prefix):]) if stored.startswith(prefix) else None
        reasoning = reasoning_state_for(thread_id)
        effort = reasoning.level if reasoning.explicit_level else None
        turn = self._active[thread_id] = _Turn()
        try:
            workspace = Path(workspace_path).resolve()
            auto_approved = is_auto_approved(thread_id)
            bridge = nullcontext(None)
            if platform is not None and post_fn is not None:
                bridge = approval_bridge(
                    thread_id, workspace, platform, post_fn,
                    executable=self._executable, additional_dirs=tuple(ADDITIONAL_DIRS),
                )
            try:
                async with bridge as approval_env:
                    output = await self._invoke(
                        turn, workspace, prompt, resume_id, auto_approved=auto_approved,
                        reasoning_effort="none" if effort == "off" else effort,
                        approval_env=approval_env, platform=platform,
                    )
            except OSError:
                raise RuntimeError("Could not open the Codex approval socket.") from None
            if turn.interrupt.is_set():
                raise TaskInterrupted()
            try:
                answer, session_id = _read_result(output)
            except (ValueError, AttributeError, TypeError):
                raise RuntimeError("Codex returned invalid JSON events.") from None
            if resume_id and session_id != resume_id:
                raise RuntimeError("Codex returned a different session ID for the resumed turn.")
            stored_id = self._sessions[thread_id] = prefix + session_id
            return answer, stored_id
        finally:
            del self._active[thread_id]
            turn.done.set()
