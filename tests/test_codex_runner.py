import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.approvals import disable_auto_approve, enable_auto_approve, has_pending, try_resolve
from core.commands import CommandContext, dispatch, reset_reasoning_state
from core.sessions import SessionStore
from core.tools.directory_mcp import lookup_directory, run_command
from run import parse_argv
from runners.base import PlatformConfig, Runner, TaskInterrupted
from runners.codex_permissions import approval_bridge
from runners.factory import select_runner


SESSION_ID = "0199a213-81c0-7800-8aa1-bbab2a035a53"


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    codex.write_text(f"#!{sys.executable}\n" + """
import json
import os
from pathlib import Path
import subprocess
import sys
import time

prompt = sys.stdin.read()
invocation = Path("invocation.tmp")
invocation.write_text(json.dumps({
    "argv": sys.argv[1:], "prompt": prompt, "pid": os.getpid(),
}))
invocation.replace("invocation.json")
if prompt == "wait":
    time.sleep(60)
if prompt == "fail":
    print("private upstream error", file=sys.stderr)
    sys.exit(5)
answer = "Done"
if prompt.startswith("patch "):
    target = prompt.removeprefix("patch ")
    patch = f"*** Begin Patch\\n*** Add File: {target}\\n+test\\n*** End Patch"
    event = {
        "hook_event_name": "PermissionRequest",
        "tool_name": "apply_patch",
        "cwd": os.getcwd(),
        "tool_input": {"command": patch},
    }
    hook = subprocess.run(
        [sys.executable, os.environ["TEST_CODEX_HOOK"]], input=json.dumps(event),
        text=True, capture_output=True, check=True,
    )
    answer = json.loads(hook.stdout)["hookSpecificOutput"]["decision"]["behavior"]
    if answer == "allow":
        Path(target).write_text("test")
events = [
    {"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Working"}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
    {"type": "turn.completed"},
]
for event in events:
    if prompt == "incomplete" and event["type"] == "turn.completed":
        break
    print(json.dumps(event))
""")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    hook = Path(__file__).resolve().parents[1] / "scripts" / "codex_permission_hook.py"
    monkeypatch.setenv("TEST_CODEX_HOOK", str(hook))
    return tmp_path / "invocation.json"


@pytest.mark.parametrize("platform", ["slack", "telegram", "whatsapp"])
def test_launcher_accepts_codex(platform):
    positional = ["codex", "personal", "example-model"] if platform == "telegram" else [
        "codex", "example-model",
    ]
    specs, _, _ = parse_argv([f"--{platform}", *positional])
    assert specs[0].script_argv()[:3] == ["-m", f"bots.{platform}", "--codex"]
    assert specs[0].script_argv()[3:5] == ["--model", "example-model"]


def test_codex_uses_stdin_and_resumes_only_its_own_session(fake_codex):
    async def scenario():
        runner = await select_runner("codex", "example-model")
        assert isinstance(runner, Runner)
        assert runner.current_model_id == "example-model"
        prompt = "--flag-like text\nsecond line with café"
        workspace = str(fake_codex.parent)
        answer, session = await runner.run_prompt("chat", workspace, prompt, SESSION_ID, None)
        invocation = json.loads(fake_codex.read_text())
        assert invocation["prompt"] == prompt
        argv = invocation["argv"]
        assert argv[:4] == ["exec", "--sandbox", "read-only", "--ignore-user-config"]
        assert 'approval_policy="never"' in argv
        assert {"shell_tool", "hooks", "plugins", "apps"} <= set(argv)
        assert argv[-3:] == ["--model", "example-model", "-"]
        assert "resume" not in argv
        assert (answer, session) == ("Done", f"codex:{SESSION_ID}")
        assert runner.has_client("chat")
        await runner.close_all()
        assert not runner.has_client("chat")

        restarted = await select_runner("codex")
        assert await restarted.run_prompt("chat", workspace, "again", session, None) == (answer, session)
        argv = json.loads(fake_codex.read_text())["argv"]
        assert argv[-5:] == ["resume", "--json", "--skip-git-repo-check", SESSION_ID, "-"]

    asyncio.run(scenario())


def test_codex_registers_directory_lookup_on_new_and_resumed_turns(fake_codex, monkeypatch):
    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent.resolve()
        project = workspace / "project"
        project.mkdir()
        monkeypatch.setattr("runners.codex.ADDITIONAL_DIRS", [str(project)])
        platform = PlatformConfig(session_store=SessionStore(workspace / "sessions"))
        for resume in (False, True):
            await runner.run_prompt(
                "lookup", str(workspace), "find the project folder", None, None, platform=platform,
            )
            argv = json.loads(fake_codex.read_text())["argv"]
            option = next(arg for arg in argv if arg.startswith("mcp_servers.agentgate_directories.args="))
            args = json.loads(option.split("=", 1)[1])
            assert args == ["-m", "core.tools.directory_mcp", str(platform.session_store.base),
                            str(workspace), str(project)]
            assert ("resume" in argv) == resume

    asyncio.run(scenario())


