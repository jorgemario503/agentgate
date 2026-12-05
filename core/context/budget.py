"""Pre-inference request budget enforcement.

Every inference request is measured against the model's resolved context
window before it is sent. This is the gate the original incident lacked: a
request four units over a 1,048,576 cap reached the provider and came back as
a 400.

What is counted
---------------
The *whole outgoing request*, not the transcript: the system prompt and every
projected message, assistant tool-call argument strings, tool results, the tool
schema definitions (charged by the provider but absent from ``messages``), the
reserved reply capacity, and a configurable safety margin.

The estimate is approximate (see ``core.context.estimation``). The gate
therefore never claims a guarantee: it reports the estimate and, once the
provider responds, the reported count, so the error is visible.

Reserved reply capacity
-----------------------
The reservation comes from explicit configuration. It is never derived from
the catalog's ``max_tokens`` field: that field duplicates ``context_length`` in
every entry that publishes both, so using it would reserve the whole window for
the reply.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Optional

from core.context.estimation import Estimator
from core.context.limits import ContextLimit

DEFAULT_RESERVED_OUTPUT = 4_096
DEFAULT_SAFETY_MARGIN = 0.10
MAX_REDUCTION_ATTEMPTS = 3


class BudgetOutcome(Enum):
    PERMITTED = "permitted"
    PERMITTED_REDUCED = "permitted_reduced"
    REJECTED = "rejected"


@dataclass(frozen=True)
class BudgetReport:
    model: str
    context_limit: int
    limit_source: str
    estimated_input: int
    reserved_output: int
    safety_margin: float
    margin_tokens: int
    tool_schema_tokens: int
    reduction_level: int
    reduction_passes: int
    outcome: BudgetOutcome
    actual_input: Optional[int] = None
    override_tokens: int = 0
    reason: str = ""

    @property
    def usable(self) -> int:
        return max(0, self.context_limit - self.reserved_output - self.margin_tokens)

    @property
    def total_estimated(self) -> int:
        return self.estimated_input + self.reserved_output

    @property
    def utilization(self) -> float:
        return (self.estimated_input / self.usable) if self.usable else 1.0

    @property
    def permitted(self) -> bool:
        return self.outcome is not BudgetOutcome.REJECTED

    @property
    def estimation_error(self) -> Optional[float]:
        if not self.actual_input or self.actual_input <= 0:
            return None
        return (self.actual_input - self.estimated_input) / self.actual_input

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "context_limit": self.context_limit,
            "limit_source": self.limit_source,
            "estimated_input_tokens": self.estimated_input,
            "reserved_output_tokens": self.reserved_output,
            "safety_margin": self.safety_margin,
            "margin_tokens": self.margin_tokens,
            "tool_schema_tokens": self.tool_schema_tokens,
            "usable_tokens": self.usable,
            "utilization": round(self.utilization, 4),
            "reduction_level": self.reduction_level,
            "reduction_passes": self.reduction_passes,
            "outcome": self.outcome.value,
            "actual_input_tokens": self.actual_input,
            "estimation_error": (
                round(self.estimation_error, 4)
                if self.estimation_error is not None else None
            ),
            "override_tokens": self.override_tokens,
            "reason": self.reason,
        }


class ContextBudgetExceeded(RuntimeError):
    """The request cannot be sent: no reduction level made it fit."""

    def __init__(self, report: "BudgetReport") -> None:
        self.report = report
        super().__init__(_rejection_text(report))


def _rejection_text(report: "BudgetReport") -> str:
    return (
        "Refusing to send an over-budget request for "
        + repr(report.model)
        + ": estimated "
        + format(report.estimated_input, ",")
        + " input units against a usable budget of "
        + format(report.usable, ",")
        + " (limit "
        + format(report.context_limit, ",")
        + ", reserving "
        + format(report.reserved_output, ",")
        + " for the reply and "
        + format(report.margin_tokens, ",")
        + " as margin), after "
        + str(report.reduction_passes)
        + " reduction pass(es) ending at level "
        + str(report.reduction_level)
        + ". "
        + report.reason
        + " Shorten the mandatory content, raise the context limit, or lower the"
        + " reservation for the reply."
    )


@dataclass
class ContextBudget:
    """Measures requests against one model's resolved context window."""

    limit: ContextLimit
    reserved_output: int = DEFAULT_RESERVED_OUTPUT
    safety_margin: float = DEFAULT_SAFETY_MARGIN
    estimator: Estimator = field(default_factory=Estimator)

    def __post_init__(self) -> None:
        if self.reserved_output < 0:
            raise ValueError("reserved_output must not be negative")
        if not 0.0 <= self.safety_margin < 1.0:
            raise ValueError("safety_margin must be in [0, 1)")

    @classmethod
    def for_model(
        cls,
        model: str,
        *,
        settings=None,
        provider: str = "deepinfra",
        reserved_output: Optional[int] = None,
        safety_margin: Optional[float] = None,
    ) -> "ContextBudget":
        """Build a budget by resolving the model's limit (raises if unresolvable)."""
        from core.context.limits import resolve_from_settings

        limit = resolve_from_settings(model, settings=settings, provider=provider)
        return cls(
            limit=limit,
            reserved_output=(
                DEFAULT_RESERVED_OUTPUT if reserved_output is None else reserved_output
            ),
            safety_margin=(
                DEFAULT_SAFETY_MARGIN if safety_margin is None else safety_margin
            ),
        )

    def _margin_tokens(self, estimated_input: int) -> int:
        return math.ceil(estimated_input * self.safety_margin)

    def measure(
        self,
        messages: Iterable[dict],
        *,
        tool_schemas: Optional[Iterable[dict]] = None,
        reduction_level: int = 0,
        reduction_passes: int = 0,
        override_tokens: int = 0,
    ) -> "BudgetReport":
        """Measure a full outgoing request without deciding on it."""
        schemas = list(tool_schemas or [])
        schema_units = self.estimator.estimate_tool_schemas(schemas) if schemas else 0
        message_units = self.estimator.estimate_messages(messages)
        raw = message_units + schema_units
        scale = self.estimator.apply_calibration(raw, self.limit.model)
        margin = self._margin_tokens(scale)
        capacity = self.limit.tokens + override_tokens - self.reserved_output - margin
        fits = scale <= capacity

        return BudgetReport(
            model=self.limit.model,
            context_limit=self.limit.tokens + override_tokens,
            limit_source=self.limit.source.value,
            estimated_input=scale,
            reserved_output=self.reserved_output,
            safety_margin=self.safety_margin,
            margin_tokens=margin,
            tool_schema_tokens=schema_units,
            reduction_level=reduction_level,
            reduction_passes=reduction_passes,
            outcome=BudgetOutcome.PERMITTED if fits else BudgetOutcome.REJECTED,
            override_tokens=override_tokens,
        )

    def fits(self, messages: Iterable[dict], *, tool_schemas=None,
             override_tokens: int = 0) -> bool:
        """Cheap boolean form of :meth:`measure`."""
        return self.measure(
            messages, tool_schemas=tool_schemas, override_tokens=override_tokens
        ).permitted

    def observe_usage(self, estimated_input: int, usage: Optional[dict]) -> None:
        """Feed provider-reported usage back into the estimator.

        Missing or zero counts are ignored, so a provider that reports nothing
        never disturbs the calibration.
        """
        self.estimator.observe(
            self.limit.model, estimated_input, prompt_side_units(usage)
        )


def prompt_side_units(usage: Optional[dict]) -> Optional[int]:
    """Read the provider's reported prompt-side count from a usage payload."""
    if not isinstance(usage, dict):
        return None
    for name in ("prompt_tokens", "input_tokens", "prompt"):
        amount = usage.get(name)
        if isinstance(amount, (int, float)) and amount > 0:
            return int(amount)
    return None
