"""Tool-call argument parsing and schema validation.

One implementation, shared by every open-model runner. Before this module the
parse function existed three times verbatim (``runners/deepinfra.py``,
``fireworks.py``, ``local.py``) and collapsed every failure mode into ``{}``:

    ''            -> {}      (no arguments sent)
    '{}'          -> {}      (genuinely empty)
    '{"a": ls}'   -> {}      (malformed JSON)
    '{"a": "x'    -> {}      (truncated payload)
    '[1,2]'       -> {}      (wrong top-level type)

Four different problems, one indistinguishable value. The dispatcher then ran
the handler with ``{}``, and handlers treated a missing key as an intentional
empty value — ``Write`` with no ``content`` wrote a zero-byte file and reported
``Wrote <path>``. The model was told its operation succeeded.

This module returns the *reason* alongside the arguments so the dispatcher can
refuse invalid operations before any side effect, and tell the model what was
actually wrong.

Schema source
-------------
``required`` and the parameter ``type`` declarations already exist in every
tool's schema (``core.tools.registry._tool_schema``). They were previously
decorative: no code read them at dispatch time. Validation here consumes that
existing data — no new schema, no new declarations.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class ParseFailure(str, Enum):
    """Why a tool call's arguments could not be used."""

    #: No arguments were sent at all (missing or empty string).
    ABSENT = "absent"
    #: Arguments were sent but are not valid JSON.
    MALFORMED = "malformed"
    #: Valid JSON, but not an object.
    NOT_AN_OBJECT = "not_an_object"
    #: Valid object, but a required key is missing.
    MISSING_REQUIRED = "missing_required"
    #: Valid object, but a value has the wrong type.
    WRONG_TYPE = "wrong_type"


@dataclass(frozen=True)
class ParsedArgs:
    """The outcome of parsing one tool call's arguments.

    ``ok`` is the only state in which a handler may run. Everything else
    carries a ``message`` written for the model, naming the tool, the offending
    key and the expected shape.
    """

    ok: bool
    args: dict
    failure: Optional[ParseFailure] = None
    message: str = ""


#: JSON-schema type name -> the Python types that satisfy it. Only the shapes
#: tools actually declare are covered; anything else is left to the handler.
_TYPE_CHECKS = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def _type_ok(value, expected: str) -> bool:
    allowed = _TYPE_CHECKS.get(expected)
    if allowed is None:
        return True
    # bool is a subclass of int in Python; reject it for numeric fields so a
    # `true` is not silently accepted as a count.
    if expected in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, allowed)


def _schema_of(tool) -> dict:
    """The parameter schema of a Tool, defensively."""
    try:
        return tool.schema["function"]["parameters"] or {}
    except (AttributeError, KeyError, TypeError):
        return {}


def parse_arguments(raw) -> ParsedArgs:
    """Parse a raw argument payload into a dict, preserving the failure reason.

    Does **not** validate against a schema; use :func:`validate_arguments` for
    that. Kept separate so a caller can inspect parsing alone.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ParsedArgs(ok=False, args={}, failure=ParseFailure.ABSENT,
                          message="no arguments were sent with this tool call")
    if isinstance(raw, dict):
        return ParsedArgs(ok=True, args=raw)
    if not isinstance(raw, str):
        return ParsedArgs(
            ok=False, args={}, failure=ParseFailure.NOT_AN_OBJECT,
            message=f"arguments must be a JSON object, got {type(raw).__name__}",
        )
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return ParsedArgs(
            ok=False, args={}, failure=ParseFailure.MALFORMED,
            message=f"arguments are not valid JSON ({exc})",
        )
    if not isinstance(parsed, dict):
        return ParsedArgs(
            ok=False, args={}, failure=ParseFailure.NOT_AN_OBJECT,
            message=f"arguments must be a JSON object, got {type(parsed).__name__}",
        )
    return ParsedArgs(ok=True, args=parsed)


def validate_arguments(tool, parsed: ParsedArgs) -> ParsedArgs:
    """Check parsed arguments against the tool's declared schema.

    Enforced here, before dispatch, so an invalid operation cannot produce a
    side effect. Only ``required`` and declared ``type`` are checked — the two
    things the schemas already state.
    """
    if not parsed.ok:
        return parsed

    schema = _schema_of(tool)
    required = schema.get("required") or []
    properties = schema.get("properties") or {}

    missing = [key for key in required if key not in parsed.args]
    if missing:
        listed = ", ".join(repr(k) for k in missing)
        return ParsedArgs(
            ok=False, args=parsed.args, failure=ParseFailure.MISSING_REQUIRED,
            message=(f"missing required argument(s): {listed}. "
                     f"Required: {', '.join(required)}."),
        )

    for key, spec in properties.items():
        if key not in parsed.args:
            continue
        expected = (spec or {}).get("type")
        if not expected:
            continue
        if not _type_ok(parsed.args[key], expected):
            return ParsedArgs(
                ok=False, args=parsed.args, failure=ParseFailure.WRONG_TYPE,
                message=(f"argument {key!r} must be of type {expected}, got "
                         f"{type(parsed.args[key]).__name__}."),
            )

    return parsed


def prepare_arguments(tool, raw) -> ParsedArgs:
    """Parse and validate in one call: the dispatcher's entry point."""
    return validate_arguments(tool, parse_arguments(raw))


