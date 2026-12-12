"""Passive structured execution observation (SPEC-007 M02).

Design constraints this module must satisfy
-------------------------------------------
* **Structured, not prose** (DEC-905). Every fact here comes from ``ToolResult``
  or from the runner's own execution record — never from parsing a reply.
* **No model interaction, no promotion** (Amendment 2 §B1). Nothing in this file
  calls a builder that would create a *knowledge* asset, and there is no
  recurrence threshold. It records what happened; interpretation is the
  consumer's business.
* **Bounded** (§B2). A turn experience keeps at most
  :data:`MAX_EVIDENCE_REFS` references plus exact counts. The archive remains
  the authority for the omissions, so nothing is lost — only uncounted.
* **Non-blocking but observable** (owner requirement). A persistence failure is
  recorded in :attr:`CaptureBuffer.problems` and printed; it never propagates
  into the turn.
* **No duplicate-producing fallback** (owner requirement). If the installed
  agentdb cannot replace atomically, the write is *refused and reported*, not
  downgraded to an append that would leave two live rows for one key.

What is deliberately absent
---------------------------
No event bus, no registry, no relation-per-occurrence, no injection change, no
tool-selection policy, no model-facing tool, no inference. Adding a record kind
means adding a row to :data:`OBSERVED_KINDS`, not a framework.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
from dataclasses import dataclass, field
from typing import Any, Optional
from uuid import uuid4

#: Key namespace for turn experiences (Q-11, approved). Kept separate from
#: ``memory/knowledge/`` so M04 can decide independently what to discover.
EXPERIENCE_PREFIX = "memory/experience/"

#: Producer tag for *live* observation, distinct from the archive-derived tag
#: used by ``tools/archive_derivation.py`` (Amendment 1 §A7).
PRODUCER_LIVE = "agentgate.passive.v2/live"

#: Bounded references per turn (Amendment 2 §B2.1). The archive holds the rest.
MAX_EVIDENCE_REFS = 8

#: Compact references used by legacy bodies and optional artifact hints.
MAX_REF_FIELD_CHARS = 24

#: Target for one turn record, including the inline evidence references.
MAX_TURN_RECORD_BYTES = 1024

#: Entries retained per status/tool map when the record still exceeds the
#: ceiling after references are exhausted. ``occurrence_count`` stays exact.
TRUNCATED_MAP_ENTRIES = 6

#: Turn-level outcome vocabulary. ``finalized`` is NOT success — a turn can be
#: finalized after a failure or an interruption (Q-10).
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"

#: The record kinds this milestone observes. Extending coverage is a data change.
OBSERVED_KINDS = ("tool_occurrence", "file_occurrence", "skill_occurrence")

#: Tools whose structured ``outcome`` describes a file operation.
_FILE_TOOLS = frozenset({"Read", "Write", "Edit"})


@dataclass
class Occurrence:
    """One executed (or refused) tool call, as structured facts."""

    tool_call_id: str
    tool: str
    status: str
    failure_kind: str = ""
    #: True when a handler actually ran. A denial or a schema refusal is False.
    executed: bool = True
    message_index: Optional[int] = None
    artifact_id: str = ""
    #: Bytes of model-facing text, so repetition is measurable later.
    text_bytes: int = 0
    #: Structured outcome payload, when the tool supplied one.
    outcome: dict = field(default_factory=dict)
    call: Optional[dict] = None
    result_message: Optional[dict] = None
    result_transforms: tuple[str, ...] = ()
    source_request_id: str | None = None

    def as_dict(self) -> dict:
        body = {
            "tool": self.tool,
            "status": self.status,
            "executed": self.executed,
            "tool_call_id": self.tool_call_id,
            "message_index": self.message_index,
            "text_bytes": self.text_bytes,
        }
        if self.failure_kind:
            body["failure_kind"] = self.failure_kind
        if self.artifact_id:
            body["artifact_id"] = self.artifact_id
        if self.source_request_id:
            body["source_request_id"] = self.source_request_id
        return body


def _count(seq) -> dict:
    out: dict = {}
    for item in seq:
        out[item] = out.get(item, 0) + 1
    return out


@dataclass
class CaptureBuffer:
    """Per-session accumulation, flushed once per turn at finalize.

    Holds occurrences rather than emitting as they happen: a turn's experience
    is the unit of persistence (Q-10), and buffering keeps the tool path free of
    I/O.
    """

    session_id: str
    occurrences: list = field(default_factory=list)
    turn_num: int = 0
    turn_id: str = ""
    workspace_path: str = ""
    #: Non-fatal problems, surfaced to the operator and never raised.
    problems: list = field(default_factory=list)

    def record(self, occurrence: Occurrence) -> None:
        self.occurrences.append(occurrence)

    def file_activity(self) -> dict:
        """Return reads, writes, and edits confirmed by tool execution."""
        return _file_facts(self.occurrences)

    def archive_entries(self) -> list[dict]:
        """Return every captured tool call and result in reference order."""
        entries = []
        for index, occurrence in enumerate(self.occurrences):
            call, result = occurrence.call, occurrence.result_message
            if (
                call is None or result is None
                or call.get("id") != occurrence.tool_call_id
                or result.get("role") != "tool"
                or result.get("tool_call_id") != occurrence.tool_call_id
            ):
                raise ValueError("captured tool call has no matching result")
            entries.append({
                "call": call,
                "result": result,
                "observation": {
                    **occurrence.as_dict(), "message_index": index, "outcome": occurrence.outcome,
                    **({"result_transforms": list(occurrence.result_transforms)}
                       if occurrence.result_transforms else {}),
                },
            })
        return entries

    # -- turn experience ------------------------------------------------
    def take_turn(self, *, turn_num: int, outcome: str = STATUS_COMPLETED, archive_ref: str = "") -> dict:
        """Consume and clear this turn's occurrences, returning the record body."""
        items = list(self.occurrences)
        self.occurrences.clear()
        self.turn_num = turn_num
        refs = [
            {
                "session_id": self.session_id,
                "message_index": index if archive_ref else o.message_index,
                "tool_call_id": o.tool_call_id if archive_ref else o.tool_call_id[:MAX_REF_FIELD_CHARS],
                **({"artifact_id": o.artifact_id[:MAX_REF_FIELD_CHARS]} if o.artifact_id else {}),
            }
            for index, o in enumerate(items)
            if archive_ref or o.message_index is not None
        ]
        identity = {"turn_id": self.turn_id, "archive_ref": archive_ref} if archive_ref else {"turn": turn_num}
        body = {
            "kind": "turn_experience",
            "session_ref": self.session_id,
            **identity,
            "outcome": outcome,
            "calls": len(items),
            "by_status": _count(o.status for o in items),
            "tools": _count(o.tool for o in items),
            "failure_kinds": _count(o.failure_kind for o in items if o.failure_kind),
            "files": _file_facts(items),
            "skills": _skill_facts(items),
            "evidence": refs[:MAX_EVIDENCE_REFS],
            "occurrence_count": len(items),
            "evidence_omitted": max(0, len(refs) - MAX_EVIDENCE_REFS),
            "producer": PRODUCER_LIVE,
            "inferred": False,
        }
        if archive_ref and body["files"] and experience_size({
            **body, "evidence": refs[:1], "evidence_omitted": len(refs) - 1,
        }) > MAX_TURN_RECORD_BYTES:
            # Prefer a usable evidence reference to repeating file paths.
            # The archive already has every path and its corresponding result.
            body["files"] = {}
            body["file_counts"] = _file_facts(items, counts_only=True)
            body["truncated"] = True

        while experience_size(body) > MAX_TURN_RECORD_BYTES and body["evidence"]:
            body["evidence"].pop()
            body["evidence_omitted"] += 1
        if experience_size(body) > MAX_TURN_RECORD_BYTES:
            # Still over with no references left: an extreme session id or a very
            # wide status/tool map. Shorten the fixed fields rather than emit an
            # oversized record. Nothing authoritative lives here — the archive is
            # the record of what happened, this is a bounded index into it.
            body["session_ref"] = body["session_ref"][:MAX_REF_FIELD_CHARS]
            for field_name in ("by_status", "tools", "failure_kinds"):
                body[field_name] = dict(
                    list(body[field_name].items())[:TRUNCATED_MAP_ENTRIES]
                )
            body["truncated"] = True
            while experience_size(body) > MAX_TURN_RECORD_BYTES and body["session_ref"]:
                body["session_ref"] = body["session_ref"][:-1]
        return body

    def report(self, message: str) -> None:
        """Record a non-fatal problem and surface it once."""
        self.problems.append(message)
        print(f"[memory] {message}")


