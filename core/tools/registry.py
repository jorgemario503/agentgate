"""Shared tool registry for the open-model runners.

The three OpenAI-compatible runners (local / fireworks / deepinfra) expose the
same eight tools with identical handlers. This module is the single source of
truth so the registry is not triplicated in each runner.

Per-provider differences are parameters, not module globals:

- ``output_cap``      truncation limit for a single tool result (provider setting)
- ``bash_timeout``    shell-command timeout in seconds (provider setting)
- ``pipeline``        optional ToolResultPipeline -> adds ``tool_result_read``

Claude uses the shared file and shell tools through MCP in workspace mode.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

if TYPE_CHECKING:
    from core.tools.sandbox import WorkspaceSandbox
    from core.handoff import WorkflowSubmissionConfig


@dataclass(frozen=True)
class ToolResult:
    """One execution's return: the model-facing text plus structured facts.

    Returned by the same invocation that did the work, so nothing is shared
    between calls. An earlier design stashed the outcome on the ``Tool``
    object; that is per-*tool*, not per-*call*, so it went stale after a
    refused call and was overwritten by overlapping ones.

    ``outcome`` is ``None`` for tools with no structured notion of success —
    for those, ``status`` is ``"ok"`` unless the text carries a failure prefix.
    """

    text: str
    status: str = "ok"
    failure_kind: str = ""
    #: Verbatim execution facts, e.g. ``{"status": "failed", "exit_code": 1}``.
    outcome: dict | None = None


@dataclass
class Tool:
    """A tool exposed to a model: OpenAI function schema + a sync handler.

    ``handler`` returns the exact text the model sees — unchanged, as a bare
    string. Tools that can report structured facts also supply ``execute``,
    which returns a :class:`ToolResult` and does the work exactly once.

    ``handler`` and ``execute`` must not both perform the work. The dispatcher
    prefers ``execute`` when present and falls back to ``handler``.
    """

    schema: dict
    handler: Callable[[dict], str]
    #: Optional richer entry point returning a :class:`ToolResult`.
    execute: Callable[[dict], "ToolResult"] | None = None


def _tool_schema(name: str, description: str, params: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": params, "required": required},
        },
    }


def _resolve(cwd: str, path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else (Path(cwd) / p)


def _tool_from_execute(execute):
    """Return a handler callable that also carries its ``execute``.

    ``t()`` in :func:`build_tools` supplies the schema, so the factory only has
    to provide the callable. Attaching ``execute`` to the returned function
    keeps one source of truth for the model-facing text: ``handler`` is just
    ``execute(...).text``.
    """
    def handler(args: dict) -> str:
        return execute(args).text
    handler.execute = execute  # type: ignore[attr-defined]
    return handler


def _run_bash(cwd: str, output_cap: int, bash_timeout: int, args: dict):
    """Execute a Bash call once and return (text, outcome).

    The text is byte-identical to what this tool has always returned. The
    outcome is the structured facts a local consumer needs — chiefly the exit
    code — so nobody has to parse the text to learn whether it failed.

    Both are produced together because the process must only run once: an
    "outcome" callback that re-executed the command would double its side
    effects.
    """
    cmd = args.get("command", "")
    if not cmd:
        return "ERROR: no command provided", {"status": "failed", "reason": "no_command"}
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=bash_timeout,
        )
    except subprocess.TimeoutExpired:
        return (f"ERROR: command timed out after {bash_timeout}s",
                {"status": "failed", "reason": "timeout"})
    except Exception as e:
        return f"ERROR: {e}", {"status": "failed", "reason": "exception"}
    out = proc.stdout or ""
    if proc.stderr:
        out += f"\n[stderr]\n{proc.stderr}"
    if proc.returncode != 0:
        out += f"\n[exit {proc.returncode}]"
    text = out[:output_cap] or "(no output)"
    return text, {"status": "ok" if proc.returncode == 0 else "failed",
                  "exit_code": proc.returncode}


def _bash_tool(cwd: str, output_cap: int, bash_timeout: int) -> "Tool":
    """The Bash tool: runs once and returns its own structured outcome."""
    def execute(args: dict) -> ToolResult:
        text, outcome = _run_bash(cwd, output_cap, bash_timeout, args)
        return ToolResult(
            text=text,
            status=outcome["status"],
            failure_kind=str(outcome.get("reason") or ""),
            outcome=outcome,
        )

    return Tool(
        schema=_tool_schema(
            "Bash", "Run a shell command in the session workspace.",
            {"command": {"type": "string"}}, ["command"],
        ),
        handler=lambda args: execute(args).text,
        execute=execute,
    )


def _make_read(cwd: str, output_cap: int):
    def execute(args: dict) -> ToolResult:
        try:
            target = _resolve(cwd, args.get("file_path", ""))
            text = target.read_text()[:output_cap]
            return ToolResult(text=text, outcome={"path": str(target)})
        except Exception as e:
            return ToolResult(
                text=f"ERROR reading {args.get('file_path')}: {e}",
                status="failed", failure_kind="read_error",
            )
    return _tool_from_execute(execute)


def _make_write(cwd: str):
    def execute(args: dict) -> ToolResult:
        try:
            target = _resolve(cwd, args.get("file_path", ""))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(args.get("content", ""))
            return ToolResult(text=f"Wrote {target}",
                              outcome={"path": str(target), "bytes_written":
                                       len(args.get("content", "") or "")})
        except Exception as e:
            return ToolResult(
                text=f"ERROR writing {args.get('file_path')}: {e}",
                status="failed", failure_kind="write_error",
            )
    return _tool_from_execute(execute)


def _make_edit(cwd: str):
    def execute(args: dict) -> ToolResult:
        try:
            target = _resolve(cwd, args.get("file_path", ""))
            text = target.read_text()
            old, new = args.get("old_string", ""), args.get("new_string", "")
            count = text.count(old)
            if not old or count == 0:
                # A match failure is a *structured* fact, not prose to re-read.
                return ToolResult(
                    text=f"ERROR: old_string not found in {target}",
                    status="failed", failure_kind="no_match",
                    outcome={"path": str(target), "matches": 0},
                )
            if count > 1:
                return ToolResult(
                    text=f"ERROR: old_string is ambiguous ({count} matches) in {target}",
                    status="failed", failure_kind="ambiguous_match",
                    outcome={"path": str(target), "matches": count},
                )
            target.write_text(text.replace(old, new, 1))
            return ToolResult(text=f"Edited {target}",
                              outcome={"path": str(target), "matches": 1})
        except Exception as e:
            return ToolResult(
                text=f"ERROR editing {args.get('file_path')}: {e}",
                status="failed", failure_kind="edit_error",
            )
    return _tool_from_execute(execute)


def _make_glob(cwd: str):
    def execute(args: dict) -> ToolResult:
        pattern = args.get("pattern", "")
        base = _resolve(cwd, args.get("path", ".")) if args.get("path") else Path(cwd)
        try:
            matches = sorted(str(p) for p in base.glob(pattern))
        except Exception as e:
            return ToolResult(text=f"ERROR in glob: {e}",
                              status="failed", failure_kind="glob_error")
        return ToolResult(text="\n".join(matches[:200]) or "(no matches)",
                          outcome={"matches": len(matches)})
    return _tool_from_execute(execute)


def _make_grep(cwd: str):
    def execute(args: dict) -> ToolResult:
        pattern = args.get("pattern", "")
        base = _resolve(cwd, args.get("path", ".")) if args.get("path") else Path(cwd)
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return ToolResult(text=f"ERROR: bad regex: {e}",
                              status="failed", failure_kind="bad_regex")
        hits: list[str] = []
        files = [base] if base.is_file() else base.rglob("*")
        for f in files:
            if not f.is_file():
                continue
            try:
                for i, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{f}:{i}:{line[:200]}")
                        if len(hits) >= 200:
                            return ToolResult(
                                text="\n".join(hits) + "\n(truncated at 200)",
                                outcome={"hits": len(hits), "truncated": True},
                            )
            except Exception:
                continue
        return ToolResult(text="\n".join(hits) or "(no matches)",
                          outcome={"hits": len(hits), "truncated": False})
    return _tool_from_execute(execute)


def _make_failure_index(source) -> Callable[[dict], str]:
    """Handler for ``failure_index``.

    ``source`` is a zero-argument callable returning a populated
    :class:`core.context.projection.FailureIndex`. It is resolved lazily on each
    call so the index reflects the archive as it stands *now*, including
    failures recorded since the tool registry was built.
    """
    def handler(args: dict) -> str:
        try:
            index = source()
        except Exception as e:
            return f"ERROR: failure index unavailable: {e}"
        if index is None:
            return "No consolidated failures are recorded for this session."
        query = str(args.get("query", "") or "").strip()
        try:
            limit = int(args.get("limit", 10) or 10)
        except (TypeError, ValueError):
            limit = 10
        return index.render(query, limit)
    return handler


def _make_lookup_directory(store) -> Callable[[dict], str]:
    def handler(args: dict) -> str:
        path = store.lookup_directory(args.get("name", ""))
        return path or f"No directory registered under '{args.get('name')}'."
    return handler


def _make_remember_directory(store) -> Callable[[dict], str]:
    def handler(args: dict) -> str:
        store.remember_directory(args.get("name", ""), args.get("path", ""))
        return f"Remembered '{args.get('name')}' -> {args.get('path')}"
    return handler


_WORKSPACE_TOOLS = {"Bash", "Read", "Write", "Edit", "Glob", "Grep"}


def _file_worker() -> None:
    name, args, output_cap = json.load(sys.stdin)
    cwd = str(Path.cwd())
    factories = {
        "Read": lambda: _make_read(cwd, output_cap),
        "Write": lambda: _make_write(cwd),
        "Edit": lambda: _make_edit(cwd),
        "Glob": lambda: _make_glob(cwd),
        "Grep": lambda: _make_grep(cwd),
    }
    print(json.dumps(asdict(factories[name]().execute(args))))


def _sandboxed_tools(tools: dict[str, Tool], sandbox: WorkspaceSandbox,
                     output_cap: int, timeout: int) -> None:
    # The isolated interpreter receives trusted tool code without mounting the
    # AgentGate checkout or importing from the model's working directory.
    worker = Path(__file__).read_text() + "\n_file_worker()\n"

    def wrap(name: str, tool: Tool) -> Tool:
        if name == "Bash":
            tool.schema["function"]["description"] = "Run a sandboxed shell command. Defaults to the session workspace."
            tool.schema["function"]["parameters"]["properties"]["cwd"] = {"type": "string"}

        def execute(args: dict) -> ToolResult:
            try:
                if name == "Bash":
                    cwd = sandbox.working_directory(args.get("cwd"))
                    code, stdout, stderr = sandbox.run(["/bin/bash", "-c", args["command"]], cwd, timeout)
                    text = (stdout + (b"\n[stderr]\n" + stderr if stderr else b"")).decode(errors="replace")
                    if code:
                        text += f"\n[exit {code}]"
                    status = "failed" if code else "ok"
                    return ToolResult(text[:output_cap] or "(no output)", status=status,
                                      outcome={"status": status, "exit_code": code})
                code, stdout, stderr = sandbox.run(
                    [str(Path(sys.executable).resolve()), "-I", "-S", "-B", "-c", worker],
                    sandbox.workspace, timeout, json.dumps([name, args, output_cap]).encode(), python=True,
                )
                if code:
                    return ToolResult("ERROR: sandboxed file tool failed: " + stderr.decode(errors="replace")[:output_cap],
                                      status="failed", failure_kind="sandbox_execution")
                return ToolResult(**json.loads(stdout))
            except subprocess.TimeoutExpired:
                return ToolResult(f"ERROR: tool timed out after {timeout}s", status="failed", failure_kind="timeout")
            except (ValueError, RuntimeError, OSError) as exc:
                return ToolResult(f"ERROR: {exc}", status="failed", failure_kind="sandbox_execution")

        return Tool(tool.schema, lambda args: execute(args).text, execute)

    for name in sorted(_WORKSPACE_TOOLS):
        tools[name] = wrap(name, tools[name])


def build_tools(
    workspace_path: str,
    store,
    *,
    output_cap: int,
    bash_timeout: int,
    pipeline=None,
    skills_catalog=None,
    failure_index_source=None,
    workflows_enabled: bool = False,
    workflow_registry_dir: str | None = None,
    source_role: str = "implementer",
    workflow_id: str = "WF-001",
    requested_by: str = "agent",
    workflow_submission: WorkflowSubmissionConfig | None = None,
    sandbox: WorkspaceSandbox | None = None,
) -> dict[str, Tool]:
    """Build the shared 8-tool registry (plus conditionals).

    ``output_cap`` and ``bash_timeout`` come from the provider settings, so each
    runner passes its own values; the registry itself holds no module globals.

    ``skills_catalog`` (a ``core.skills.Catalog``) adds the ``skill_read`` and
    ``skill_list`` tools when the skills feature is enabled and the catalog is
    non-empty. When ``None`` (the default) the registry is byte-for-byte the
    same as before skills existed — no extra schema, so disabled mode is
    unchanged.
    """
    def t(name, desc, params, required, handler):
        # A factory may attach `execute` to the callable it returns; carry it
        # onto the Tool so the dispatcher can use the richer entry point.
        return Tool(
            schema=_tool_schema(name, desc, params, required),
            handler=handler,
            execute=getattr(handler, "execute", None),
        )

    tools = {
        "Bash": _bash_tool(workspace_path, output_cap, bash_timeout),
        "Read": t(
            "Read", "Read a text file from the local filesystem.",
            {"file_path": {"type": "string"}}, ["file_path"],
            _make_read(workspace_path, output_cap),
        ),
        "Write": t(
            "Write", "Write (overwrite) a text file on the local filesystem.",
            {"file_path": {"type": "string"}, "content": {"type": "string"}},
            ["file_path", "content"], _make_write(workspace_path),
        ),
        "Edit": t(
            "Edit", "Replace one exact occurrence of old_string with new_string in a file.",
            {"file_path": {"type": "string"}, "old_string": {"type": "string"},
             "new_string": {"type": "string"}},
            ["file_path", "old_string", "new_string"], _make_edit(workspace_path),
        ),
        "Glob": t(
            "Glob", "List files matching a glob pattern.",
            {"pattern": {"type": "string"}, "path": {"type": "string"}},
            ["pattern"], _make_glob(workspace_path),
        ),
        "Grep": t(
            "Grep", "Search file contents for a regular expression.",
            {"pattern": {"type": "string"}, "path": {"type": "string"}},
            ["pattern"], _make_grep(workspace_path),
        ),
        "lookup_directory": t(
            "lookup_directory", "Resolve a known directory name to its absolute path.",
            {"name": {"type": "string"}}, ["name"], _make_lookup_directory(store),
        ),
        "remember_directory": t(
            "remember_directory", "Persist a name -> absolute path mapping for future lookups.",
            {"name": {"type": "string"}, "path": {"type": "string"}},
            ["name", "path"], _make_remember_directory(store),
        ),
    }
    if sandbox is not None:
        _sandboxed_tools(tools, sandbox, output_cap, bash_timeout)
    if pipeline is not None:
        from core.context.tool_pipeline import tool_result_read_handler
        tools["tool_result_read"] = t(
            "tool_result_read",
            "Retrieve the exact original text of a compressed tool result by its "
            "artifact id (bounded by offset/limit).",
            {"artifact_id": {"type": "string"},
             "offset": {"type": "integer"},
             "limit": {"type": "integer"}},
            ["artifact_id"], tool_result_read_handler(pipeline),
        )
    if failure_index_source is not None:
        tools["failure_index"] = t(
            "failure_index",
            "List failures recorded earlier in this session, including ones no "
            "longer shown in context. Returns tool, objective, archive reference "
            "and whether the failure was later resolved. Use it before retrying "
            "an approach, to check whether it already failed.",
            {"query": {"type": "string"},
             "limit": {"type": "integer"}},
            [],
            _make_failure_index(failure_index_source),
        )
    if skills_catalog is not None and skills_catalog.entries:
        from core.skills import read_skill_body, list_line, SkillReadError

        def _skill_read(args: dict) -> str:
            name = args.get("name", "")
            try:
                return read_skill_body(skills_catalog, name)
            except SkillReadError as e:
                return f"ERROR: {e}"

        def _skill_list(args: dict) -> str:
            return list_line(skills_catalog)

        tools["skill_read"] = t(
            "skill_read",
            "Load the full instructions of an available skill by name. Call this "
            "only when a skill is relevant to the current task.",
            {"name": {"type": "string"}}, ["name"], _skill_read,
        )
        tools["skill_list"] = t(
            "skill_list",
            "List every available skill (name + description), including any not "
            "shown in the prompt.",
            {}, [], _skill_list,
        )
    if workflow_submission is not None:
        workflows_enabled = workflow_submission.role == "implementer"
        workflow_registry_dir = str(workflow_submission.registry_dir)
        source_role = workflow_submission.role
        workflow_id = workflow_submission.workflow_id
    if workflows_enabled:
        # Request-only: records an intent, never spawns or approves. Gated so that
        # the default (disabled) registry is byte-for-byte unchanged.
        from pathlib import Path as _Path
        from core.handoff.submit import submit_handoff

        def _milestone_submit(args: dict) -> str:
            if workflow_submission is not None:
                args = {
                    "candidate_commit": args.get("candidate_commit"),
                    "base_commit": args.get("base_commit"),
                    "artifact_references": args.get("artifact_references"),
                    "milestone_id": workflow_submission.milestone_id,
                    "attempt_id": workflow_submission.attempt_id,
                    "idempotency_key": workflow_submission.idempotency_key,
                    "handoff_id": f"HO-{uuid4().hex}",
                }
            return submit_handoff(
                args,
                registry_dir=workflow_registry_dir or "agent-sessions/workflows",
                repo_root=_Path(workspace_path),
                source_role=source_role,
                workflow_id=workflow_id,
                requested_by=requested_by,
            )

        properties = {
            "milestone_id": {"type": "string"},
            "candidate_commit": {"type": "string", "description": "full 40-char git SHA"},
            "base_commit": {"type": "string", "description": "full 40-char git SHA"},
            "target_role": {"type": "string", "enum": ["reviewer"]},
            "requested_action": {"type": "string", "enum": ["review_milestone"]},
            "idempotency_key": {"type": "string"},
            "artifact_references": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "sha256": {"type": "string"},
                    },
                    "required": ["path", "sha256"],
                },
            },
        }
        required = [
            "milestone_id", "candidate_commit", "base_commit",
            "idempotency_key", "artifact_references",
        ]
        if workflow_submission is not None:
            required = ["candidate_commit", "base_commit", "artifact_references"]
            properties = {name: properties[name] for name in required}
        tools["milestone_submit"] = t(
            "milestone_submit",
            "Request an independent review of an immutable candidate commit. This "
            "records a REQUEST only: it does not start an agent, approve anything, "
            "or advance the workflow. A human must authorize the handoff.",
            properties, required,
            _milestone_submit,
        )
    return tools