def test_directory_lookup_verifies_git_branch_and_rejects_unconfigured_aliases(tmp_path):
    workspace = (tmp_path / "workspace").resolve()
    checkout = (tmp_path / "project").resolve()
    outside = tmp_path / "other"
    workspace.mkdir()
    checkout.mkdir()
    outside.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "test-branch", str(checkout)], check=True)
    store = SessionStore(tmp_path / "sessions")
    store.remember_directory("known-alias", str(checkout))
    store.remember_directory("unconfigured", str(outside))
    (workspace / "symlink").symlink_to(outside)
    roots = (workspace, checkout)

    expected = {"status": "found", "path": str(checkout),
                "checkout": str(checkout), "branch": "test-branch"}
    assert lookup_directory("known-alias", store, roots) == expected
    assert lookup_directory("project", store, roots) == expected
    assert lookup_directory("unconfigured", store, roots) == {"status": "not_found"}
    assert lookup_directory("symlink", store, roots) == {"status": "not_found"}


def test_codex_errors_stay_in_the_runner_boundary(fake_codex):
    async def scenario():
        runner = await select_runner("codex")
        workspace = str(fake_codex.parent)
        with pytest.raises(RuntimeError, match="blocked"):
            await runner.run_prompt("chat", workspace, "git reset --hard", None, None)
        assert not fake_codex.exists()
        with pytest.raises(RuntimeError, match="exited with status 5") as exc:
            await runner.run_prompt("chat", workspace, "fail", None, None)
        assert "private upstream error" not in str(exc.value)
        with pytest.raises(RuntimeError, match="did not return a complete reply"):
            await runner.run_prompt("chat", workspace, "incomplete", None, None)
        assert not runner.has_client("chat")

    asyncio.run(scenario())


def test_admin_autoapprove_changes_only_this_chats_next_codex_turn(fake_codex):
    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent
        platform = PlatformConfig(
            session_store=SessionStore(workspace / "sessions"),
            admin_user_ids=frozenset({"admin"}),
        )
        admin = CommandContext(platform, "codex-chat", "admin", backend="codex")
        guest = CommandContext(platform, admin.thread_id, "guest", backend="codex")

        async def run_turn(thread_id, sandbox):
            await runner.run_prompt(thread_id, str(workspace), "edit a file", None, None)
            argv = json.loads(fake_codex.read_text())["argv"]
            assert argv[argv.index("--sandbox") + 1] == sandbox
            assert argv[argv.index("--cd") + 1] == str(workspace.resolve())
            assert "--disable" in argv and "shell_tool" in argv
            assert "sandbox_workspace_write.writable_roots=[]" in argv
            assert "sandbox_workspace_write.exclude_slash_tmp=true" in argv
            assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in argv
            assert "sandbox_workspace_write.network_access=false" in argv
            return argv

        try:
            assert "Only admins" in await dispatch("/autoapprove on", guest)
            await run_turn(admin.thread_id, "read-only")
            assert "workspace edits enabled" in await dispatch("/autoapprove on", admin)
            assert "resume" in await run_turn(admin.thread_id, "workspace-write")
            await run_turn("other-chat", "read-only")
            assert "require approval" in await dispatch("autoapprove off", admin)
            assert "resume" in await run_turn(admin.thread_id, "read-only")
        finally:
            disable_auto_approve(admin.thread_id)

    asyncio.run(scenario())


def test_codex_reasoning_command_passes_effort_to_new_and_resumed_turns(fake_codex):
    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent
        platform = PlatformConfig(session_store=SessionStore(workspace / "sessions"))
        context = CommandContext(platform, "codex-reasoning-chat", "user", backend="codex")

        async def run_turn(thread_id):
            await runner.run_prompt(thread_id, str(workspace), "review this file", None, None)
            return json.loads(fake_codex.read_text())["argv"]

        try:
            assert "selected by Codex" in await dispatch("/reasoning status", context)
            assert "`high`" in await dispatch("/reasoning high", context)
            argv = await run_turn(context.thread_id)
            assert 'model_reasoning_effort="high"' in argv
            assert "resume" not in argv
            assert not any("model_reasoning_effort=" in arg for arg in await run_turn("other-chat"))

            assert "`off`" in await dispatch("reasoning off", context)
            argv = await run_turn(context.thread_id)
            assert 'model_reasoning_effort="none"' in argv[:argv.index("resume")]
        finally:
            reset_reasoning_state(context.thread_id)
            reset_reasoning_state("other-chat")

    asyncio.run(scenario())


def test_codex_cancel_reaps_the_child(fake_codex):
    async def scenario():
        runner = await select_runner("codex")
        workspace = str(fake_codex.parent)
        turn = asyncio.create_task(runner.run_prompt("chat", workspace, "wait", None, None))
        async with asyncio.timeout(3):
            while not fake_codex.exists():
                await asyncio.sleep(0.01)
        with pytest.raises(RuntimeError, match="already running"):
            await runner.run_prompt("chat", workspace, "overlap", None, None)
        assert await runner.cancel("chat")
        with pytest.raises(TaskInterrupted):
            await asyncio.wait_for(turn, timeout=3)
        pid = json.loads(fake_codex.read_text())["pid"]
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not runner.has_client("chat")
        assert not await runner.cancel("chat")

    asyncio.run(scenario())


