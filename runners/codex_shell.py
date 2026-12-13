"""Execute an AgentGate-approved shell command in a Codex OS sandbox."""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from core.config import CODEX_SHELL_READ_DIRS


SHELL_TIMEOUT = 120
_OUTPUT_CAP = 8000


async def run_shell(executable: str, command: str, cwd: Path, scope: Path) -> dict:
    with TemporaryDirectory(prefix="agentgate-shell-") as directory:
        return await _run_sandboxed(executable, command, cwd, scope, Path(directory).resolve())


async def _run_sandboxed(executable: str, command: str, cwd: Path, scope: Path, scratch: Path) -> dict:
    profile = "agentgate_shell_" + secrets.token_hex(8)
    # Keep trusted toolchain installations available without granting the
    # sandbox blanket read access to the operator's home directory.
    runtime_dirs = list(CODEX_SHELL_READ_DIRS)
    mac_tools = Path("/Library/Developer/CommandLineTools")
    if sys.platform == "darwin" and mac_tools.is_dir():
        runtime_dirs.append(str(mac_tools))
    read_dirs = "".join(f'{json.dumps(directory, ensure_ascii=False)}="read",'
                        for directory in dict.fromkeys(runtime_dirs))
    policy = (
        f'permissions.{profile}={{filesystem={{":minimal"="read",{read_dirs}'
        f'{json.dumps(str(scratch), ensure_ascii=False)}="write",'
        '":workspace_roots"={"."="write",".env"="deny","**/.env"="deny",'
        '".env.*"="deny","**/.env.*"="deny"}},network={enabled=false}}'
    )
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
           if name in os.environ}
    env["TMPDIR"] = str(scratch)
    try:
        process = await asyncio.create_subprocess_exec(
            executable, "sandbox", "--permission-profile", profile,
            "--include-managed-config", "--cd", str(scope), "-c", policy, "--",
            "/bin/bash", "-c", 'cd -- "$1" && exec /bin/bash -c "$2"', "agentgate",
            str(cwd), command,
            cwd=scope, env=env, start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError:
        return {"status": "error", "message": "Could not start the Codex command sandbox."}
    output = bytearray()
    truncated = False
    try:
        async with asyncio.timeout(SHELL_TIMEOUT):
            while data := await process.stdout.read(65536):
                remaining = _OUTPUT_CAP - len(output)
                truncated |= len(data) > remaining
                output.extend(data[:remaining])
            exit_code = await process.wait()
    except TimeoutError:
        return {"status": "timeout", "message": f"Command timed out after {SHELL_TIMEOUT} seconds."}
    finally:
        # End any children still running in this command's process group.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        with suppress(TimeoutError):
            await asyncio.wait_for(process.communicate(), timeout=2)
    return {
        "status": "ok" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "output": output.decode(errors="replace"),
        "truncated": truncated,
    }
