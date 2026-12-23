"""Workspace tool isolation using the Codex CLI's native sandbox launcher."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from core.config import ADDITIONAL_DIRS, CODEX_SHELL_READ_DIRS


def workspace_profile(workspace: Path, scratch: Path, read_dirs: set[Path],
                      runtime_files: set[Path]) -> str:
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
    mounts.extend(f'{json.dumps(str(path), ensure_ascii=False)}="read"' for path in sorted(runtime_files))
    policy = 'permissions.agentgate={filesystem={":minimal"="read",' + ",".join(mounts)
    policy += '},network={enabled=false}}'
    return policy


@contextmanager
def sandbox_command(executable: str, roots: tuple[Path, ...], argv: list[str], *, python: bool = False):
    """Keep the isolated CLI home and writable scratch alive until the command exits."""
    workspace = roots[0]
    read_dirs = {*roots, *(Path(path).resolve() for path in CODEX_SHELL_READ_DIRS)}
    tools = Path("/Library/Developer/CommandLineTools")
    if tools.is_dir():
        read_dirs.add(tools)
    read_dirs.discard(workspace)
    if python:
        read_dirs.add(Path(sys.base_prefix).resolve())
    with TemporaryDirectory(prefix="agentgate-tool-") as directory:
        private = Path(directory).resolve()
        scratch = private / "scratch"
        scratch.mkdir()
        runtime = set()
        if sys.platform.startswith("linux"):
            # Codex re-executes its native launcher inside the Linux sandbox.
            binary = Path(executable).resolve()
            runtime.add(binary)
            if binary.name == "codex.js":
                runtime.update(binary.parents[2].glob("codex-*/vendor/*/bin/codex"))
        profile = workspace_profile(workspace, scratch, read_dirs, runtime)
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
               if key in os.environ}
        env.update(CODEX_HOME=str(private), TMPDIR=str(scratch))
        yield [executable, "sandbox", "-c", profile, "-P", "agentgate", "--", *argv], env


class WorkspaceSandbox:
    def __init__(self, workspace: str):
        self.workspace = Path(workspace).resolve()
        self.roots = (self.workspace, *(Path(path).resolve() for path in ADDITIONAL_DIRS))
        self.executable = shutil.which("codex")

    def working_directory(self, requested: str | None) -> Path:
        if requested is None:
            return self.workspace
        supplied = Path(requested)
        try:
            resolved = supplied.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            raise ValueError("Working directory does not exist or cannot be resolved.") from None
        if not supplied.is_absolute() or not any(resolved.is_relative_to(root) for root in self.roots):
            raise ValueError("Working directory is outside the session workspace and ADDITIONAL_DIRS.")
        if not resolved.is_dir():
            raise ValueError("Working directory must be an existing directory.")
        return resolved

    def run(self, argv: list[str], cwd: Path, timeout: int, payload: bytes = b"", *,
            python: bool = False) -> tuple[int, bytes, bytes]:
        if sys.platform != "darwin" or self.executable is None:
            raise RuntimeError("Workspace sandbox requires macOS and the Codex CLI.")
        with sandbox_command(self.executable, self.roots, argv, python=python) as (command, env):
            with subprocess.Popen(
                command,
                cwd=cwd, env=env, start_new_session=True, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as process:
                try:
                    stdout, stderr = process.communicate(payload, timeout=timeout)
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                return process.returncode, stdout, stderr