def error_text(tool_name: str, parsed: ParsedArgs) -> str:
    """The result string handed back to the model for a rejected call.

    Marked with the same ``ERROR:`` convention the handlers already use, and
    prefixed with the failure kind so a reader (or a test) can tell a rejected
    call from a failed execution.
    """
    return f"ERROR: invalid arguments for '{tool_name}': {parsed.message}"


# ---------------------------------------------------------------------------
# Repeated-failure tracking (F3)
# ---------------------------------------------------------------------------

#: How many *identical* failures in a row end a tool loop.
#:
#: Deliberately small but not one: a model is allowed to fail the same way a
#: couple of times while it works out the shape it needs. Three is enough to
#: distinguish a retry from a spiral — the original incident made fifteen.
MAX_IDENTICAL_FAILURES = 3


@dataclass(frozen=True)
class RepeatedFailure(RuntimeError):
    """A tool loop was stopped because the same failure kept recurring.

    Distinct from a handler error: the handler ran and reported failure; this
    signals that continuing the loop would only repeat it.
    """


#: Handlers that report failure as a text prefix. This is the *existing*
#: handler contract (``_make_bash``, ``_make_edit``, permission denials already
#: return strings beginning with these), and it is honoured for tools that have
#: no structured outcome. It is deliberately the only place prose is read.
_FAILURE_PREFIXES = ("ERROR:", "DENIED:")


class RepeatedFailure(RuntimeError):
    """A tool loop was stopped because the same failure kept recurring.

    Distinct from a handler error: the handler ran and reported failure; this
    signals that continuing the loop would only repeat it.
    """


#: Prefixes the handlers already use to report a failed *execution*. These are
#: the existing conventions (registry.py, permission denials), not a new
#: vocabulary.
_FAILURE_PREFIXES = ("ERROR:", "DENIED:")



def classify_outcome(outcome: dict, result_text) -> tuple:
    """Derive (status, failure_kind) from a tool's structured outcome.

    The structured ``outcome`` is authoritative: a process exit code is a fact,
    whereas text is a representation of one. Prose is consulted only for tools
    that declare no outcome at all, and then only for the prefixes the handlers
    already use.

    Returns ``(status, kind)`` where status is ``"ok"`` or ``"failed"``.
    """
    if isinstance(outcome, dict) and outcome:
        status = outcome.get("status")
        if status == "ok":
            return "ok", ""
        if status == "failed":
            return "failed", str(outcome.get("reason") or "execution")
        # An outcome without a status is ambiguous: fall through to the text.

    if not isinstance(result_text, str):
        return "ok", ""
    stripped = result_text.lstrip()
    if stripped.startswith("DENIED:"):
        return "failed", "denied"
    if stripped.startswith("ERROR:"):
        return "failed", "handler_error"
    return "ok", ""