def _file_facts(items: list, *, counts_only: bool = False) -> dict:
    """File operations that were *directly observable* in a structured outcome.

    Only what the tool reported: never a path guessed from prose.
    """
    reads, writes, edits = [], [], []
    for o in items:
        if o.tool not in _FILE_TOOLS or not o.executed or o.status != "ok":
            continue
        path = str(o.outcome.get("path") or "")
        if not path:
            continue
        if o.tool == "Read":
            reads.append(path)
        elif o.tool == "Write":
            writes.append({"path": path, "bytes": o.outcome.get("bytes_written", 0)})
        elif o.tool == "Edit":
            edits.append(path)
    if counts_only:
        return {kind: len(entries) for kind, entries in (
            ("read", reads), ("written", writes), ("edited", edits),
        ) if entries}
    facts: dict = {}
    if reads:
        facts["read"] = sorted(set(reads))[:MAX_EVIDENCE_REFS]
    if writes:
        facts["written"] = writes[:MAX_EVIDENCE_REFS]
    if edits:
        facts["edited"] = sorted(set(edits))[:MAX_EVIDENCE_REFS]
    return facts


def _skill_facts(items: list) -> dict:
    """Skill activations that were directly observable as a tool result."""
    names: dict = {}
    for o in items:
        if o.tool != "skill_read":
            continue
        name = str(o.outcome.get("skill") or o.outcome.get("name") or "")
        if name:
            names[name] = o.status
    return names


