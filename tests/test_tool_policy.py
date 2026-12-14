"""Scoped tool approval — the ladder ordering is the safety property.

`decide()` is the single place the approval order is encoded, so these tests are about order,
not just outcomes. The critical one: a policy must never override an operator's deny rule.
"""
import asyncio
from importlib import import_module

import pytest

from core.tool_policy import NullPolicy, ToolPolicy, VetoToolPolicy, decide, policy_allows


class AllowAll:
    def allows(self, tool_name, input_data):
        return True


class VetoWrite(AllowAll):
    def denies(self, tool_name, input_data):
        return tool_name in {"Write", "AskUserQuestion"}


class BrokenVeto(AllowAll):
    def denies(self, tool_name, input_data):
        raise RuntimeError("scope unavailable")


class AllowBash:
    def allows(self, tool_name, input_data):
        return tool_name == "Bash"


class Boom:
    def allows(self, tool_name, input_data):
        raise RuntimeError("policy exploded")


def _decide(rule="ask", policy=None, auto=False, tool="Bash", args=None):
    return decide(rule_decision=rule, policy=policy, tool_name=tool,
                  input_data=args or {"command": "pytest"}, auto_approved=auto)


# --------------------------------------------------------------------------
# Ordering: deny always wins
# --------------------------------------------------------------------------

def test_deny_rule_beats_an_allow_all_policy():
    """The whole safety property. A policy must not re-enable what an operator denied."""
    assert _decide(rule="deny", policy=AllowAll()) == "deny"


def test_deny_rule_beats_auto_approve():
    assert _decide(rule="deny", auto=True) == "deny"


def test_allow_rule_beats_a_legacy_policy_that_does_not_preapprove():
    """An allows-only policy can abstain from granting approval."""
    assert _decide(rule="allow", policy=NullPolicy()) == "allow"


# --------------------------------------------------------------------------
# The policy rung sits between rules and the thread-wide flag
# --------------------------------------------------------------------------

def test_policy_allows_a_call_that_would_otherwise_ask():
    assert _decide(rule="ask", policy=AllowBash(), tool="Bash") == "allow"


def test_policy_does_not_allow_out_of_scope():
    assert _decide(rule="ask", policy=AllowBash(), tool="Write") == "ask"


def test_policy_is_consulted_before_the_thread_wide_flag():
    """Scoped approval is more specific than a blanket flag, so it is reported first."""
    assert _decide(rule="ask", policy=AllowBash(), auto=False) == "allow"


def test_no_policy_falls_back_to_existing_behaviour():
    """Without a policy the ladder is unchanged: auto-approve, else ask."""
    assert _decide(rule="ask", policy=None, auto=True) == "allow"
    assert _decide(rule="ask", policy=None, auto=False) == "ask"


def test_null_policy_authorises_nothing():
    assert _decide(rule="ask", policy=NullPolicy(), auto=False) == "ask"


# --------------------------------------------------------------------------
# Fail closed
# --------------------------------------------------------------------------

def test_raising_legacy_policy_withholds_preapproval():
    """A broken scope check must not widen permissions."""
    assert policy_allows(Boom(), "Bash", {}) is False
    assert _decide(rule="ask", policy=Boom(), auto=False) == "ask"


def test_policy_returning_truthy_non_bool_is_coerced():
    class Truthy:
        def allows(self, tool_name, input_data):
            return "yes"
    assert policy_allows(Truthy(), "Bash", {}) is True


def test_none_policy_is_not_an_error():
    assert policy_allows(None, "Bash", {}) is False


# --------------------------------------------------------------------------
# The protocol itself
# --------------------------------------------------------------------------

def test_builtin_policies_satisfy_the_protocol():
    assert isinstance(NullPolicy(), ToolPolicy)
    assert isinstance(AllowBash(), ToolPolicy)
    assert isinstance(VetoWrite(), VetoToolPolicy)


def test_protocol_rejects_a_non_conforming_object():
    assert not isinstance(object(), ToolPolicy)


@pytest.mark.parametrize("rule, auto", [("allow", False), ("ask", True), ("ask", False)])
def test_veto_takes_precedence_over_approval(rule, auto):
    assert _decide(rule=rule, policy=VetoWrite(), auto=auto, tool="Write") == "deny"


def test_veto_failure_denies_even_with_an_operator_allow():
    assert _decide(rule="allow", policy=BrokenVeto(), auto=True) == "deny"


def test_invalid_veto_result_denies_even_with_an_operator_allow():
    class InvalidVeto(AllowAll):
        def denies(self, tool_name, input_data):
            return None

    assert _decide(rule="allow", policy=InvalidVeto(), auto=True) == "deny"


@pytest.mark.parametrize("backend", ["deepinfra", "fireworks", "local"])
@pytest.mark.parametrize(("tool", "rules", "auto", "audit_decision"), [
    ("Write", {"allow": ["Write"]}, False, "policy_deny"),
    ("Write", {}, True, "policy_deny"),
    ("Write", {}, False, "policy_deny"),
    ("Read", {"deny": ["Read"], "allow": ["Read"]}, True, "deny_rule"),
    ("Read", {}, False, "policy_allow"),
    ("AskUserQuestion", {}, False, "policy_deny"),
])
def test_runner_callback_enforces_veto_before_approval(
    monkeypatch, backend, tool, rules, auto, audit_decision,
):
    runner = import_module(f"runners.{backend}")
    monkeypatch.setattr(runner, "CLAUDE_SETTINGS", {"permissions": rules})
    monkeypatch.setattr(runner, "SDK_ALLOWED_TOOLS", set())
    monkeypatch.setattr(runner, "BLOCKED_PATTERNS", ())
    monkeypatch.setattr(runner.approvals, "is_auto_approved", lambda _: auto)
    audit = []

    class Store:
        def append_audit_log(self, thread_id, kind, record):
            audit.append(record["decision"])

    async def unexpected_prompt(*args, **kwargs):
        pytest.fail("Tool approval must resolve without prompting")

    monkeypatch.setattr(runner.approvals, "request", unexpected_prompt)
    monkeypatch.setattr(runner.approvals, "request_answer", unexpected_prompt)
    platform = runner.PlatformConfig(agent_id="scope-test", session_store=Store())
    kwargs = {"runner_name": "local"} if backend == "local" else {}
    callback = runner._make_permission_callback(
        "scope-test", unexpected_prompt, platform,
        interrupt_requested=set(), policy=VetoWrite(), **kwargs,
    )

    args = {"file_path": "candidate.txt"}
    if tool == "AskUserQuestion":
        args = {"questions": [{"question": "Proceed with the review?"}]}
    result = asyncio.run(callback(tool, args))

    expected = (runner.PermissionResultAllow if audit_decision == "policy_allow"
                else runner.PermissionResultDeny)
    assert isinstance(result, expected)
    assert audit == [audit_decision]