@pytest.mark.parametrize("response", ["yes", "no"])
def test_native_codex_patch_waits_for_chat_approval(fake_codex, response):
    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent
        platform = PlatformConfig(session_store=SessionStore(workspace / "sessions"))
        posted = asyncio.Event()

        async def post(text):
            assert "Add File: result.txt" in text
            posted.set()

        turn = asyncio.create_task(runner.run_prompt(
            "chat", str(workspace), "patch result.txt", None, post, platform=platform,
        ))
        await asyncio.wait_for(posted.wait(), timeout=5)
        argv = json.loads(fake_codex.read_text())["argv"]
        assert 'approval_policy="on-request"' in argv
        assert 'mcp_servers.agentgate_directories.omit_tools_from=["code_mode","deferred"]' in argv
        assert has_pending("chat")
        assert not (workspace / "result.txt").exists()
        assert try_resolve("chat", response)
        answer, _ = await asyncio.wait_for(turn, timeout=5)
        assert answer == ("allow" if response == "yes" else "deny")
        assert (workspace / "result.txt").exists() == (response == "yes")
        assert not has_pending("chat")

    asyncio.run(scenario())


def test_codex_hook_cancels_pending_approval_and_rejects_outside_edits(fake_codex):
    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent
        platform = PlatformConfig(session_store=SessionStore(workspace / "sessions"))
        posting = asyncio.Event()

        async def post(text):
            posting.set()
            await asyncio.Event().wait()

        answer, _ = await asyncio.wait_for(runner.run_prompt(
            "chat", str(workspace), "patch ../outside.txt", None, post, platform=platform,
        ), timeout=5)
        assert answer == "deny"
        assert not posting.is_set()

        turn = asyncio.create_task(runner.run_prompt(
            "chat", str(workspace), "patch cancelled.txt", None, post, platform=platform,
        ))
        await asyncio.wait_for(posting.wait(), timeout=5)
        assert await runner.cancel("chat")
        with pytest.raises(TaskInterrupted):
            await asyncio.wait_for(turn, timeout=5)
        assert not has_pending("chat")
        assert not (workspace / "cancelled.txt").exists()

    asyncio.run(scenario())


def test_codex_mcp_shell_requires_approval_and_always_checks_blocked_patterns(tmp_path, monkeypatch):
    async def scenario():
        workspace = (tmp_path / "workspace").resolve()
        project = (tmp_path / "project").resolve()
        outside = tmp_path / "outside"
        for directory in (workspace, project, outside):
            directory.mkdir()
        platform = PlatformConfig(session_store=SessionStore(tmp_path / "sessions"))
        thread = "shell-chat"
        request_posted = asyncio.Event()
        calls = []

        async def post(text):
            assert str(project) in text and "git status --short" in text
            request_posted.set()

        async def fake_shell(executable, command, cwd, scope):
            calls.append((executable, command, cwd, scope))
            return {"status": "ok", "exit_code": 0, "output": "done"}

        monkeypatch.setattr("runners.codex_permissions.run_shell", fake_shell)
        try:
            async with approval_bridge(
                thread, workspace, platform, post, executable="codex", additional_dirs=(str(project),),
            ) as env:
                for key, value in env.items():
                    monkeypatch.setenv(key, value)
                for answer, outcome in (("no", "denied"), ("yes", "ok")):
                    request_posted.clear()
                    command = asyncio.create_task(run_command("git status --short", str(project)))
                    await asyncio.wait_for(request_posted.wait(), timeout=5)
                    assert not calls
                    assert try_resolve(thread, answer)
                    assert (await asyncio.wait_for(command, timeout=5))["status"] == outcome
                assert calls == [("codex", "git status --short", project, project)]

                request_posted.clear()
                abandoned = asyncio.create_task(run_command("git status --short", str(project)))
                await asyncio.wait_for(request_posted.wait(), timeout=5)
                abandoned.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await abandoned
                audit_file = tmp_path / "sessions" / thread / "audit.log"
                async with asyncio.timeout(5):
                    while '"reason": "client_disconnected"' not in audit_file.read_text():
                        await asyncio.sleep(0.01)
                assert not has_pending(thread)
                assert not try_resolve(thread, "yes")
                assert len(calls) == 1

                request_posted.clear()
                enable_auto_approve(thread)
                assert (await run_command("git reset --hard", str(project)))["status"] == "denied"
                assert (await run_command("git status", str(outside)))["status"] == "denied"
                assert len(calls) == 1
                assert (await run_command("git status --short", str(project)))["status"] == "ok"
                assert len(calls) == 2
                assert not request_posted.is_set()
        finally:
            disable_auto_approve(thread)

    asyncio.run(scenario())