def experience_key(*, session_id: str, turn_num: int = 0, turn_id: str = "") -> str:
    """Stable key from session + turn identity (Q-11).

    Repository and environment are *metadata*, not key segments, so a session
    that touches two repositories still has one turn record per turn.
    """
    from core.memory import slugify

    session = slugify(session_id, limit=40)
    turn = turn_id or f"{int(turn_num):04d}"
    return f"{EXPERIENCE_PREFIX}{session}/turn-{turn}"


# ---------------------------------------------------------------------------
# Persistence — non-blocking, observable, and never duplicate-producing.
# ---------------------------------------------------------------------------

_APPEND_POLICY = "append"
_REPLACE_POLICY = "replace"


def write_policy(db: Any) -> str:
    """Which write contract the installed agentdb offers.

    ``replace`` only when ``write`` actually accepts the keyword. A feature
    check, not a version guess.

    Keyword-only parameters are checked across the whole signature, and any
    failure to introspect is treated as "no replace" — the safe answer, since
    the alternative is an append that would leave duplicate rows. ``ValueError``
    is caught alongside ``TypeError`` because ``inspect.signature`` raises it for
    a bound method whose ``__signature__`` is keyword-only (measured on 3.14).
    """
    write = getattr(db, "write", None)
    if write is None:
        return _APPEND_POLICY
    try:
        return _REPLACE_POLICY if "replace" in _param_names(write) else _APPEND_POLICY
    except (TypeError, ValueError):
        return _APPEND_POLICY


def _param_names(func: Any) -> set:
    """Parameter names of ``func``, across the ways it can be introspected.

    Three shapes occur in practice: a plain function, a bound method, and a
    bound method whose ``__signature__`` was assigned on the underlying
    function (which ``inspect.signature`` rejects with ``ValueError`` for
    keyword-only parameters). All three must be read, or a real upstream
    ``replace=`` implementation could be misclassified as append-only.
    """
    seen: set = set()
    candidates = (func, getattr(func, "__func__", None))
    last: Exception | None = None
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            seen |= set(inspect.signature(candidate).parameters)
        except (TypeError, ValueError) as exc:
            last = exc
    if seen:
        return seen
    explicit = getattr(getattr(func, "__func__", func), "__signature__", None)
    if explicit is not None:
        return set(explicit.parameters)
    if last is not None:
        raise last
    return seen


