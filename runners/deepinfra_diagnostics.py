"""DeepInfra diagnostics for malformed output, including DSML and bare-angle floods.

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
request" is not the same as "the request the caller built" — this module counts
the attempt that actually won.

The diagnostic contains counts, identifiers and flags. The runner emits one event
per rejected completion, including floods detected before a successful retry.

This is unrelated to orchestration usage attribution and shares no state with it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

#: Tag prepended to the structured event, matching the existing ``[clm]`` style.
_EVENT_TAG = "[diag]"

#: ``tools_present`` values. Three states, because "the request carried no tools"
#: and "there was no request body to inspect" are different facts, and collapsing
#: them would make a missing record look like evidence of absence.
TOOLS_PRESENT = True
TOOLS_ABSENT = False
TOOLS_UNKNOWN: None = None


@dataclass(frozen=True)
class RequestAttempt:
    """What one outbound send actually carried.

    Built at the transport, immediately around the provider call, because the
    winning send may be a retry and a locally rejected candidate is not a send at
    all. ``attempt`` is 1-based in *send* order, so it equals the number of
    provider sends made in this logical inference up to and including the one
    that produced the completion.
    """

    #: 1-based position in the send order for this logical inference.
    attempt: int
    #: Whether this send's request body carried a non-empty ``tools`` array.
    #: ``None`` when the body was not available to inspect.
    tools_present: bool | None
    #: How many tool schemas it carried. Counted, never the schemas themselves.
    tool_count: int | None
    #: Which recovery path produced this send, if any.
    #: "" for the first request, "cache_key_retry", "context_limit_recovery".
    route: str = ""


class SendCounter:
    """Counts provider sends for one logical inference.

    The count is incremented at the send itself, so it cannot drift from reality:
    a candidate rejected by the local budget gate never calls :meth:`next`, and
    therefore never consumes a number. That is the property the arithmetic
    approach got wrong — it derived the number from the loop position, so a
    skipped candidate still advanced it and the recorded attempt disagreed with
    the sends the provider actually saw.
    """

    def __init__(self) -> None:
        self._sent = 0

    @property
    def sent(self) -> int:
        """How many provider sends have happened so far."""
        return self._sent

    def next(self, kwargs: dict | None, *, route: str = "") -> RequestAttempt:
        """Record one send and return what it carried.

        Called immediately before the provider call, so the returned attempt
        describes the send that is about to happen. ``kwargs`` is the body being
        sent; passing ``None`` records the attempt with unknown tools metadata
        rather than claiming the request carried none.
        """
        self._sent += 1
        return describe_attempt(self._sent, kwargs, route=route)


def describe_attempt(
    attempt: int, kwargs: dict | None, *, route: str = "",
) -> RequestAttempt:
    """Capture the correlation fields from a prepared request body.

    ``kwargs`` is the body handed to the provider client. Only its ``tools``
    entry is inspected, and only for presence and length — never its contents.

    When the body is unavailable (``None``) the tools fields are recorded as
    unknown, not ``False``: a missing record is not evidence that the request
    carried no tools.
    """
    if kwargs is None:
        return RequestAttempt(
            attempt=attempt, tools_present=TOOLS_UNKNOWN,
            tool_count=None, route=route,
        )
    tools = kwargs.get("tools")
    present = bool(tools)
    return RequestAttempt(
        attempt=attempt,
        tools_present=TOOLS_PRESENT if present else TOOLS_ABSENT,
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
    event_type: str = "dsml_leak",
) -> dict:
    """Build an event for a rejected provider completion.

    Every field is an identifier, a flag or a count. Nothing here can carry a
    prompt, a reply, tool arguments or a credential, which is what makes the
    event safe to log at the point of failure.

    ``completion_id`` is the provider's own ID, the handle a provider report is
    keyed on. It is ``None`` when the response omitted one, and is recorded as
    absent rather than omitted, so a reader can tell "no id" from "not captured".

    ``tools_present`` is ``true``, ``false`` or ``null``. ``null`` means the
    request body was not available to inspect — missing evidence, which is not
    the same as a request that carried no tools.
    """
    return {
        "event": event_type,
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
