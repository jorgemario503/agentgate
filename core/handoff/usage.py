"""Normalized provider usage records.

Why this exists
---------------
The three open-model runners previously discarded the provider's ``usage`` block:
``deepinfra`` and ``fireworks`` build a plain dict from the completion object and
``local`` parses the raw JSON response — all of which contain ``usage`` — but only
``_record_reasoning`` was ever read from it. Without a normalized record there is no
way to attribute token consumption to a role or attempt, and no way to test the D1
hypothesis (do persistent sessions actually preserve cache hits?).

Design invariants
-----------------
- **Missing is ``None``, never ``0``.** Zero is a *measured* value; absence is not. A
  provider that omits ``usage`` must be distinguishable from one that reports zero,
  otherwise every rollup silently under-reports.
- **Never raise into a turn.** :func:`safe_emit` swallows and logs sink failures. A
  telemetry problem must not cost a user their answer.
- **Dependency-free.** This module imports nothing from ``runners/`` or ``bots/``; the
  package-level guard test enforces that (DEC-108).
- **No prompt text, ever.** Only counts, identifiers and timing. Telemetry must never
  become a second copy of the conversation.
"""
from __future__ import annotations

import dataclasses
import logging
import math
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

log = logging.getLogger(__name__)

#: Fields that carry a token count.
_COUNT_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "cached_tokens", "cache_write_tokens", "reasoning_tokens",
)


#: Provider usage field -> UsageRecord field. The first name is the key that actually
#: appears in an OpenAI-compatible ``usage`` block; the second is our attribute name.
_USAGE_KEYS = (
    ("prompt_tokens", "prompt_tokens"),
    ("completion_tokens", "completion_tokens"),
    ("total_tokens", "total_tokens"),
)

#: Cached-prompt counters live under ``prompt_tokens_details``.
_DETAIL_KEYS = (
    ("cached_tokens", "cached_tokens"),
    ("cache_write_tokens", "cache_write_tokens"),
)


@dataclass(frozen=True)
class UsageContext:
    """Who a record belongs to. Supplied by the caller, never derived here.

    ``workflow``/``milestone``/``role``/``attempt`` are orchestrator concepts -- a runner
    cannot know them. They are passed in so a record can be attributed without the runner
    inventing identity, and so two agents never share an attribution key.

    Every field is optional: a standalone AgentGate session has no workflow, and inventing
    one would make its records indistinguishable from an orchestrated run.
    """

    workflow: Optional[str] = None
    milestone: Optional[str] = None
    role: Optional[str] = None
    attempt: Optional[str] = None


@dataclass(frozen=True)
class InferenceAttempt:
    """Identity of one dispatched request within a logical inference step.

    Routing choices and execution decisions can reference these IDs. A step
    that skips inference has no attempt and therefore emits no usage record.
    """

    request_id: str
    inference_id: str
    sequence: int
    purpose: str
    turn_id: str | None = None
    message_id: str | None = None
    dispatch_route: str | None = None
    retry_of_request_id: str | None = None


@dataclass(frozen=True)
class UsageRecord:
    """One provider response's consumption, attributed to a caller context.

    Every counting field is ``Optional[int]``: ``None`` means *the provider did not
    report it*, which is materially different from ``0`` (reported as zero).
    """

    runner: str
    model_id: str
    session_key: str
    outcome: str = "ok"
    #: Attribution. ``None`` means "not orchestrated", which is materially different from
    #: an empty string: one is absent context, the other is a blank identifier.
    workflow: Optional[str] = None
    milestone: Optional[str] = None
    role: Optional[str] = None
    attempt: Optional[str] = None
    #: Which counts were derived rather than provider-reported. Per-field, because one
    #: record can carry both: a response may report ``prompt_tokens`` while we estimate
    #: ``completion_tokens``. After serialization the values alone cannot tell the two
    #: apart, so the provenance travels with them.
    estimated_fields: tuple[str, ...] = ()
    #: True when *any* count was derived. Kept for callers that only need the summary;
    #: ``estimated_fields`` is authoritative per field.
    estimated: bool = False
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    ts_start: Optional[float] = None
    ts_end: Optional[float] = None
    error: Optional[str] = None
    inference: InferenceAttempt | None = None
    completion_id: str | None = None
    provider_request_id: str | None = None
    finish_reason: str | None = None
    elapsed_ms: float | None = None
    reasoning_tokens: int | None = None
    #: Estimate reported by the provider, separate from measured token counts.
    provider_estimated_cost: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @property
    def has_provider_usage(self) -> bool:
        """True only when the provider reported at least one count.

        A record whose counts are all estimates answered nothing about the provider, so
        it must not count as provider usage -- otherwise "we guessed" is indistinguishable
        from "the provider told us".
        """
        return any(
            getattr(self, f) is not None and f not in self.estimated_fields
            for f in _COUNT_FIELDS
        )

    @property
    def has_estimated_usage(self) -> bool:
        """True when at least one stored count was derived rather than reported."""
        return any(f in self.estimated_fields for f in _COUNT_FIELDS)

    def is_estimated(self, field: str) -> bool:
        """True when ``field`` holds a derived value rather than provider truth."""
        return field in self.estimated_fields