def can_write_durably(db: Any) -> bool:
    """Production activation gate (owner requirement).

    Until the upstream atomic-replace contract exists, a repeat write for the
    same turn would leave two live rows. Rather than silently downgrade to that,
    callers use this to decide whether to persist at all.
    """
    return write_policy(db) == _REPLACE_POLICY


def persist_turn_experience(
    db: Any,
    body: dict,
    *,
    session_id: str,
    agent_id: str,
    repository_id: str = "",
    environment: str = "",
    task_type: str = "",
    buffer: Optional[CaptureBuffer] = None,
) -> Optional[Any]:
    """Store one turn experience. Returns the stored asset, or ``None``.

    Refuses (returns ``None``) when the installed agentdb cannot replace
    atomically: an append would create a second live row for the same turn.
    The refusal is reported, never raised (owner requirement).
    """
    key = experience_key(session_id=session_id, turn_num=body.get("turn", 0),
                         turn_id=body.get("turn_id", ""))
    policy = write_policy(db)
    if policy != _REPLACE_POLICY:
        message = (
            f"turn experience NOT persisted ({key}): installed agentdb has no "
            "atomic replace; refusing an append that would leave duplicate rows"
        )
        if buffer is not None:
            buffer.report(message)
        return None
    try:
        return db.assets.put(
            key,
            body,
            agent_id=agent_id,
            type="turn_experience",
            session_id=session_id,
            metadata={
                "repository_id": repository_id or None,
                "environment": environment or None,
                "task_type": task_type or None,
            },
            replace=True,
        )
    except Exception as exc:  # non-blocking, observable
        if buffer is not None:
            buffer.report(f"turn experience persist failed for {key}: {exc}")
        return None


def experience_size(body: dict) -> int:
    """Serialized size in bytes — the overhead measurement."""
    return len(json.dumps(body, sort_keys=True).encode("utf-8"))


# ---------------------------------------------------------------------------
# Scope metadata (owner requirement: populate from authoritative context)
# ---------------------------------------------------------------------------

#: Used when no authoritative source can name the value. Never guessed from
#: conversation text, a process-wide setting, or the operator's reach registry.
UNKNOWN = "unknown"

#: Default environment label for a locally-run open-model bot. AgentGate is
#: single-deployment and has no environment configuration of its own, so this
#: is the honest constant: these bots run on the operator's own host against
#: their own workspace, not against a staged service. An operator with a real
#: deployment tier should supply it rather than have it inferred.
DEFAULT_ENVIRONMENT = "local"


def environment_label(configured: str = "") -> str:
    """The environment for scope metadata.

    Precedence: an explicit runner value, then AGENTGATE_ENV if an operator set
    one, then :data:`DEFAULT_ENVIRONMENT`. Never ``unknown`` unless the operator
    explicitly disables naming — a memory scope with no environment at all
    cannot be filtered on, and AgentGate always knows these bots run locally.
    """
    if (configured or "").strip():
        return configured.strip()
    try:
        import os

        env = (os.environ.get("AGENTGATE_ENV") or "").strip()
    except Exception:
        env = ""
    return env or DEFAULT_ENVIRONMENT


def resolve_scope_metadata(
    *,
    workspace_path: str = "",
    candidates: Optional[list] = None,
    environment: str = "",
) -> dict:
    """Repository and environment for a turn record, or ``unknown``.

    ``candidates`` are paths *this session* has evidence for — the same input
    ``find_repo_root`` already uses for the repo map, so memory metadata and
    injected context cannot disagree about which repository a session is in.

    Deliberately no fallbacks that could be wrong:
    * not the workspace's enclosing checkout (it is a scratch dir inside
      AgentGate, not the user's project — the bug ``find_repo_root`` exists to
      prevent);
    * not ``ADDITIONAL_DIRS`` (the operator's reach registry, not the task);
    * not a process-wide configured value (a shared bot serves several threads).

    An unresolvable value is recorded as :data:`UNKNOWN` rather than omitted, so
    a consumer can distinguish "not known" from "not recorded".
    """
    repository_id = UNKNOWN
    try:
        if workspace_path:
            from core.context.repo_map import find_repo_root, _is_git_root

            root = find_repo_root(workspace_path, candidates=list(candidates or []))
            # ``find_repo_root`` also returns a bare, non-repository working
            # directory — correct for a repo *map*, wrong as a memory scope: it
            # would label /tmp as a project named "tmp". A memory scope requires
            # an actual repository root.
            if root is not None and _is_git_root(root):
                repository_id = root.name or UNKNOWN
    except Exception:
        repository_id = UNKNOWN
    return {
        "repository_id": repository_id,
        "environment": environment_label(environment),
    }


