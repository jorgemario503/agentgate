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

from core.commands import reasoning_state_for
from core.config import (
    ADDITIONAL_DIRS, APPROVAL_TIMEOUT_SECONDS, BLOCKED_PATTERNS,
    CODEX_SANDBOX_MODE, CODEX_SHELL_READ_DIRS,
)
from core.prompts import build_codex_instructions
from runners.base import PlatformConfig, TaskInterrupted, check_blocked
from runners.codex_permissions import TERMINAL_TIMEOUT_SECONDS, approval_bridge, require_managed_hook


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


def _native_sandbox(workspace: Path, scratch: Path, executable: str) -> list[str]:
    read_dirs = {Path(directory).resolve() for directory in (*CODEX_SHELL_READ_DIRS, *ADDITIONAL_DIRS)}
    mac_tools = Path("/Library/Developer/CommandLineTools")
    if sys.platform == "darwin" and mac_tools.is_dir():
        read_dirs.add(mac_tools)
    read_dirs.discard(workspace)
    deny_env = '".env"="deny","**/.env"="deny",".env.*"="deny","**/.env.*"="deny"'
    mounts = [
        f'{json.dumps(str(directory), ensure_ascii=False)}={{"."="read",{deny_env}}}'
        for directory in sorted(read_dirs)
    ]
    mounts.extend((
        f'{json.dumps(str(workspace), ensure_ascii=False)}={{"."="write",{deny_env},'
        '".agents"="read",".codex"="read",".git"="read"}',
        f'{json.dumps(str(scratch), ensure_ascii=False)}="write"',
    ))
    # On Linux Codex starts its sandbox by re-executing the native binary.
    binary = Path(executable).resolve()
    launcher_binaries = {binary}
    if binary.name == "codex.js":
        launcher_binaries.update(binary.parents[2].glob("codex-*/vendor/*/bin/codex"))
    mounts.extend(f'{json.dumps(str(path), ensure_ascii=False)}="read"' for path in sorted(launcher_binaries))
    policy = 'permissions.agentgate={filesystem={":minimal"="read",' + ",".join(mounts)
    policy += '},network={enabled=false}}'
    return [
        "-c", 'default_permissions="agentgate"', "-c", policy,
        "-c", "allow_login_shell=false",
        "-c", "shell_environment_policy.filters={PATH=\"include\",LANG=\"include\",LC_ALL=\"include\","
        "LC_CTYPE=\"include\",TZ=\"include\",TMPDIR=\"include\"}",
        "-c", "shell_environment_policy.set.TMPDIR=" + json.dumps(str(scratch), ensure_ascii=False),
        # Keep native tool calls attached to the turn while chat approval is pending.
        "-c", 'features.code_mode.direct_only_tool_namespaces=["functions"]',
    ]


@dataclass
class _Turn:
    interrupt: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)