def _as_int(value: Any) -> Optional[int]:
    """Coerce to a non-negative int, or None. Never invents a zero."""
    if isinstance(value, bool):  # bool is an int subclass; reject explicitly
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer():
        return int(value) if value >= 0 else None
    return None


def _provider_cost(value: Any) -> float | None:
    if type(value) not in (int, float) or value < 0:
        return None
    try:
        amount = float(value)
    except OverflowError:
        return None
    return amount if math.isfinite(amount) else None


def normalize_usage(
    data: Any,
    *,
    runner: str,
    model_id: str,
    session_key: str,
    outcome: str = "ok",
    error: Optional[str] = None,
    ts_start: Optional[float] = None,
    ts_end: Optional[float] = None,
    context: Optional[UsageContext] = None,
    inference: InferenceAttempt | None = None,
    provider_request_id: str | None = None,
    elapsed_ms: float | None = None,
) -> UsageRecord:
    """Project a provider response dict into a :class:`UsageRecord`.

    Accepts the OpenAI-compatible shape (``{"usage": {...}}``) as produced by
    ``model_dump()`` / ``to_dict()`` / ``response.json()``. A response with no usable
    usage block yields a record whose counts are all ``None`` — that is the correct,
    honest result, not an error.
    """
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        usage = {}

    values: dict[str, Optional[int]] = {}
    for field, key in _USAGE_KEYS:
        values[field] = _as_int(usage.get(key))

    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        details = {}
    for field, key in _DETAIL_KEYS:
        values[field] = _as_int(details.get(key))

    details = usage.get("completion_tokens_details")
    if isinstance(details, dict):
        values["reasoning_tokens"] = _as_int(details.get("reasoning_tokens"))
    completion_id = data.get("id") if isinstance(data, dict) else None
    choices = data.get("choices") if isinstance(data, dict) else None
    finish_reason = (
        choices[0].get("finish_reason")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    )
    ctx = context or UsageContext()
    return UsageRecord(
        runner=runner,
        model_id=model_id,
        session_key=session_key,
        outcome=outcome,
        workflow=ctx.workflow,
        milestone=ctx.milestone,
        role=ctx.role,
        attempt=ctx.attempt,
        ts_start=ts_start,
        ts_end=ts_end,
        error=error,
        inference=inference,
        completion_id=completion_id if isinstance(completion_id, str) else None,
        provider_request_id=provider_request_id if isinstance(provider_request_id, str) else None,
        finish_reason=finish_reason if isinstance(finish_reason, str) else None,
        elapsed_ms=elapsed_ms,
        provider_estimated_cost=_provider_cost(usage.get("estimated_cost")),
        **values,
    )


