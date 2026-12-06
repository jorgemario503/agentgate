"""Phase 1 / Ledger: attribution and the three usage states.

The Ledger must keep three states apart (instruction 3):

* provider-reported -- integer, ``estimated=False``
* estimated         -- integer, ``estimated=True``
* unavailable       -- ``None``, ``estimated=False``

Missing telemetry must never become zero, and attribution must never be invented by
the runner.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.handoff.usage import (  # noqa: E402
    UsageContext,
    UsageRecord,
    normalize_usage,
    with_estimate,
)


def _rec(data=None, **ctx):
    return normalize_usage(
        data or {}, runner="deepinfra", model_id="m", session_key="s",
        context=UsageContext(**ctx) if ctx else None,
    )


# -- attribution (instruction 5) -------------------------------------------

def test_full_attribution_is_recorded():
    r = _rec({}, workflow="WF-1", milestone="01", role="implementer", attempt="001")
    assert (r.workflow, r.milestone, r.role, r.attempt) == ("WF-1", "01", "implementer", "001")


def test_absent_context_leaves_attribution_none():
    r = _rec({})
    assert r.workflow is None and r.milestone is None
    assert r.role is None and r.attempt is None


def test_partial_context_preserves_the_rest():
    r = _rec({}, workflow="WF-1", role="reviewer")
    assert r.workflow == "WF-1" and r.role == "reviewer"
    assert r.milestone is None and r.attempt is None


def test_two_roles_never_share_an_attribution_key():
    a = _rec({}, workflow="WF-1", milestone="01", role="implementer", attempt="001")
    b = _rec({}, workflow="WF-1", milestone="01", role="reviewer", attempt="001")
    assert (a.workflow, a.milestone, a.role, a.attempt) != (b.workflow, b.milestone, b.role, b.attempt)


# -- the three states (instruction 3) --------------------------------------

def test_provider_reported_counts_are_not_marked_estimated():
    r = _rec({"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
    assert (r.prompt_tokens, r.completion_tokens, r.total_tokens) == (10, 5, 15)
    assert r.estimated is False
    assert r.has_provider_usage is True


def test_missing_usage_is_none_never_zero():
    r = _rec({})
    assert r.prompt_tokens is None and r.completion_tokens is None
    assert r.total_tokens is None and r.cached_tokens is None
    assert r.estimated is False
    assert r.has_provider_usage is False


def test_provider_reported_zero_stays_zero():
    r = _rec({"usage": {"prompt_tokens": 0, "completion_tokens": 0}})
    assert r.prompt_tokens == 0 and r.completion_tokens == 0
    assert r.estimated is False


def test_estimate_is_marked_and_distinguishable_from_unavailable():
    plain = _rec({})
    est = with_estimate(plain, prompt_tokens=42)
    assert est.prompt_tokens == 42 and est.estimated is True
    assert plain.prompt_tokens is None and plain.estimated is False
    assert est != plain


def test_estimate_never_overwrites_provider_truth():
    r = _rec({"usage": {"prompt_tokens": 100}})
    assert with_estimate(r, prompt_tokens=999).prompt_tokens == 100


def test_estimate_rejects_an_unknown_field():
    import pytest
    with pytest.raises(ValueError):
        with_estimate(_rec({}), not_a_real_field=1)


def test_estimate_with_nothing_to_add_is_a_noop():
    r = _rec({})
    assert with_estimate(r) is r


# -- partial provider responses --------------------------------------------

def test_partial_response_keeps_the_present_fields():
    r = _rec({"usage": {"prompt_tokens": 7}})
    assert r.prompt_tokens == 7
    assert r.completion_tokens is None and r.total_tokens is None
    assert r.estimated is False


def test_cached_tokens_come_from_prompt_details():
    r = _rec({"usage": {"prompt_tokens": 50,
                       "prompt_tokens_details": {"cached_tokens": 30}}})
    assert r.cached_tokens == 30
    assert r.estimated is False


def test_garbage_values_never_become_counts():
    r = _rec({"usage": {"prompt_tokens": "12", "completion_tokens": -1,
                        "total_tokens": True}})
    assert r.prompt_tokens is None
    assert r.completion_tokens is None
    assert r.total_tokens is None


def test_usage_that_is_not_a_dict_is_treated_as_absent():
    assert _rec({"usage": "nope"}).prompt_tokens is None


# -- failed and cancelled calls --------------------------------------------

def test_failed_call_records_outcome_and_error():
    r = normalize_usage({}, runner="local", model_id="m", session_key="s",
                        outcome="error", error="boom")
    assert r.outcome == "error" and r.error == "boom"
    assert r.prompt_tokens is None


def test_cancelled_call_is_distinguishable_from_error():
    r = normalize_usage({}, runner="local", model_id="m", session_key="s",
                        outcome="cancelled")
    assert r.outcome == "cancelled" and r.error is None


# -- aggregation must preserve the three states ----------------------------

def test_aggregate_sums_provider_counts():
    from core.handoff.usage import aggregate_usage
    a = _rec({"usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    b = _rec({"usage": {"prompt_tokens": 20, "completion_tokens": 7}})
    total = aggregate_usage([a, b])
    assert total.prompt_tokens == 30
    assert total.completion_tokens == 12


def test_aggregate_of_only_unavailable_is_none_not_zero():
    from core.handoff.usage import aggregate_usage
    total = aggregate_usage([_rec({}), _rec({})])
    assert total.prompt_tokens is None
    assert total.completion_tokens is None


def test_aggregate_mixes_reported_and_unavailable_without_coalescing():
    from core.handoff.usage import aggregate_usage
    a = _rec({"usage": {"prompt_tokens": 10}})
    b = _rec({})
    total = aggregate_usage([a, b])
    assert total.prompt_tokens == 10          # the one real figure survives
    assert total.completion_tokens is None    # still absent, not 0
    assert total.records == 2
    assert total.unavailable_records == 1


# -- telemetry is passive (instruction 6) ----------------------------------

def test_normalize_does_not_mutate_the_response():
    data = {"usage": {"prompt_tokens": 10}, "choices": [{"message": {"content": "hi"}}]}
    before = repr(data)
    normalize_usage(data, runner="deepinfra", model_id="m", session_key="s")
    assert repr(data) == before, "normalize_usage must not touch the provider response"


def test_aggregate_does_not_mutate_its_records():
    from core.handoff.usage import aggregate_usage
    a = _rec({"usage": {"prompt_tokens": 10}})
    snapshot = a.as_dict()
    aggregate_usage([a])
    assert a.as_dict() == snapshot


# -- the sink path carries attribution through -----------------------------

def test_sink_receives_an_attributed_record():
    from core.handoff.usage import safe_emit
    seen = []
    rec = normalize_usage(
        {"usage": {"prompt_tokens": 10}}, runner="deepinfra", model_id="m",
        session_key="s",
        context=UsageContext(workflow="WF-1", milestone="01",
                             role="reviewer", attempt="001"),
    )
    safe_emit(seen.append, rec)
    assert len(seen) == 1
    got = seen[0]
    assert (got.workflow, got.milestone, got.role, got.attempt) == (
        "WF-1", "01", "reviewer", "001")
    assert got.prompt_tokens == 10 and got.estimated is False


def test_a_failing_sink_never_breaks_the_turn():
    from core.handoff.usage import safe_emit
    def boom(_rec):
        raise RuntimeError("sink down")
    safe_emit(boom, _rec({"usage": {"prompt_tokens": 1}}))   # must not raise