class CodexRunner:
    name = "codex"

    def __init__(self, model: str | None = None):
        if CODEX_SANDBOX_MODE not in {"local", "workspace"}:
            raise ValueError("CODEX_SANDBOX_MODE must be local or workspace.")
        executable = shutil.which("codex")
        if executable is None:
            raise RuntimeError("Codex CLI is required. Install codex and put it on PATH.")
        # Codex re-executes its own launcher inside the filesystem sandbox.
        # Launch it by the same path that the sandbox permits.
        self._executable = str(Path(executable).resolve())
        self._local_terminal = CODEX_SANDBOX_MODE == "local"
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
        reasoning_effort: str | None = None,
        platform: PlatformConfig | None = None, scratch: Path | None = None,
        local_terminal: bool = False,
    ) -> list[str]:
        sandbox = (
            _native_sandbox(workspace, scratch, self._executable)
            if scratch is not None else [
                # Managed requirements can force native shell tools on.
                "-c", 'default_permissions="agentgate_no_native_tools"',
                "-c", 'permissions.agentgate_no_native_tools={filesystem={"/"="deny"},network={enabled=false}}',
            ]
        )
        argv = [
            self._executable, "exec", *sandbox, "--ignore-user-config", "--ignore-rules", "--cd", str(workspace),
            "-c", 'approval_policy="never"',
            "-c", 'approvals_reviewer="user"',
            "--disable", "shell_snapshot",
            "--disable", "request_permissions_tool",
            "--disable", "plugins", "--disable", "apps",
            "--disable", "image_generation", "--disable", "skill_mcp_dependency_install",
            "--disable", "multi_agent", "--disable", "multi_agent_v2",
            "-c", 'web_search="disabled"',
            "-c", "developer_instructions=" + json.dumps(build_codex_instructions(), ensure_ascii=False),
        ]
        if scratch is None:
            argv.extend((
                "--disable", "shell_tool", "--disable", "hooks",
                "-c", "allow_login_shell=false",
                "-c", 'shell_environment_policy.inherit="none"',
                # Parent repository files are outside the native-tool profile.
                "-c", "project_doc_max_bytes=0",
            ))
        if reasoning_effort is not None:
            argv.extend(("-c", "model_reasoning_effort=" + json.dumps(reasoning_effort)))
        if platform is not None:
            has_bridge = local_terminal or scratch is not None
            mcp_args = [
                "-m", "core.tools.directory_mcp", str(Path(platform.session_store.base).resolve()),
                str(workspace), *ADDITIONAL_DIRS,
            ]
            if local_terminal:
                mcp_args.append("--local-terminal")
            if has_bridge:
                mcp_args.append("--ask-user")
            project_root = Path(__file__).resolve().parents[1]
            argv.extend((
                "-c", "mcp_servers.agentgate_directories.command=" + json.dumps(sys.executable),
                "-c", "mcp_servers.agentgate_directories.args=" + json.dumps(mcp_args),
                "-c", "mcp_servers.agentgate_directories.cwd=" + json.dumps(str(project_root)),
            ))
            argv.extend(("-c", 'mcp_servers.agentgate_directories.omit_tools_from=["code_mode","deferred"]'))
            if has_bridge:
                timeout = APPROVAL_TIMEOUT_SECONDS + 15
                if local_terminal:
                    timeout += TERMINAL_TIMEOUT_SECONDS
                # AgentGate handles chat interaction inside the tools.
                argv.extend((
                    "-c", 'mcp_servers.agentgate_directories.env_vars=["AGENTGATE_CODEX_APPROVAL_SOCKET","AGENTGATE_CODEX_APPROVAL_TOKEN"]',
                    "-c", 'mcp_servers.agentgate_directories.tools.ask_user.approval_mode="approve"',
                    "-c", f"mcp_servers.agentgate_directories.tool_timeout_sec={timeout}",
                ))
            if local_terminal:
                argv.extend((
                    "-c", 'mcp_servers.agentgate_directories.tools.run_terminal.approval_mode="approve"',
                    "-c", "mcp_servers.agentgate_directories.required=true",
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
        *, reasoning_effort: str | None, approval_env: dict | None,
        platform: PlatformConfig | None, scratch: Path | None,
    ) -> bytes:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._argv(
                    resume_id, workspace, reasoning_effort=reasoning_effort,
                    platform=platform, scratch=scratch,
                    local_terminal=approval_env is not None and self._local_terminal,
                ), cwd=workspace, env={**os.environ, **approval_env} if approval_env else None,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            raise RuntimeError("Could not start Codex CLI in the session workspace.") from None

        io = asyncio.create_task(process.communicate(prompt.encode("utf-8")))
        interrupt = asyncio.create_task(turn.interrupt.wait())
        try:
            await asyncio.wait((io, interrupt), return_when=asyncio.FIRST_COMPLETED)
            if turn.interrupt.is_set():
                raise TaskInterrupted()
            output, diagnostics = io.result()
            if process.returncode:
                # Codex diagnostics can contain private paths and provider data.
                if b"failed to load AGENTS.md instructions" in diagnostics:
                    raise RuntimeError("Codex could not load project instructions for this session workspace.")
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
            bridge = nullcontext((None, None))
            if platform is not None and post_fn is not None:
                if not self._local_terminal:
                    require_managed_hook()
                bridge = approval_bridge(
                    thread_id, workspace, platform, post_fn,
                    additional_dirs=tuple(ADDITIONAL_DIRS),
                    local_terminal=self._local_terminal,
                )
            try:
                async with bridge as (approval_env, scratch):
                    output = await self._invoke(
                        turn, workspace, prompt, resume_id,
                        reasoning_effort="none" if effort == "off" else effort,
                        approval_env=approval_env, platform=platform,
                        scratch=None if self._local_terminal else scratch,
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
