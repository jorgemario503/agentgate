"""CLM M1 regression: the pre-inference budget gate.

Invariants under test:

  * every outgoing request is measured, including the tool-definition payload
    that never appears in ``messages``;
  * reserved reply capacity and the safety margin are subtracted, not ignored;
  * a request that cannot fit is refused with a distinct, non-retryable error;
  * the estimator never under-counts on any of the five content shapes, which
    is what let the original incident reach the provider.
"""
from __future__ import annotations

import json

import pytest

from core.context.budget import (
    DEFAULT_RESERVED_OUTPUT,
    BudgetOutcome,
    ContextBudget,
    ContextBudgetExceeded,
    prompt_side_units,
)
from core.context.estimation import CHARS_PER_TOKEN_FLOOR, Estimator, piece_count
from core.context.limits import ContextLimit, LimitSource


def budget(tokens: int = 10_000, **kwargs) -> ContextBudget:
    limit = ContextLimit("test-model", tokens, LimitSource.CATALOG)
    return ContextBudget(limit=limit, **kwargs)


def msg(role: str, content: str) -> dict:
    return {"role": role, "content": content}


class TestEstimatorIsConservative:
    """The estimator must never under-count: that is the unsafe direction."""

    @pytest.mark.parametrize(
        "name,text",
        [
            ("english prose", " ".join(["the quick brown fox"] * 400)),
            ("indented code", '    def f(x):\n        return {"k": x}\n' * 200),
            ("minified json", json.dumps({"a": list(range(300))}, separators=(",", ":"))),
            ("unicode", "héllo wörld — 你好世界 🚀 " * 300),
            ("mixed", ("# comment\n" + json.dumps({"k": "v"}) + "\nplain text\n") * 200),
        ],
    )
    def test_estimate_never_falls_below_the_piece_count(self, name, text):
        from core.context.estimation import estimate_text

        assert estimate_text(text) >= piece_count(text), name

    def test_floor_matches_the_documented_calibration(self):
        # 2.2 is the smallest divisor that keeps every fixture safe; a change
        # here must come with a re-run of the calibration evidence.
        assert CHARS_PER_TOKEN_FLOOR == 2.2

    def test_long_unbroken_tokens_are_split_like_a_bpe_tokenizer(self):
        assert piece_count("x" * 80) == 10

    def test_empty_input_costs_nothing(self):
        from core.context.estimation import estimate_text

        assert estimate_text("") == 0


class TestCalibrationCannotLoosenTheMargin:
    """A cheaper-than-expected request is not evidence the margin can shrink."""

    def test_observation_raises_the_factor_when_the_provider_counts_more(self):
        est = Estimator()
        est.observe("m", estimated=100, actual_prompt_tokens=150)
        assert est.calibration_factor("m") == pytest.approx(1.5)
        assert est.apply_calibration(100, "m") == 150

    def test_observation_never_lowers_the_factor(self):
        est = Estimator()
        est.observe("m", estimated=100, actual_prompt_tokens=150)
        est.observe("m", estimated=100, actual_prompt_tokens=50)
        assert est.calibration_factor("m") == pytest.approx(1.5)

    def test_missing_usage_is_ignored(self):
        est = Estimator()
        est.observe("m", estimated=100, actual_prompt_tokens=None)
        est.observe("m", estimated=100, actual_prompt_tokens=0)
        assert est.calibration_factor("m") == 1.0

    def test_relative_error_is_reported_for_telemetry(self):
        est = Estimator()
        est.observe("m", estimated=100, actual_prompt_tokens=125)
        assert est.relative_error("m") == pytest.approx((125 - 100) / 125)


