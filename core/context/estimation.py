"""Conservative token estimation for the context-budget gate.

Why this module exists
----------------------
The pre-CLM estimator was ``len(json.dumps(x)) / 3.5``. Measured against a
piece-level reference on this repository's own transcripts it is **unsafe**:
it under-estimates minified JSON by 37% and indented Python by 22% — the two
content shapes that dominate an agent transcript. An under-estimate is the one
error the gate cannot tolerate, because it is what lets an over-cap request
reach the provider (the original incident).

The estimator here is
    ``max(chars / CHARS_PER_TOKEN_FLOOR, piece_count(text))``
which is calibrated so it does not under-estimate any of the five content
shapes in ``tests/test_context_budget.py``.

**This is a conservative approximation, not a proven upper bound.** No
provider tokenizer is available offline, and token counts are model-specific.
The gate therefore also reserves output, applies a configurable safety margin,
and records estimated-versus-actual error when the provider reports usage.

Calibration
-----------
``Estimator`` keeps a per-model ratio learned from provider-reported
``usage.prompt_tokens``. It only *raises* the effective estimate; a smaller
observed ratio never lowers the floor, because reducing the margin on the
strength of a few observations is how a budget guard silently becomes unsafe.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

#: Chars-per-token floor. Calibrated at 2.2: the smallest divisor that keeps
#: ``chars / N >= piece_count`` for every fixture in the calibration suite.
#: Lower values are unsafe; higher values waste budget on prose.
CHARS_PER_TOKEN_FLOOR = 2.2

#: Default safety margin applied on top of the estimate. Providers count
#: role markers, separators and tool-schema framing that this module can only
#: approximate. 10% is the documented default; ``ContextBudget`` callers pass
#: their own if they need more.
DEFAULT_SAFETY_MARGIN = 0.10

#: Per-message chat-template overhead (role markers, turn delimiters).
#: OpenAI-compatible servers add these; they are invisible in ``content``.
MESSAGE_OVERHEAD_TOKENS = 8

#: Per-tool-call framing overhead in an assistant message.
TOOL_CALL_OVERHEAD_TOKENS = 6

_TOKEN_RE = re.compile(r"\w+|[^\w\s]")

#: A "word" longer than this is split into chunks of this many characters,
#: matching the behaviour of BPE tokenizers on long identifiers and base64.
_WORD_CHUNK = 8


def piece_count(text: str) -> int:
    """Count word and punctuation pieces, splitting long tokens.

    Deliberately simple and dependency-free. It is the *lower* reference the
    point-wise maximum is taken against, so it must not over-count.
    """
    if not text:
        return 0
    total = 0
    for piece in _TOKEN_RE.findall(text):
        if len(piece) <= _WORD_CHUNK:
            total += 1
        else:
            total += (len(piece) + _WORD_CHUNK - 1) // _WORD_CHUNK
    return total


def estimate_text(text: str) -> int:
    """Conservative token estimate for one string."""
    if not text:
        return 0
    by_chars = math.ceil(len(text) / CHARS_PER_TOKEN_FLOOR)
    return max(by_chars, piece_count(text))


def _dumps(obj: Any) -> str:
    """Serialize without padding, so whitespace is not counted as content."""
    try:
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(obj, separators=(",", ":"), default=str)


def estimate_message(message: dict) -> int:
    """Estimate one provider message, including template overhead.

    Counts: role/content framing, string or structured content, every
    tool-call name and argument string, and the tool-result correlation id.
    """
    if not isinstance(message, dict):
        return estimate_text(_dumps(message))

    total = MESSAGE_OVERHEAD_TOKENS

    content = message.get("content")
    if isinstance(content, str):
        total += estimate_text(content)
    elif content is not None:
        total += estimate_text(_dumps(content))

    for call in message.get("tool_calls") or []:
        function = (call or {}).get("function") or {}
        total += TOOL_CALL_OVERHEAD_TOKENS
        total += estimate_text(str(function.get("name") or ""))
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            total += estimate_text(arguments)
        elif arguments is not None:
            total += estimate_text(_dumps(arguments))

    call_id = message.get("tool_call_id")
    if call_id:
        total += estimate_text(str(call_id))

    return total


def estimate_messages(messages: Iterable[dict]) -> int:
    """Estimate a whole message list."""
    return sum(estimate_message(m) for m in messages)


def estimate_tool_schemas(schemas: Optional[Iterable[dict]]) -> int:
    """Estimate the out-of-band tool definitions sent with every request.

    These are not in ``messages`` but are charged by the provider, so omitting
    them is a silent under-count once a registry grows.
    """
    if not schemas:
        return 0
    return sum(estimate_text(_dumps(schema)) for schema in schemas)


@dataclass
class Estimator:
    """Estimates a full outgoing request, with per-model calibration.

    ``observe()`` records the provider's reported prompt tokens for a model.
    Calibration only ever *increases* the effective per-token cost: if the
    provider counts more than we estimated, we learn the true ratio and apply
    it going forward. If the provider counts less, we keep the conservative
    floor — a cheaper-than-expected request is not evidence that the margin can
    be reduced.
    """

    chars_per_token_floor: float = CHARS_PER_TOKEN_FLOOR
    #: model id -> worst observed tokens-per-estimated-token ratio (> 1 means
    #: the provider counted more than we did).
    _calibration: dict[str, float] = field(default_factory=dict)
    #: model id -> last (estimated, actual) pair, for telemetry only.
    _last_error: dict[str, tuple[int, int]] = field(default_factory=dict)

    def estimate_text(self, text: str) -> int:
        if not text:
            return 0
        by_chars = math.ceil(len(text) / self.chars_per_token_floor)
        return max(by_chars, piece_count(text))

    def estimate_message(self, message: dict) -> int:
        return estimate_message(message)

    def estimate_messages(self, messages: Iterable[dict]) -> int:
        return sum(self.estimate_message(m) for m in messages)

    def estimate_tool_schemas(self, schemas: Optional[Iterable[dict]]) -> int:
        """Estimate the out-of-band tool definitions charged with every call."""
        if not schemas:
            return 0
        return sum(self.estimate_text(_dumps(schema)) for schema in schemas)

    # --- calibration ----------------------------------------------------
    @property
    def calibrated_models(self) -> list[str]:
        return sorted(self._calibration)

    def calibration_factor(self, model: str) -> float:
        return self._calibration.get(model or "", 1.0)

    def apply_calibration(self, estimate: int, model: str) -> int:
        """Scale an estimate by the learned factor (never below 1.0)."""
        factor = self.calibration_factor(model)
        if factor <= 1.0:
            return estimate
        return math.ceil(estimate * factor)

    def observe(self, model: str, estimated: int, actual_prompt_tokens: Optional[int]) -> None:
        """Record provider-reported usage for a model.

        No-ops when the provider did not report a usable count. Never lowers
        the factor.
        """
        if not model or not actual_prompt_tokens or actual_prompt_tokens <= 0:
            return
        if estimated <= 0:
            return
        self._last_error[model] = (estimated, actual_prompt_tokens)
        ratio = actual_prompt_tokens / estimated
        if ratio > self._calibration.get(model, 1.0):
            self._calibration[model] = ratio

    def last_error(self, model: str) -> Optional[tuple[int, int]]:
        """The most recent (estimated, actual) pair, or None."""
        return self._last_error.get(model or "")

    def relative_error(self, model: str) -> Optional[float]:
        """(actual - estimated) / actual for the last observation."""
        pair = self.last_error(model)
        if not pair:
            return None
        estimated, actual = pair
        if actual <= 0:
            return None
        return (actual - estimated) / actual