def buffer_for(store: dict, session_id: str) -> "CaptureBuffer":
    """Return (creating if needed) the session's buffer from ``store``.

    One accessor so every runner wires capture identically instead of each
    growing its own get-or-create copy.
    """
    buf = store.get(session_id)
    if buf is None:
        buf = CaptureBuffer(session_id=session_id)
        store[session_id] = buf
    return buf


# ---------------------------------------------------------------------------
# Shared runner surface (owner: "no duplicated logic, no new framework")
#
# Three small functions. Every runner calls these; none re-implements them.
# ---------------------------------------------------------------------------

#: Terminal outcomes a turn can end with. Finalization is never an implication
#: of success (Q-10).
_OUTCOME_BY_TASK_RESULT = {
    "task_complete": STATUS_COMPLETED,
    "task_failed": STATUS_FAILED,
    "task_cancelled": STATUS_INTERRUPTED,
}


def observe_tool_call(
    store: dict,
    session_id: str,
    *,
    tool_call_id: str,
    tool: str,
    status: str,
    failure_kind: str = "",
    executed: bool = True,
    message_index: Optional[int] = None,
    artifact_id: str = "",
    text_bytes: int = 0,
    outcome: Optional[dict] = None,
    call: Optional[dict] = None,
    result_message: Optional[dict] = None,
    result_transforms: tuple[str, ...] = (),
    source_request_id: str | None = None,
) -> None:
    """Record one operation. Never raises; never blocks the tool path.

    The single observation entry point for every runner, so a status that one
    runner reports cannot be dropped by another's private copy.
    """
    try:
        buffer_for(store, session_id).record(Occurrence(
            tool_call_id=tool_call_id,
            tool=tool,
            status=status or "failed",
            failure_kind=failure_kind or "",
            executed=bool(executed),
            message_index=message_index,
            artifact_id=artifact_id or "",
            text_bytes=int(text_bytes or 0),
            outcome=dict(outcome or {}),
            call=call,
            result_message=result_message,
            result_transforms=result_transforms,
            source_request_id=source_request_id,
        ))
    except Exception as e:  # observation must never break a turn
        print(f"[memory] observation error: {e}")


def begin_turn_capture(
    store: dict,
    session_id: str,
    *,
    store_base: str | os.PathLike,
    runner_name: str,
    message_id: str | int | None,
    workspace_path: str = "",
) -> CaptureBuffer:
    """Stage a turn identity before tool execution.

    Transport message IDs identify redeliveries. A host without one starts a
    new turn with a generated ID. The namespace separates platforms and runners
    even if they share an AgentDB file and use the same thread and agent IDs.
    """
    if message_id is None or message_id == "":
        turn_id = uuid4().hex
    else:
        scope = [os.path.abspath(store_base), runner_name, session_id, str(message_id)]
        turn_id = hashlib.sha256(json.dumps(scope).encode("utf-8")).hexdigest()[:32]
    capture = CaptureBuffer(session_id=session_id, turn_id=turn_id, workspace_path=workspace_path)
    store[session_id] = capture
    return capture


def outcome_for(task_outcome_type: str, default: str = STATUS_COMPLETED) -> str:
    """Map a host task-outcome label onto the turn vocabulary."""
    return _OUTCOME_BY_TASK_RESULT.get(task_outcome_type, default)


def _can_archive_turn(db: Any, agent_id: str, capture: CaptureBuffer) -> bool:
    """Apply AgentDB's loaded policy before retaining additional evidence on disk."""
    # AgentDB 0.11 has no public write preflight. Reuse its loaded router so a
    # denial stops the archive as well. The actual asset write checks it again.
    router = db._permissions
    if router is None:
        return True
    from agentdb.governance.permission_router import PermissionDenied

    key = experience_key(session_id=capture.session_id, turn_id=capture.turn_id)
    trust_zone = "agent_inferred"
    try:
        router.check_write(key, agent_id, trust_zone)
    except PermissionDenied as exc:
        db.audit_log.append("permission_denied", {
            "key": key, "agent_id": agent_id, "trust_zone": trust_zone, "reason": str(exc),
        })
        return False
    return True


