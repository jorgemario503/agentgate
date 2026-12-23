import asyncio
import shlex
import shutil
import socket
import subprocess
import sys

import pytest

from core.sessions import SessionStore
from core.tools.registry import build_tools
from core.tools.sandbox import WorkspaceSandbox
from runners import claude
from runners.base import PlatformConfig


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    executable = shutil.which("codex")
    if sys.platform != "darwin" or executable is None:
        pytest.skip("requires macOS and the Codex sandbox launcher")
    help_text = subprocess.run([executable, "sandbox", "--help"], capture_output=True, check=True).stdout
    if b"--permission-profile" not in help_text:
        pytest.skip("requires the Codex permission profile option")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / "source.txt").write_text("registered checkout")
    (project / ".env").write_text("fixture")
    (tmp_path / "outside.txt").write_text("private fixture")
    monkeypatch.setattr("core.tools.sandbox.ADDITIONAL_DIRS", [str(project)])
    return WorkspaceSandbox(str(workspace))


def test_workspace_shell_and_file_tools_share_policy(sandbox):
    workspace, project = sandbox.roots
    outside = workspace.parent / "outside.txt"
    (workspace / "outside-link").symlink_to(outside)
    tools = build_tools(str(workspace), None, output_cap=4000, bash_timeout=10, sandbox=sandbox)
    bash = tools["Bash"].execute
    read = tools["Read"].execute
    write = tools["Write"].execute

    assert bash({"command": "cat source.txt", "cwd": str(project)}).text.strip() == "registered checkout"
    assert "outside the session workspace" in bash({"command": "pwd", "cwd": str(outside.parent)}).text
    assert bash({"command": "printf workspace > workspace.txt"}).status == "ok"
    assert read({"file_path": "workspace.txt"}).text == "workspace"
    assert read({"file_path": str(project / "source.txt")}).text == "registered checkout"
    assert write({"file_path": "direct.txt", "content": "new"}).status == "ok"
    assert (workspace / "direct.txt").read_text() == "new"
    assert write({"file_path": str(project / "source.txt"), "content": "changed"}).status == "failed"
    assert bash({"command": "printf changed > source.txt", "cwd": str(project)}).status == "failed"
    assert (project / "source.txt").read_text() == "registered checkout"
    for path in (outside, workspace / "outside-link", project / ".env"):
        assert read({"file_path": str(path)}).status == "failed"
        assert bash({"command": f"cat {shlex.quote(str(path))}"}).status == "failed"
    assert bash({"command": f"cd {shlex.quote(str(outside.parent))} && cat outside.txt"}).status == "failed"
    assert "private fixture" not in tools["Grep"].execute({"pattern": "private"}).text

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        result = bash({"command": f"/usr/bin/curl --max-time 2 --noproxy '*' {url}"})
        assert result.status == "failed"
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.accept()


def test_workspace_tool_fails_closed_without_launcher(tmp_path):
    sandbox = WorkspaceSandbox(str(tmp_path))
    sandbox.executable = None
    tools = build_tools(str(tmp_path), None, output_cap=4000, bash_timeout=10, sandbox=sandbox)
    result = tools["Bash"].execute({"command": "touch forbidden"})
    assert result.status == "failed"
    assert "requires macOS and the Codex CLI" in result.text
    assert not (tmp_path / "forbidden").exists()


def test_claude_workspace_exposes_only_scoped_tools_and_checks_approval(tmp_path, monkeypatch):
    class FakeClient:
        def __init__(self, options):
            self.options = options

        async def connect(self):
            pass

    monkeypatch.setattr(claude, "ClaudeSDKClient", FakeClient)
    monkeypatch.setenv("SANDBOX_MODE", "workspace")
    monkeypatch.setattr(claude, "create_sdk_mcp_server", lambda *, name, tools: {t.name: t for t in tools})
    runner = claude.ClaudeRunner()
    platform = PlatformConfig(SessionStore(str(tmp_path)))
    calls = []

    async def authorize(name, args, _):
        calls.append((name, args))
        return claude.PermissionResultDeny(message="approval declined")

    monkeypatch.setattr(runner, "_make_permission_callback", lambda *args: authorize)

    async def scenario():
        client = await runner._get_or_create_client("test", str(tmp_path), None, None, platform)
        options = client.options
        assert options.tools == []
        assert options.setting_sources == []
        assert options.strict_mcp_config
        assert isinstance(await options.can_use_tool("Bash", {}, None), claude.PermissionResultDeny)
        bash = options.mcp_servers["workspace"]["Bash"].handler
        blocked = await bash({"command": "pwd", "cwd": str(tmp_path.parent)})
        assert blocked["is_error"]
        assert "outside the session workspace" in blocked["content"][0]["text"]
        assert calls == []
        denied = await bash({"command": "touch forbidden"})
        assert denied["content"][0]["text"] == "approval declined"
        assert calls == [("Bash", {"command": "touch forbidden"})]
        assert not (tmp_path / "forbidden").exists()

    asyncio.run(scenario())