def with_estimate(record: UsageRecord, **estimated_counts: Optional[int]) -> UsageRecord:
    """Return a copy carrying derived counts, marked ``estimated=True``.

    The three states the Ledger must keep apart (instruction 3):

    * **provider-reported** -- integer, ``estimated=False``
    * **estimated** -- integer or ``None``, ``estimated=True``
    * **unavailable** -- ``None``, ``estimated=False``

    A provider that omits a count leaves ``None``; this function is used only when a
    *caller* chooses to derive one (for example from a character heuristic). It marks the
    record so an estimate can never be mistaken for provider truth, and it will not
    overwrite a provider-reported value with an estimate.
    """
    import dataclasses

    updates: dict[str, Any] = {}
    derived: list[str] = list(record.estimated_fields)
    for field, raw in estimated_counts.items():
        if field not in _COUNT_FIELDS:
            raise ValueError(f"unknown usage field: {field!r}")
        # An estimate gets the same validation as a provider value. Without this a
        # negative, boolean or string estimate would enter the Ledger and poison any
        # later arithmetic, so it is coerced or dropped here, never stored raw.
        value = _as_int(raw)
        if value is None:
            continue                      # None means "not supplied"; nothing to store
        if getattr(record, field) is not None:
            continue                      # never replace provider truth with a guess
        updates[field] = value
        if field not in derived:
            derived.append(field)
    if not updates:
        return record
    return dataclasses.replace(
        record, estimated=True, estimated_fields=tuple(sorted(derived)), **updates)


#: A sink receives one record per metered provider attempt.
UsageSink = Callable[[UsageRecord], None]


def safe_emit(sink: Optional[UsageSink], record: UsageRecord) -> None:
    """Deliver ``record`` to ``sink``, never raising into the caller's turn.

    Telemetry is best-effort by design: a broken sink (disk full, closed file, user
    callback bug) must not surface as a failed model turn.
    """
    if sink is None:
        return
    try:
        sink(record)
    except Exception as exc:  # noqa: BLE001 - deliberately broad, telemetry only
        log.warning("usage sink failed (%s)", type(exc).__name__)


@dataclass(frozen=True)
class UsageAggregate:
    """Token totals across several records.

    A field is ``None`` when **no** record reported it -- never ``0``. Summing cannot
    invent a measurement, so an aggregate over entirely-unavailable records stays
    unavailable, and the two counters below let a caller see how much of the total is
    actually backed by data.
    """

    records: int = 0
    unavailable_records: int = 0
    estimated_records: int = 0
    #: Combined totals (reported + estimated) per count. Retained for convenience; the
    #: ``reported_*`` and ``estimated_*`` subtotals below are what encode provenance.
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None
    #: Provider-reported subtotals. ``None`` when nothing was reported for that count;
    #: ``0`` when the provider reported zero. Never coalesced.
    reported_prompt_tokens: Optional[int] = None
    reported_completion_tokens: Optional[int] = None
    reported_total_tokens: Optional[int] = None
    reported_cached_tokens: Optional[int] = None
    reported_cache_write_tokens: Optional[int] = None
    reported_reasoning_tokens: Optional[int] = None
    #: Estimated subtotals, kept apart from reported ones for the same reason.
    estimated_prompt_tokens: Optional[int] = None
    estimated_completion_tokens: Optional[int] = None
    estimated_total_tokens: Optional[int] = None
    estimated_cached_tokens: Optional[int] = None
    estimated_cache_write_tokens: Optional[int] = None
    estimated_reasoning_tokens: Optional[int] = None


def aggregate_usage(records: Iterable[UsageRecord]) -> UsageAggregate:
    """Sum ``records`` without coalescing ``None`` into ``0`` (instruction 3)."""
    seen = list(records)
    sums: dict[str, Optional[int]] = {f: None for f in _COUNT_FIELDS}
    reported: dict[str, Optional[int]] = {f: None for f in _COUNT_FIELDS}
    derived: dict[str, Optional[int]] = {f: None for f in _COUNT_FIELDS}
    unavailable = 0
    estimated = 0
    for rec in seen:
        if not rec.has_provider_usage:
            unavailable += 1
        if rec.estimated:
            estimated += 1
        for field in _COUNT_FIELDS:
            value = getattr(rec, field)
            if value is None:
                continue
            sums[field] = (sums[field] or 0) + value
            target = derived if rec.is_estimated(field) else reported
            target[field] = (target[field] or 0) + value
    return UsageAggregate(
        records=len(seen), unavailable_records=unavailable, estimated_records=estimated,
        **sums,
        **{f"reported_{k}": v for k, v in reported.items()},
        **{f"estimated_{k}": v for k, v in derived.items()},
    )