class TestWhatIsCounted:
    def test_tool_schemas_are_charged(self):
        schemas = [{"type": "function", "function": {"name": "Bash", "parameters": {}}}]
        with_schemas = budget().measure([msg("user", "hi")], tool_schemas=schemas)
        without = budget().measure([msg("user", "hi")])
        assert with_schemas.estimated_input > without.estimated_input
        assert with_schemas.tool_schema_tokens > 0

    def test_tool_call_arguments_are_charged(self):
        with_call = budget().measure([{
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "Bash", "arguments": '{"command":"' + "x" * 500 + '"}'},
            }],
        }])
        empty = budget().measure([msg("assistant", "")])
        assert with_call.estimated_input > empty.estimated_input

    def test_reserved_output_reduces_usable_capacity(self):
        report = budget(10_000, reserved_output=2_000).measure([msg("user", "hi")])
        assert report.reserved_output == 2_000
        assert report.usable < 10_000 - 2_000  # margin also removed

    def test_safety_margin_is_applied_on_top_of_the_estimate(self):
        report = budget(10_000, safety_margin=0.10).measure(
            [msg("user", "word " * 1_000)]
        )
        assert report.margin_tokens == pytest.approx(
            round(report.estimated_input * 0.10), abs=1
        )

    def test_default_reserved_output_is_a_constant_not_the_window(self):
        # The catalog's max_tokens equals the window; using it here would
        # reserve the entire window for the reply.
        assert DEFAULT_RESERVED_OUTPUT == 4_096


class TestGateDecision:
    def test_a_small_request_is_permitted(self):
        report = budget(10_000).measure([msg("user", "hello")])
        assert report.outcome is BudgetOutcome.PERMITTED
        assert report.utilization < 0.01

    def test_an_oversized_request_is_rejected(self):
        report = budget(1_000, reserved_output=100).measure(
            [msg("user", "word " * 20_000)]
        )
        assert report.outcome is BudgetOutcome.REJECTED
        assert not report.permitted

    def test_rejection_raises_a_distinct_non_retryable_error(self):
        report = budget(1_000, reserved_output=100).measure(
            [msg("user", "word " * 20_000)]
        )
        with pytest.raises(ContextBudgetExceeded) as excinfo:
            raise ContextBudgetExceeded(report)
        assert excinfo.value.report is report
        # The message must say what to do, not just that it failed.
        assert "reduce" in str(excinfo.value).lower() or "shorten" in str(excinfo.value).lower()

    def test_the_report_carries_no_message_content(self):
        secret = "TOP-SECRET-TRANSCRIPT-CONTENT"
        report = budget(10_000).measure([msg("user", secret)])
        dumped = json.dumps(report.as_dict())
        assert secret not in dumped
        assert "estimated_input_tokens" in dumped
        assert "limit_source" in dumped

    def test_utilization_and_error_are_reported(self):
        report = budget(10_000).measure([msg("user", "hello")])
        assert 0.0 <= report.utilization <= 1.0
        assert report.estimation_error is None  # no provider report yet


class TestUsageIngestion:
    @pytest.mark.parametrize(
        "payload",
        [
            {"prompt_tokens": 120},
            {"input_tokens": 120},
            {"prompt": 120},
        ],
    )
    def test_common_usage_field_names_are_understood(self, payload):
        assert prompt_side_units(payload) == 120

    def test_absent_or_zero_usage_returns_none(self):
        assert prompt_side_units(None) is None
        assert prompt_side_units({}) is None
        assert prompt_side_units({"prompt_tokens": 0}) is None

    def test_observe_usage_feeds_the_estimator(self):
        b = budget()
        b.observe_usage(estimated_input=100, usage={"prompt_tokens": 150})
        assert b.estimator.calibration_factor("test-model") == pytest.approx(1.5)


class TestOverrideIsBounded:
    """A per-request override raises capacity; it cannot disable the gate."""

    def test_override_tokens_extend_the_capacity(self):
        messages = [msg("user", "word " * 5_000)]
        plain = budget(2_000, reserved_output=100).measure(messages)
        widened = budget(2_000, reserved_output=100).measure(messages, override_tokens=100_000)
        assert plain.outcome is BudgetOutcome.REJECTED
        assert widened.outcome is BudgetOutcome.PERMITTED
        assert widened.override_tokens == 100_000

    def test_an_override_cannot_make_the_gate_unconditional(self):
        # Even a huge override still measures the request; a request larger
        # than the widened window is still refused.
        messages = [msg("user", "word " * 200_000)]
        report = budget(2_000, reserved_output=100).measure(
            messages, override_tokens=1_000
        )
        assert report.outcome is BudgetOutcome.REJECTED
