import asyncio
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from core.approvals import disable_auto_approve, enable_auto_approve, has_pending, try_resolve
from core.commands import CommandContext, dispatch, reset_reasoning_state
from core.sessions import SessionStore
from core.tools.directory_mcp import lookup_directory
from run import parse_argv
from runners.base import PlatformConfig, Runner, TaskInterrupted
from runners import codex_permissions
from runners.factory import select_runner


SESSION_ID = "0199a213-81c0-7800-8aa1-bbab2a035a53"


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    monkeypatch.setenv("SANDBOX_MODE", "workspace")
    monkeypatch.setattr("runners.codex.require_managed_hook", lambda: None)
    codex = tmp_path / "codex"
    codex.write_text(f"#!{sys.executable}\n" + """
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

prompt = sys.stdin.read()
invocation = Path("invocation.tmp")
invocation.write_text(json.dumps({
    "argv": sys.argv[1:], "executable": sys.argv[0], "prompt": prompt, "pid": os.getpid(),
}))
invocation.replace("invocation.json")
if prompt.startswith("hold "):
    while not Path("continue-turn").exists():
        time.sleep(0.01)
    prompt = prompt.removeprefix("hold ")
if prompt == "wait":
    time.sleep(60)
if (
    'default_permissions="agentgate_no_native_tools"' in sys.argv
    and (Path.cwd().parent / "AGENTS.md").exists()
    and "project_doc_max_bytes=0" not in sys.argv
):
    print("failed to load AGENTS.md instructions: private workspace path", file=sys.stderr)
    sys.exit(1)
if prompt == "fail-project-instructions":
    print("failed to load AGENTS.md instructions: private workspace path", file=sys.stderr)
    sys.exit(1)
if prompt == "fail":
    print("private upstream error", file=sys.stderr)
    sys.exit(5)
answer = "Done"
if prompt.startswith(("terminal ", "question ")):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = dict(arg.split("=", 1) for arg in sys.argv if arg.startswith("mcp_servers.agentgate_directories."))
    prefix = "mcp_servers.agentgate_directories."
    kind, _, text = prompt.partition(" ")
    if kind == "terminal":
        cwd, command = text.split("|", 1)
        if command == "generated blocked command":
            command = "printf 'git reset --hard'"
        tool_name, arguments = "run_terminal", {"command": command, "cwd": cwd}
    else:
        tool_name, arguments = "ask_user", {"question": text}
    assert json.loads(config[prefix + f"tools.{tool_name}.approval_mode"]) == "approve"

    async def call_agentgate_tool():
        params = StdioServerParameters(
            command=json.loads(config[prefix + "command"]),
            args=json.loads(config[prefix + "args"]),
            cwd=json.loads(config[prefix + "cwd"]),
            env={name: os.environ[name] for name in json.loads(config[prefix + "env_vars"])},
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            result = await client.call_tool(tool_name, arguments)
            return json.loads(result.content[0].text)

    answer = json.dumps(asyncio.run(call_agentgate_tool()))
if prompt.startswith("shell "):
    cwd, command = prompt.removeprefix("shell ").split("|", 1)
    if command == "generated blocked command":
        command = "git reset --hard"
    tool, target = "Bash", None
elif prompt.startswith("patch "):
    target = prompt.removeprefix("patch ")
    tool = "apply_patch"
    cwd = os.getcwd()
    command = f"*** Begin Patch\\n*** Add File: {target}\\n+test\\n*** End Patch"
if prompt.startswith(("patch ", "shell ")):
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "cwd": cwd,
        "tool_input": {"command": command},
    }
    hook = subprocess.run(
        [sys.executable, os.environ["TEST_CODEX_HOOK"]], input=json.dumps(event),
        text=True, capture_output=True, check=True,
    )
    answer = "allow" if json.loads(hook.stdout).get("continue") else "deny"
    if answer == "allow" and target is not None:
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
        assert argv[0] == "exec"
        assert 'default_permissions="agentgate_no_native_tools"' in argv
        assert 'permissions.agentgate_no_native_tools={filesystem={"/"="deny"},network={enabled=false}}' in argv
        assert "--ignore-user-config" in argv
        assert 'approval_policy="never"' in argv
        assert 'approvals_reviewer="user"' in argv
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


def test_codex_launches_resolved_binary_when_path_has_a_symlink(fake_codex):
    workspace = fake_codex.parent
    launcher = workspace / "codex"
    binary = launcher.rename(workspace / "codex-installed")
    launcher.symlink_to(binary)

    async def scenario():
        runner = await select_runner("codex")
        await runner.run_prompt("chat", str(workspace), "Hello", None, None)

    asyncio.run(scenario())
    invocation = json.loads(fake_codex.read_text())
    assert Path(invocation["executable"]) == binary.resolve()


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

        with pytest.raises(RuntimeError, match="could not load project instructions") as exc:
            await runner.run_prompt("chat", workspace, "fail-project-instructions", None, None)
        assert "private workspace path" not in str(exc.value)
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

        async def post(text):
            assert try_resolve(current_thread, "no")

        async def run_turn(thread_id, decision):
            nonlocal current_thread
            current_thread = thread_id
            answer, _ = await runner.run_prompt(
                thread_id, str(workspace), "patch edit.txt", None, post, platform=platform,
            )
            assert answer == decision
            return json.loads(fake_codex.read_text())["argv"]

        current_thread = admin.thread_id

        try:
            assert "Only admins" in await dispatch("/autoapprove on", guest)
            await run_turn(admin.thread_id, "deny")
            assert "will be auto-approved" in await dispatch("/autoapprove on", admin)
            assert "resume" in await run_turn(admin.thread_id, "allow")
            await run_turn("other-chat", "deny")
            assert "require approval" in await dispatch("autoapprove off", admin)
            assert "resume" in await run_turn(admin.thread_id, "deny")
        finally:
            disable_auto_approve(admin.thread_id)

    asyncio.run(scenario())


@pytest.mark.parametrize("setting,decision", [("on", "allow"), ("off", "deny")])
def test_codex_uses_current_autoapproval_for_actions_in_a_running_turn(fake_codex, setting, decision):
    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent
        platform = PlatformConfig(
            session_store=SessionStore(workspace / "sessions"),
            admin_user_ids=frozenset({"admin"}),
        )
        admin = CommandContext(platform, "codex-chat", "admin", backend="codex")
        posted = []

        async def post(text):
            posted.append(text)
            assert try_resolve(admin.thread_id, "no")

        if setting == "off":
            enable_auto_approve(admin.thread_id)
        turn = asyncio.create_task(runner.run_prompt(
            admin.thread_id, str(workspace), "hold patch edit.txt", None, post, platform=platform,
        ))
        try:
            async with asyncio.timeout(5):
                while not fake_codex.exists():
                    await asyncio.sleep(0.01)
            assert await dispatch(f"autoapprove {setting}", admin)
            (workspace / "continue-turn").touch()
            answer, _ = await asyncio.wait_for(turn, timeout=5)
            assert answer == decision
            assert len(posted) == (1 if setting == "off" else 0)
        finally:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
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
@pytest.mark.parametrize("mode", [None, "", "workspace"])
def test_native_codex_patch_waits_for_chat_approval(fake_codex, response, mode, monkeypatch):
    if mode is None:
        monkeypatch.delenv("SANDBOX_MODE", raising=False)
    else:
        monkeypatch.setenv("SANDBOX_MODE", mode)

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
        assert 'approval_policy="never"' in argv
        assert ('default_permissions="agentgate"' in argv) == (mode == "workspace")
        assert 'default_permissions="agentgate_no_native_tools"' not in argv
        assert not any(arg.startswith("mcp_servers.agentgate_directories.tools.run_terminal.") for arg in argv)
        mcp_args = next(arg for arg in argv if arg.startswith("mcp_servers.agentgate_directories.args="))
        assert "--local-terminal" not in json.loads(mcp_args.split("=", 1)[1])
        assert 'features.code_mode.direct_only_tool_namespaces=["functions"]' in argv
        assert "shell_tool" not in argv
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


def test_codex_native_shell_waits_for_chat_and_checks_policy_with_autoapproval(fake_codex, monkeypatch):
    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent.resolve()
        project = workspace / "project"
        project.mkdir()
        monkeypatch.setattr("runners.codex.ADDITIONAL_DIRS", [str(project)])
        platform = PlatformConfig(session_store=SessionStore(workspace / "sessions"))
        thread = "shell-chat"
        posted = asyncio.Event()

        async def post(text):
            assert str(project) in text and "git status --short" in text
            posted.set()

        async def invoke(command, cwd=project):
            return await runner.run_prompt(
                thread, str(workspace), f"shell {cwd}|{command}", None, post, platform=platform,
            )

        try:
            for reply, decision in (("no", "deny"), ("yes", "allow")):
                posted.clear()
                turn = asyncio.create_task(invoke("git status --short"))
                await asyncio.wait_for(posted.wait(), timeout=5)
                assert not turn.done()
                assert try_resolve(thread, reply)
                assert (await asyncio.wait_for(turn, timeout=5))[0] == decision
                assert not has_pending(thread)

            posted.clear()
            enable_auto_approve(thread)
            assert (await invoke("generated blocked command"))[0] == "deny"
            assert (await invoke("git status", workspace.parent))[0] == "deny"
            assert (await invoke("git status --short"))[0] == "allow"
            assert (await invoke("printf ok # " + "x" * 4600))[0] == "allow"
            assert not posted.is_set()
        finally:
            disable_auto_approve(thread)

    asyncio.run(scenario())


def test_codex_local_terminal_runs_approved_commands_in_existing_checkout(fake_codex, monkeypatch):
    async def scenario():
        root = fake_codex.parent.resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        (root / "AGENTS.md").write_text("Parent repository instructions.")
        project = root / "project"
        project.mkdir()
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        monkeypatch.setattr("runners.codex.ADDITIONAL_DIRS", [str(project)])
        monkeypatch.setenv("SANDBOX_MODE", "local")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "must-not-be-inherited")

        def reject_managed_hook():
            raise RuntimeError("No managed host policy")

        monkeypatch.setattr("runners.codex.require_managed_hook", reject_managed_hook)
        runner = await select_runner("codex")
        platform = PlatformConfig(SessionStore(root / "sessions"))
        posted = asyncio.Queue()
        thread = "local-terminal"
        command = 'test -z "$SLACK_BOT_TOKEN" && printf work > result.txt && git status --short'

        async def invoke(args=command, cwd=project, post=posted.put):
            answer, _ = await runner.run_prompt(
                thread, str(workspace), f"terminal {cwd}|{args}", None, post, platform=platform,
            )
            return json.loads(answer)

        for reply in ("no", "yes"):
            task = asyncio.create_task(invoke())
            approval = await asyncio.wait_for(posted.get(), timeout=10)
            assert str(project) in approval and "git status --short" in approval
            assert not (project / "result.txt").exists()
            assert try_resolve(thread, reply)
            result = await asyncio.wait_for(task, timeout=10)
            if reply == "no":
                assert "declined" in result["error"]
            else:
                assert result["exit_code"] == 0
                assert "?? result.txt" in result["output"]
        assert (project / "result.txt").read_text() == "work"
        assert not (workspace / "result.txt").exists()

        long_command = "printf verified # " + "x" * 4600
        preview_parts = []

        async def review_long_command(text):
            assert not (project / "long-result.txt").exists()
            if text.startswith("Approval details"):
                assert not try_resolve(thread, "yes")
                preview_parts.append(text.split("\n```\n", 1)[1].removesuffix("\n```"))
            else:
                assert "Permission required" in text
                assert "".join(preview_parts) == f"Working directory: {project}\n{review_command}"
                assert try_resolve(thread, "yes")

        review_command = "printf reviewed > long-result.txt # " + "x" * 4600
        result = await invoke(review_command, post=review_long_command)
        assert result.get("exit_code") == 0, result
        assert len(preview_parts) == 3
        assert (project / "long-result.txt").read_text() == "reviewed"

        async def fail_to_post_preview(text):
            assert text.startswith("Approval details")
            assert not try_resolve(thread, "yes")
            raise RuntimeError("Could not post preview")

        result = await invoke("touch unreviewed.txt # " + "x" * 4600, post=fail_to_post_preview)
        assert "declined" in result["error"]
        assert not (project / "unreviewed.txt").exists()
        assert not has_pending(thread)

        enable_auto_approve(thread)
        try:
            result = await invoke(long_command)
            assert result["exit_code"] == 0
            assert result["output"] == "verified"
            assert posted.empty()
            assert "command policy" in (await invoke("generated blocked command"))["error"]
            assert "outside the session workspace" in (await invoke("pwd", root))["error"]
            turn = asyncio.create_task(invoke("printf '%s' \"$$\" > shell.pid; sleep 20"))
            async with asyncio.timeout(10):
                while not (project / "shell.pid").is_file() or not (project / "shell.pid").stat().st_size:
                    await asyncio.sleep(0.02)
            pid = int((project / "shell.pid").read_text())
            assert await runner.cancel(thread)
            with pytest.raises(TaskInterrupted):
                await asyncio.wait_for(turn, timeout=10)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            disable_auto_approve(thread)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["local", "workspace"])
def test_codex_mcp_question_waits_for_this_threads_answer(fake_codex, monkeypatch, mode):
    async def scenario():
        monkeypatch.setenv("SANDBOX_MODE", mode)
        runner = await select_runner("codex")
        workspace = fake_codex.parent.resolve()
        platform = PlatformConfig(SessionStore(workspace / "sessions"))
        thread = "codex-question"
        question = "Should I use the blue or green theme?"
        posted = asyncio.Queue()

        enable_auto_approve(thread)
        turn = asyncio.create_task(runner.run_prompt(
            thread, str(workspace), f"question {question}", None, posted.put, platform=platform,
        ))
        try:
            prompt = await asyncio.wait_for(posted.get(), timeout=8)
            assert question in prompt
            assert "Permission required" not in prompt
            assert not turn.done()
            assert not try_resolve("other-thread", "green")
            assert try_resolve(thread, "No, use blue.")
            answer, _ = await asyncio.wait_for(turn, timeout=8)
            assert json.loads(answer) == {"answer": "No, use blue."}
            assert not has_pending(thread)
        finally:
            disable_auto_approve(thread)
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    asyncio.run(scenario())


def test_codex_hook_denies_without_bridge(monkeypatch):
    monkeypatch.delenv("AGENTGATE_CODEX_APPROVAL_SOCKET", raising=False)
    monkeypatch.delenv("AGENTGATE_CODEX_APPROVAL_TOKEN", raising=False)
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pwd"}}
    result = subprocess.run(
        [sys.executable, str(codex_permissions._HOOK_SCRIPT)],
        input=json.dumps(event), capture_output=True, text=True, check=True,
    )
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("mode", ["", "workspace"])
def test_codex_rejects_missing_managed_hook(fake_codex, monkeypatch, mode):
    monkeypatch.setenv("SANDBOX_MODE", mode)

    async def scenario():
        runner = await select_runner("codex")
        workspace = fake_codex.parent.resolve()
        platform = PlatformConfig(session_store=SessionStore(workspace / "sessions"))
        monkeypatch.setattr("runners.codex.require_managed_hook", codex_permissions.require_managed_hook)
        monkeypatch.setattr(codex_permissions, "_REQUIREMENTS", workspace / "requirements.toml")

        async def post(text):
            pytest.fail(text)

        with pytest.raises(RuntimeError, match="managed AgentGate PreToolUse hook"):
            await runner.run_prompt("chat", str(workspace), "shell", None, post, platform=platform)
        assert not fake_codex.exists()
        assert not runner.has_client("chat")

    asyncio.run(scenario())


def test_codex_managed_hook_matches_documented_policy(tmp_path, monkeypatch):
    readme = codex_permissions._HOOK_SCRIPT.parents[1].joinpath("README.md").read_text()
    config = readme.split("```toml\nallow_managed_hooks_only", 1)[1].split("```", 1)[0]
    config = ("allow_managed_hooks_only" + config).replace("/etc/codex/hooks", str(tmp_path))
    assert tomllib.loads(config).get("allowed_approvals_reviewers") is None
    requirements = tmp_path / "requirements.toml"
    helper = tmp_path / codex_permissions._HOOK_SCRIPT.name
    monkeypatch.setattr(codex_permissions, "_REQUIREMENTS", requirements)
    monkeypatch.setattr(codex_permissions, "_trusted_file", Path.is_file)

    helper.write_bytes(codex_permissions._HOOK_SCRIPT.read_bytes())
    requirements.write_text(config)
    codex_permissions.require_managed_hook()
    for unsafe in ('onFailure = "block"', "unified_exec = false", "hooks = true"):
        requirements.write_text(config.replace(unsafe, ""))
        with pytest.raises(RuntimeError, match="managed AgentGate PreToolUse hook"):
            codex_permissions.require_managed_hook()
    requirements.write_text(config)
    helper.write_text("print('stale hook')")
    with pytest.raises(RuntimeError, match="managed AgentGate PreToolUse hook"):
        codex_permissions.require_managed_hook()


def test_codex_directory_mcp_lists_only_lookup_directory(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def scenario():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "core.tools.directory_mcp", str(tmp_path / "sessions"), str(tmp_path)],
            env={"AGENTGATE_CODEX_APPROVAL_SOCKET": "/unused"},
        )
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
            await client.initialize()
            result = await client.list_tools()
            assert [tool.name for tool in result.tools] == ["lookup_directory"]

    asyncio.run(scenario())