def test_local_runner_checks_sandbox_even_with_auto_approval(sandbox, monkeypatch):
    from core import approvals
    from runners.local import LocalRunner, PermissionResultAllow

    monkeypatch.setenv("SANDBOX_MODE", "workspace")
    workspace, project = sandbox.roots
    platform = PlatformConfig(SessionStore(str(workspace.parent / "sessions")))
    runner = LocalRunner(name="ollama", base_url="http://127.0.0.1:11434", model="testing")
    thread = "workspace-sandbox-auto-approval"

    async def post(_):
        pytest.fail("workspace-mode tool should not ask for chat approval here")

    async def scenario():
        client, _ = await runner._get_or_create_client(thread, str(workspace), post, platform)
        try:
            args = {"command": "pwd", "cwd": str(workspace.parent)}
            denied = await client.can_use_tool("Bash", args)
            assert "outside the session workspace" in denied.message
            args = {"command": "printf changed > source.txt", "cwd": str(project)}
            allowed = await client.can_use_tool("Bash", args)
            assert isinstance(allowed, PermissionResultAllow)
            result = await client._run_handler(client.tools["Bash"], args)
            assert result.status == "failed"
            assert (project / "source.txt").read_text() == "registered checkout"
        finally:
            await client.disconnect()

    approvals.enable_auto_approve(thread)
    try:
        asyncio.run(scenario())
    finally:
        approvals.disable_auto_approve(thread)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, [None, None, None, None, None, None]),
        ("", [None, None, None, None, None, None]),
        ("local", ["local", None, None, None, None, None]),
        ("workspace", ["workspace", "workspace", "workspace", "workspace", None, None]),
    ],
)
def test_sandbox_mode_selection(raw, expected, monkeypatch):
    from core.config import sandbox_mode_for

    monkeypatch.delenv("AGENTGATE_SET", raising=False)
    if raw is None:
        monkeypatch.delenv("SANDBOX_MODE", raising=False)
    else:
        monkeypatch.setenv("SANDBOX_MODE", raw)
    runners = ("codex", "claude", "ollama", "mlx", "fireworks", "deepinfra")
    assert [sandbox_mode_for(runner) for runner in runners] == expected


@pytest.mark.parametrize("legacy_key", ["CODEX_SANDBOX_MODE", "AGENTGATE_SANDBOX_MODE"])
def test_legacy_sandbox_mode_is_ignored(legacy_key, monkeypatch):
    from core.config import sandbox_mode_for

    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    monkeypatch.delenv("AGENTGATE_SET", raising=False)
    monkeypatch.setenv(legacy_key, "workspace")
    assert sandbox_mode_for("codex") is None
    assert sandbox_mode_for("claude") is None
    assert sandbox_mode_for("ollama") is None


def test_codex_terminal_isolates_approved_commands(sandbox):
    from runners.codex_permissions import _run_terminal

    workspace, project = sandbox.roots

    async def scenario():
        for cwd, command, allowed in (
            (workspace, "echo ok > result.txt", True),
            (project, "cat source.txt", True),
            (project, "touch forbidden", False),
            (project, "cat .env", False),
            (workspace, "cat ../outside.txt", False),
        ):
            result = await _run_terminal(command, cwd, sandbox.roots, sandbox.executable)
            assert (result["exit_code"] == 0) == allowed, result
        assert (workspace / "result.txt").read_text() == "ok\n"
        assert not (project / "forbidden").exists()

    asyncio.run(scenario())


def test_codex_workspace_never_retries_on_host_when_launcher_missing(tmp_path):
    from runners.codex_permissions import _run_terminal

    result = asyncio.run(_run_terminal(
        "touch unexpected", tmp_path, (tmp_path,), str(tmp_path / "missing-codex"),
    ))
    assert "error" in result
    assert not (tmp_path / "unexpected").exists()