def flush_turn_experience(
    store: dict,
    session_id: str,
    *,
    turn_num: int = 0,
    task_outcome_type: str,
    db: Any,
    agent_id: str,
    persist_history: Optional[Any] = None,
    clients: Optional[dict] = None,
    scope: Optional[dict] = None,
    default_outcome: str = STATUS_COMPLETED,
) -> dict:
    """The one turn-finalization path for every runner.

    Runners save the active transcript and the independent evidence archive before
    writing experience to AgentDB. Finalization clears the buffer on every path.

    Returns a small report: ``{"cleared", "persisted", "reason"}``. Never raises.
    """
    report = {"cleared": False, "persisted": False, "reason": ""}
    try:
        buf = store.get(session_id)
        if buf is None:
            report.update(cleared=True, reason="no_buffer")
            return report
        if not getattr(buf, "occurrences", None):
            store.pop(session_id, None)
            report.update(cleared=True, reason="empty")
            return report

        history_durable = True
        if clients is not None:
            history_durable = flush_session_history(clients, session_id)
        elif persist_history is not None:
            try:
                history_durable = bool(persist_history())
            except Exception as e:
                buf.report(f"history flush failed: {e}")
                history_durable = False

        if not history_durable:
            report.update(reason="history_not_durable")
            buf.report(
                f"turn experience not persisted (turn {turn_num}): history not "
                "durably saved, so its evidence references would dangle"
            )
            return report
        if db is None or not can_write_durably(db):
            report.update(reason="write_gate_closed")
            buf.report(
                f"turn experience not persisted (turn {turn_num}): agentdb lacks "
                "atomic replace; append fallback refused"
            )
            return report

        archive_ref = ""
        if clients is not None:
            if not buf.turn_id:
                report.update(reason="missing_turn_identity")
                buf.report("turn experience not persisted: missing turn identity")
                return report
            if not _can_archive_turn(db, agent_id, buf):
                report.update(reason="permission_denied")
                buf.report("turn experience not persisted: write denied by AgentDB policy")
                return report
            client = clients[session_id]
            try:
                archive_ref = client.session_store.save_turn_evidence(buf.archive_entries())
            except (OSError, TypeError, ValueError):
                report.update(reason="evidence_not_durable")
                buf.report("turn experience not persisted: could not save tool evidence")
                return report

        body = buf.take_turn(
            turn_num=turn_num,
            outcome=outcome_for(task_outcome_type, default_outcome),
            archive_ref=archive_ref,
        )
        if scope is None and clients is not None:
            scope = resolve_scope_metadata(workspace_path=buf.workspace_path)
        scope = scope or {}
        stored = persist_turn_experience(
            db, body,
            session_id=session_id,
            agent_id=agent_id,
            repository_id=scope.get("repository_id", UNKNOWN),
            environment=scope.get("environment", UNKNOWN),
            buffer=buf,
        )
        report["persisted"] = stored is not None
        report["reason"] = "persisted" if stored is not None else "write_failed"
        return report
    except Exception as e:  # never propagate
        report["reason"] = f"error: {e}"
        print(f"[memory] turn experience error: {e}")
        return report
    finally:
        # Terminal-path cleanup: no buffer survives its turn, whatever happened
        # above. Without this, a disabled gate would grow one buffer per session
        # for the life of the process.
        finished = store.pop(session_id, None)
        if finished is not None:
            finished.occurrences.clear()
        report["cleared"] = True


def flush_session_history(clients: dict, session_id: str) -> bool:
    """Save the active conversation history before finalizing turn capture."""
    client = (clients or {}).get(session_id)
    if client is None:
        return False
    try:
        client.session_store.save(client.session_id, client.messages)
        return True
    except Exception as e:
        print(f"[memory] history flush failed for {session_id}: {e}")
        return False
