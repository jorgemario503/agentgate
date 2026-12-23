"""AgentGate directory, terminal, and question tools for Codex."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
from contextlib import suppress
from pathlib import Path

from core.sessions import SessionStore


def _directory(path: Path) -> Path | None:
    try:
        resolved = path.resolve(strict=True)
        return resolved if resolved.is_dir() else None
    except (OSError, ValueError, RuntimeError):
        return None


def _git_details(path: Path, scope: Path) -> dict:
    # Limit repository discovery to the configured scope and run a fixed
    # metadata query with no inherited Git overrides.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CEILING_DIRECTORIES": str(scope.parent),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    git = ["git", "-C", str(path)]
    try:
        checkout = subprocess.run(
            [*git, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, errors="replace", timeout=3, env=env,
        )
        if checkout.returncode or not checkout.stdout.strip():
            return {}
        root = Path(checkout.stdout.rstrip("\n")).resolve()
        if not root.is_relative_to(scope):
            return {}
        branch = subprocess.run(
            [*git, "branch", "--show-current"],
            capture_output=True, text=True, errors="replace", timeout=3, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return {"checkout": str(root), "branch": branch.stdout.strip() or None} if not branch.returncode else {}


def lookup_directory(name: str, store: SessionStore, roots: tuple[Path, ...]) -> dict:
    """Find a saved alias, configured directory, or direct child by name."""
    name = name.strip()
    if not name or Path(name).name != name or name in {".", ".."}:
        return {"status": "invalid_name"}

    alias = store.lookup_directory(name) if Path(store.directories_file).is_file() else None
    saved = _directory(Path(alias)) if isinstance(alias, str) and Path(alias).is_absolute() else None
    if saved is not None and any(saved.is_relative_to(root) for root in roots):
        matches = {saved}
    else:
        matches = set()
        for root in roots:
            candidate = _directory(root if root.name == name else root / name)
            if candidate is not None and candidate.is_relative_to(root):
                matches.add(candidate)
    if not matches:
        return {"status": "not_found"}
    if len(matches) > 1:
        return {"status": "ambiguous", "paths": sorted(map(str, matches))}
    path = matches.pop()
    scope = max((root for root in roots if path.is_relative_to(root)), key=lambda root: len(root.parts))
    return {"status": "found", "path": str(path), **_git_details(path, scope)}


async def request_terminal(command: str, cwd: str) -> dict:
    return await _request_turn(
        {"terminal": {"command": command, "cwd": cwd}},
        denied="Terminal command was blocked or its approval was declined.",
        unavailable="The AgentGate terminal bridge is unavailable.",
    )


async def _request_turn(payload: dict, *, denied: str, unavailable: str) -> dict:
    try:
        request = {**payload, "token": os.environ["AGENTGATE_CODEX_APPROVAL_TOKEN"]}
        reader, writer = await asyncio.open_unix_connection(
            os.environ["AGENTGATE_CODEX_APPROVAL_SOCKET"], limit=1024 * 1024,
        )
        try:
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            response = await reader.readline()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
        if response == b"deny\n":
            return {"error": denied}
        if response:
            return json.loads(response)
    except (KeyError, ValueError, OSError):
        pass
    return {"error": unavailable}


def main() -> None:
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP as MCPServer
    from mcp.types import ToolAnnotations

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_base")
    parser.add_argument("directories", nargs="+", type=Path)
    # Running bots may still launch a new helper with the previous flag.
    parser.add_argument("--terminal", "--local-terminal", action="store_true")
    parser.add_argument("--ask-user", action="store_true")
    args = parser.parse_args()
    store = SessionStore(args.session_base)
    roots = tuple(root for path in args.directories if (root := _directory(path)) is not None)
    server = MCPServer("AgentGate workspace")

    @server.tool(name="lookup_directory", annotations=ToolAnnotations(readOnlyHint=True))
    def lookup(name: str) -> dict:
        """Find a known folder and inspect its Git checkout and active branch."""
        return lookup_directory(name, store, roots)

    if args.terminal:
        @server.tool()
        async def run_terminal(command: str, cwd: str | None = None) -> dict:
            """Run an approved shell command through AgentGate. Pass an absolute working directory for a project."""
            return await request_terminal(command, cwd if cwd is not None else str(args.directories[0]))

    if args.ask_user:
        @server.tool()
        async def ask_user(question: str) -> dict:
            """Ask one concise question in the originating chat and wait for the user's answer."""
            return await _request_turn(
                {"question": question},
                denied="The question was rejected by AgentGate.",
                unavailable="The AgentGate question bridge is unavailable.",
            )

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
