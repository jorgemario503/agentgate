"""Independent-review regressions for PR #65 (C1/C2/C3).

Each test names the failure it would have caught against ``ec432ce``.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.handoff.usage import (  # noqa: E402
    UsageRecord,
    aggregate_usage,
    normalize_usage,
    with_estimate,
)


def _rec(usage=None):
    return normalize_usage(usage or {}, runner="deepinfra", model_id="m", session_key="s")


# -- C1: per-count provenance survives serialization -----------------------

def test_c1_estimated_fields_records_only_the_derived_count():
    """Was: one boolean marked the whole record, so a real count looked estimated."""
    mixed = with_estimate(_rec({"usage": {"prompt_tokens": 10}}), completion_tokens=50)
    assert mixed.estimated_fields == ("completion_tokens",)
    assert mixed.is_estimated("completion_tokens") is True
    assert mixed.is_estimated("prompt_tokens") is False


def test_c1_identical_values_with_opposite_sources_stay_distinguishable():
    """The core of C1: after serialization the values are equal, provenance is not."""
    reported = _rec({"usage": {"prompt_tokens": 42}})
    estimated = with_estimate(_rec({}), prompt_tokens=42)

    assert reported.prompt_tokens == estimated.prompt_tokens == 42
    assert reported.as_dict()["estimated_fields"] == ()
    assert estimated.as_dict()["estimated_fields"] == ("prompt_tokens",)
    assert reported.as_dict() != estimated.as_dict()


def test_c1_has_provider_usage_is_false_for_estimate_only_records():
    """Was: estimate-only records reported has_provider_usage=True."""
    est = with_estimate(_rec({}), prompt_tokens=42)
    assert est.has_provider_usage is False
    assert est.has_estimated_usage is True


def test_c1_has_provider_usage_true_when_one_count_was_reported():
    mixed = with_estimate(_rec({"usage": {"prompt_tokens": 10}}), completion_tokens=50)
    assert mixed.has_provider_usage is True


def test_c1_fully_unavailable_record_has_neither():
    r = _rec({})
    assert r.has_provider_usage is False
    assert r.has_estimated_usage is False


# -- C2: aggregation keeps reported and estimated apart --------------------

def test_c2_mixed_records_expose_separate_subtotals():
    """Was: reported and estimated summed into one indistinguishable total."""
    mixed = with_estimate(_rec({"usage": {"prompt_tokens": 10}}), completion_tokens=50)
    plain = _rec({"usage": {"prompt_tokens": 20, "completion_tokens": 5}})

    agg = aggregate_usage([mixed, plain])
    assert agg.reported_prompt_tokens == 30          # 10 + 20
    assert agg.estimated_prompt_tokens is None       # nothing estimated for prompt
    assert agg.reported_completion_tokens == 5
    assert agg.estimated_completion_tokens == 50


def test_c2_estimate_only_aggregate_is_not_mistaken_for_reported():
    est = with_estimate(_rec({}), prompt_tokens=42)
    agg = aggregate_usage([est])
    assert agg.reported_prompt_tokens is None
    assert agg.estimated_prompt_tokens == 42


def test_c2_entirely_unavailable_aggregate_has_no_subtotals():
    agg = aggregate_usage([_rec({}), _rec({})])
    assert agg.reported_prompt_tokens is None
    assert agg.estimated_prompt_tokens is None
    assert agg.unavailable_records == 2


def test_c2_reported_zero_stays_zero_not_none():
    agg = aggregate_usage([_rec({"usage": {"prompt_tokens": 0}})])
    assert agg.reported_prompt_tokens == 0
    assert agg.estimated_prompt_tokens is None


def test_c2_subtotal_with_no_contributing_value_is_none():
    agg = aggregate_usage([_rec({})])
    assert agg.reported_completion_tokens is None
    assert agg.estimated_completion_tokens is None


# -- C3: estimates are validated like provider values ----------------------

@pytest.mark.parametrize("bad", [-5, True, False, "12", 1.5, [], {}, object()])
def test_c3_invalid_estimates_never_enter_the_ledger(bad):
    """Was: these were stored raw, so `-5`, `True` and `'12'` became 'counts'."""
    base = _rec({})
    out = with_estimate(base, prompt_tokens=bad)
    assert out is base or out.prompt_tokens is None
    if out is not base:
        assert out.prompt_tokens is None


def test_c3_explicit_none_is_treated_as_missing():
    base = _rec({})
    assert with_estimate(base, prompt_tokens=None) is base


def test_c3_invalid_estimate_cannot_break_aggregation():
    base = _rec({})
    poisoned = with_estimate(base, prompt_tokens=-5, completion_tokens="x")
    agg = aggregate_usage([poisoned])          # must not raise
    assert agg.reported_prompt_tokens is None
    assert agg.estimated_prompt_tokens is None


def test_c3_estimate_never_overwrites_a_provider_zero():
    r = _rec({"usage": {"prompt_tokens": 0}})
    out = with_estimate(r, prompt_tokens=999)
    assert out.prompt_tokens == 0
    assert out.estimated_fields == ()


def test_c3_valid_estimate_still_accepted_after_validation():
    out = with_estimate(_rec({}), prompt_tokens=42.0)   # integral float is fine
    assert out.prompt_tokens == 42
    assert out.estimated_fields == ("prompt_tokens",)


# -- what runners actually emit (distinct from what the ledger can represent) --

def test_runner_emit_shape_is_ok_only_no_context():
    """Pins current runner behaviour, NOT a requirement.

    The runners call ``normalize_usage`` on the success path only, with no ``outcome``
    and no ``context``. So in practice they emit ``outcome="ok"`` records carrying no
    attribution. Populating ``UsageContext`` is ORCH-SPAWN's job, and emitting
    error/cancelled records is not implemented -- the ledger can *represent* those
    (see test_handoff_usage_ledger.py) but nothing produces them yet.

    This test exists so that gap is visible rather than assumed closed.
    """
    r = _rec({"usage": {"prompt_tokens": 10}})
    assert r.outcome == "ok"
    assert r.workflow is None
    assert r.milestone is None
    assert r.role is None
    assert r.attempt is None