def operation_identity(args) -> str:
    """A stable, order-independent identity for the *operation* being attempted.

    Built from the validated arguments, never from failure text. Two calls that
    would do the same thing get the same identity; two calls against different
    targets do not, even when the handler returns byte-identical prose.

    This exists because the first F3 implementation keyed equivalence on
    ``result_text``. Three ``Edit`` calls against three different files each
    returned the same generic ``ERROR: old_string not found``, so they collapsed
    into one signature and the guard stopped a model that was doing sensible
    debugging across distinct targets.

    Nested dicts/lists are canonicalised (sorted keys, JSON-safe values) so an
    ordering difference in a serialised payload cannot masquerade as a new
    operation.
    """
    if not isinstance(args, dict):
        return repr(args)
    canonical = {
        str(key): _canonical_value(value)
        for key, value in sorted(args.items(), key=lambda kv: str(kv[0]))
    }
    try:
        return json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(canonical)


def _canonical_value(value):
    """Recursively normalise a value into something JSON-stable."""
    if isinstance(value, dict):
        return {str(k): _canonical_value(v) for k, v in sorted(
            value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


@dataclass(frozen=True)
class FailureSignature:
    """A repeatable identity for one failure.

    Two failures are "equivalent" only when they are the same tool, the same
    structured failure kind, and the same *operation* — where the operation is
    derived from the validated arguments (see :func:`operation_identity`), not
    from the handler's output text.

    The distinction matters: a model retrying one broken call is spiralling;
    a model failing against three different targets is debugging. Keying on the
    failure text made those indistinguishable, because the same generic message
    is produced for every target.
    """

    tool: str
    kind: str
    operation: str

    @classmethod
    def build(cls, tool: str, kind: str, args, *, refused: bool = False,
              parse_failure: Optional["ParseFailure"] = None) -> "FailureSignature":
        """Build the signature for one failed call.

        Refused calls are keyed on *what was wrong with the request*, not on the
        arguments. A call rejected for ``missing_required`` carries whatever
        partial payload the model happened to send, so hashing those arguments
        would make every malformed attempt a distinct "operation" and no
        refusal spiral would ever reach the bound — the exact D-4 pattern
        (fifteen calls, each differently broken) that this guard exists to
        stop. The operation is therefore the failure mode itself.

        Executed calls keep the real operation, because a handler that failed
        against a different target is genuinely a different attempt.
        """
        if refused:
            return cls(tool=tool, kind=kind,
                       operation=f"<refused:{parse_failure or 'invalid'}>")
        return cls(tool=tool, kind=kind, operation=operation_identity(args))


#: Status recorded when a tool supplied no structured outcome at all — a
#: text-only handler whose result was wrapped in a default ``ToolResult``.
#:
#: Distinct from ``"ok"`` on purpose. ``ToolResult.status`` defaults to ``"ok"``,
#: so a plain-string handler (``tool_result_read`` is one) would otherwise be
#: recorded as a *success* no matter what its text said, and a consumer reading
#: that verdict would treat ``"ERROR: artifact not accessible"`` as a pass. This
#: marker says "no verdict was produced"; consumers must fall back to the text
#: classifier they used before.
TEXT_ONLY_STATUS = "text_only"


@dataclass(frozen=True)
class ExecutionRecord:
    """What one tool execution actually was.

    Separate from the provider-facing message on purpose: the message keeps the
    exact shape the API expects, and this carries the structured facts a local
    consumer needs (status, whether the call even ran, why it failed).
    """

    tool_call_id: str
    tool: str
    status: str
    failure_kind: str = ""
    #: False when validation refused the call, so no handler ran. This is the
    #: distinction the old prose-parsing could not make.
    executed: bool = True
    artifact_id: str = ""
    result_transforms: tuple[str, ...] = ()
    source_request_id: str | None = None


class ExecutionLog:
    """Bounded, in-memory record of tool executions for one conversation.

    Not persistence: CLM's archive and the platform audit log already persist.
    This is the structured view a caller reads without re-deriving status from
    prose, and it is capped so a long session cannot grow it without bound.
    """

    def __init__(self, limit: int = 500) -> None:
        self._limit = max(1, int(limit))
        self._records: list[ExecutionRecord] = []

    def record(self, record: ExecutionRecord) -> None:
        self._records.append(record)
        if len(self._records) > self._limit:
            self._records = self._records[-self._limit:]

    def last(self) -> Optional[ExecutionRecord]:
        return self._records[-1] if self._records else None

    def snapshot(self) -> tuple[ExecutionRecord, ...]:
        """Return the bounded receipt history for callers joining a batch."""
        return tuple(self._records)

    def record_for(self, tool_call_id: str) -> Optional[ExecutionRecord]:
        """Return a receipt only when the call ID identifies one record."""
        matches = [record for record in self._records if record.tool_call_id == tool_call_id]
        return matches[0] if len(matches) == 1 else None

    def outcome_for(self, tool_call_id: str) -> Optional[bool]:
        """Whether the call with this id failed: ``True``/``False``, or ``None``.

        ``None`` means *no usable structured answer*, and a caller must then fall
        back to whatever it did before. Cases that produce it:

        * no record for this id at all (a handler that only returned text, an
          archive from a previous process, or a log that has already evicted it);
        * **more than one** record for the id — ambiguous, so no single answer is
          authoritative. The bounded log can in principle hold a duplicate if a
          caller records the same id twice, and guessing between them is worse
          than declining;
        * a record whose status is not a real verdict (``"ok"`` / ``"failed"``).

        A call that did not execute (skipped) is a *deliberate* answer, not a
        missing one: it is neither a failure nor a success, and must not be
        treated as a success that clears an earlier failure. Callers that need
        that distinction must use :meth:`outcome_kind`.
        """
        kind = self.outcome_kind(tool_call_id)
        if kind == "failed":
            return True
        if kind == "ok":
            return False
        return None

    def outcome_kind(self, tool_call_id: str,
                     transcript_occurrences: Optional[int] = None) -> Optional[str]:
        """``"ok"``, ``"failed"``, ``"skipped"``, or ``None`` when unknown.

        ``"skipped"`` is distinct from ``None`` on purpose. A skipped call has no
        outcome to report, but it is not *unknown* — it is known not to count.
        Collapsing it into ``None`` sends callers to a text fallback, and the
        fallback reads "not obviously an error" as success, which silently
        resolves a real failure.

        ``transcript_occurrences`` is how many times this id appears in the
        archive being classified. It must be passed when the caller is matching
        a record to an archived result: a call id is only unique within one
        assistant message, but the archive spans many, so the same id can recur.
        If the archive holds the id more than once, this single in-memory record
        cannot say *which* occurrence it describes, so the match is ambiguous and
        the result is ``None``. Without this check a newer success whose id
        collides with a retained older failure would suppress that older failure
        entirely — the record is matched, but to the wrong occurrence.
        """
        key = str(tool_call_id or "")
        if not key:
            return None
        if transcript_occurrences is not None and transcript_occurrences > 1:
            return None
        record = self.record_for(key)
        if record is None:
            return None
        if not record.executed or record.status == "skipped":
            return "skipped"
        if record.status in ("ok", "failed"):
            return record.status
        # TEXT_ONLY_STATUS (and any other non-verdict) declines, so consumers
        # fall back to the text classifier rather than trusting a defaulted
        # "ok" that no handler actually asserted.
        return None


class RepeatTracker:
    """Counts consecutive equivalent failures within one tool loop.

    Only *failures* are tracked. A success resets the streak, so a long but
    healthy session never trips the bound.
    """

    def __init__(self, limit: int = MAX_IDENTICAL_FAILURES) -> None:
        self._limit = max(1, int(limit))
        self._signature: Optional[FailureSignature] = None
        self._count = 0

    def record_failure(self, signature: FailureSignature) -> bool:
        """Record a failure. Returns True when the limit is reached."""
        if self._signature == signature:
            self._count += 1
        else:
            self._signature = signature
            self._count = 1
        return self._count >= self._limit

    def record_success(self) -> None:
        self._signature = None
        self._count = 0

    @property
    def count(self) -> int:
        return self._count
