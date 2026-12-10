"""Validate the provider-facing history without rewriting the session archive."""

from collections import Counter

from runners.open_model_response import malformed_reply_kind


def request_history(messages: list[dict]) -> list[dict]:
    """Keep clean prose and complete, unambiguous call/result pairs in each batch."""
    outgoing = []
    index = 0
    while index < len(messages):
        message = messages[index]
        index += 1
        role = message.get("role")
        if role == "tool":
            continue  # No adjacent assistant call owns this result.
        if role != "assistant":
            outgoing.append(message)
            continue

        content = message.get("content")
        malformed = malformed_reply_kind(content) is not None
        calls = message.get("tool_calls") or []
        if not calls:
            if not malformed:
                outgoing.append(message)
            continue

        results = []
        while index < len(messages) and messages[index].get("role") == "tool":
            results.append(messages[index])
            index += 1

        call_ids = Counter(call.get("id") for call in calls)
        result_ids = Counter(result.get("tool_call_id") for result in results)
        paired = {key for key, count in call_ids.items()
                  if key and count == result_ids[key] == 1}
        if len(paired) == len(calls) == len(results) and not malformed:
            outgoing.extend([message, *results])
        elif paired:
            outgoing.append({
                **message,
                "content": None if malformed else content,
                "tool_calls": [call for call in calls if call.get("id") in paired],
            })
            outgoing.extend(result for result in results if result.get("tool_call_id") in paired)
        elif not malformed and content:
            outgoing.append({key: value for key, value in message.items() if key != "tool_calls"})

    return outgoing
