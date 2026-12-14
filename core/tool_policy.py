"""Tool approval and per-agent vetoes for the open-model runners."""
from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable


@runtime_checkable
class ToolPolicy(Protocol):
    """Pre-authorise tools that would otherwise require approval."""

    def allows(self, tool_name: str, input_data: dict) -> bool:
        """True grants pre-approval. False leaves the decision to the approval ladder."""
        ...


@runtime_checkable
class VetoToolPolicy(ToolPolicy, Protocol):
    """A tool policy that can also deny calls outside the agent's scope."""

    def denies(self, tool_name: str, input_data: dict) -> bool:
        """True vetoes the call. False lets the normal approval checks continue."""
        ...


class NullPolicy:
    """A policy that authorises nothing. Useful as an explicit default in tests."""

    def allows(self, tool_name: str, input_data: dict) -> bool:
        return False


def policy_allows(
    policy: Optional[ToolPolicy], tool_name: str, input_data: dict
) -> bool:
    """Return whether the policy granted pre-approval.

    An error in the pre-approval hook withholds that grant.
    """
    if policy is None:
        return False
    try:
        return bool(policy.allows(tool_name, input_data))
    except Exception:
        return False


_NO_VETO = object()


def resolve_tool_approval(
    *,
    rule_decision: str,
    policy: Optional[ToolPolicy],
    tool_name: str,
    input_data: dict,
    auto_approved: bool,
) -> tuple[str, str]:
    """Return the decision and its audit reason."""
    if rule_decision == "deny":
        return "deny", "deny_rule"
    try:
        veto = getattr(policy, "denies", _NO_VETO)
        if veto is not _NO_VETO:
            denied = veto(tool_name, input_data)
            if not isinstance(denied, bool):
                return "deny", "policy_error"
            if denied:
                return "deny", "policy_deny"
    except Exception:
        return "deny", "policy_error"
    if rule_decision == "allow":
        return "allow", "allow_rule"
    if policy_allows(policy, tool_name, input_data):
        return "allow", "policy_allow"
    if auto_approved:
        return "allow", "auto_allow"
    return "ask", "ask"


def decide(
    *,
    rule_decision: str,
    policy: Optional[ToolPolicy],
    tool_name: str,
    input_data: dict,
    auto_approved: bool,
) -> str:
    """Resolve a tool call to 'allow', 'deny', or 'ask'."""
    decision, _ = resolve_tool_approval(
        rule_decision=rule_decision,
        policy=policy,
        tool_name=tool_name,
        input_data=input_data,
        auto_approved=auto_approved,
    )
    return decision
