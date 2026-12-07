"""DeepInfra diagnostic for a DSML leak in a completion.

A provider sometimes returns a completion whose prose ends in its tool-protocol
markup while carrying no structured ``tool_calls``. The reply guard already turns
that into a failed turn (PR #70); what it cannot say is *why* the provider did it.

The question that decides where to fix it is narrow:

* If the provider received a request carrying a non-empty ``tools`` array and
  still wrote the call into ``content``, the defect is provider-side and the next
  step is a provider report keyed on the completion ID.
* If no ``tools`` array was sent, the defect is in request assembly inside
  AgentGate.

Answering that needs one field the guard did not previously have: whether the
*specific request attempt that produced this response* carried tools. A
completion can follow a cache-key retry or a context-limit recovery, so "the
request" is not the same as "the request the caller built" — this module records
the attempt that actually won.

The event is deliberately contentless. It carries counts, identifiers and flags
only: no prompts, no reply text, no tool arguments, no credentials. It is emitted
once, and only when the guard fires.

This is unrelated to orchestration usage attribution and shares no state with it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

#: Tag prepended to the structured event, matching the existing ``[clm]`` style.
_EVENT_TAG = "[diag]"


@dataclass(frozen=True)
class RequestAttempt:
    """What one outbound request attempt actually carried.

    Built by the transport path, not by the caller, because the winning attempt
    may be a retry. ``attempt`` is 1-based in send order, so a value above 1
    means the completion came from a retry rather than the first request.
    """

    #: 1-based position in the send order for this logical inference.
    attempt: int
    #: Whether this attempt's request body carried a non-empty ``tools`` array.
    tools_present: bool
    #: How many tool schemas it carried. Counted, never the schemas themselves.
    tool_count: int
    #: Which recovery path produced this attempt, if any.
    #: "" for the first request, "cache_key_retry", "context_limit_recovery".
    route: str = ""


def describe_attempt(attempt: int, kwargs: dict, *, route: str = "") -> RequestAttempt:
    """Capture the correlation fields from a prepared request body.

    ``kwargs`` is the body handed to the provider client. Only its ``tools``
    entry is inspected, and only for presence and length.
    """
    tools = kwargs.get("tools")
    present = bool(tools)
    return RequestAttempt(
        attempt=attempt,
        tools_present=present,
        tool_count=len(tools) if present else 0,
        route=route,
    )


def leak_event(
    *,
    attempt: RequestAttempt,
    model_id: str,
    completion_id: str | None,
    finish_reason: str | None,
    tool_call_count: int,
    session_id: str,
) -> dict:
    """Build the single event emitted when the DSML guard fires.

    Every field is an identifier, a flag or a count. Nothing here can carry a
    prompt, a reply, tool arguments or a credential, which is what makes the
    event safe to log at the point of failure.

    ``completion_id`` is the provider's own ID, the handle a provider report is
    keyed on. It is ``None`` when the response omitted one, and is recorded as
    absent rather than omitted, so a reader can tell "no id" from "not captured".
    """
    return {
        "event": "dsml_leak",
        "backend": "deepinfra",
        "model_id": model_id,
        "completion_id": completion_id,
        "finish_reason": finish_reason,
        "tool_call_count": tool_call_count,
        "tools_present": attempt.tools_present,
        "tool_count": attempt.tool_count,
        "attempt": attempt.attempt,
        "route": attempt.route,
        "session_id": session_id,
    }


def emit_leak_event(event: dict) -> None:
    """Write the event through the existing structured logging path.

    Mirrors ``_emit_budget_event``: one line, JSON, no content. Never raises —
    a diagnostic must not turn a handled failure into an unhandled one.
    """
    try:
        print(f"{_EVENT_TAG} {json.dumps(event, separators=(',', ':'))}")
    except Exception:
        pass
