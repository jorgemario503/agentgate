"""Resolve one host-bound turn's receipts for read-only failure discovery."""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from core.memory.observe import experience_key
from core.tools.arguments import ExecutionRecord

_MAX_ARCHIVE_BYTES = 8 * 1024 * 1024


def read_restart_receipts(
    db, *, agent_id: str, session_id: str, binding: tuple[str, str],
    history_dir: Path, messages: list[dict],
) -> tuple[ExecutionRecord, ...]:
    """Read a policy-visible asset and match its exact call/result pairs.

    The caller supplies a trusted (turn ID, archive reference) for this logical
    session. Transcript content can confirm correspondence, never grant scope.
    """
    turn_id, reference = binding
    if not agent_id or not session_id or not turn_id or not reference:
        return ()
    key = experience_key(session_id=session_id, turn_id=turn_id)
    try:
        matches = [asset for asset in db.assets.find(
            prefix=key, type="turn_experience", agent_id=agent_id, include_expired=False,
        ) if asset.key == key]
        if len(matches) != 1:
            return ()
        asset = matches[0]
        if (
            asset.metadata.get("session_id") != session_id
            or not isinstance(asset.value, dict)
            or asset.value.get("turn_id") != turn_id
            or asset.value.get("archive_ref") != reference
        ):
            return ()
        directory = Path(history_dir)
        digest = re.fullmatch(rf"{re.escape(directory.name)}/_turn_evidence/([0-9a-f]{{64}})\.json", reference)
        if not digest:
            return ()
        path = directory.parent / reference
        if path.resolve() != directory.resolve() / "_turn_evidence" / path.name or not path.is_file():
            return ()
        with path.open("rb") as archive:
            data = archive.read(_MAX_ARCHIVE_BYTES + 1)
        if len(data) > _MAX_ARCHIVE_BYTES or hashlib.sha256(data).hexdigest() != digest[1]:
            return ()
        entries = json.loads(data)
    except (OSError, ValueError, TypeError, RuntimeError):
        return ()
    if not isinstance(entries, list):
        return ()

    calls, results = {}, {}
    call_counts, result_counts = Counter(), Counter()
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict) or not isinstance(call.get("id"), str):
                    continue
                call_id = call.get("id")
                call_counts[call_id] += 1
                calls[call_id] = call
        elif message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str):
                continue
            result_counts[call_id] += 1
            results[call_id] = message

    records = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        observation = entry.get("observation")
        if not isinstance(observation, dict):
            continue
        call_id = observation.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        if (
            call_counts[call_id] != 1 or result_counts[call_id] != 1
            or entry.get("call") != calls[call_id] or entry.get("result") != results[call_id]
        ):
            continue
        tool = observation.get("tool")
        status = observation.get("status")
        executed = observation.get("executed")
        function = calls[call_id].get("function")
        if (
            not isinstance(tool, str) or not isinstance(function, dict) or tool != function.get("name")
            or status not in ("ok", "failed", "skipped") or not isinstance(executed, bool)
        ):
            continue
        failure_kind = observation.get("failure_kind")
        records.append(ExecutionRecord(
            call_id, tool, status, failure_kind if isinstance(failure_kind, str) else "", executed,
        ))
    counts = Counter(record.tool_call_id for record in records)
    return tuple(record for record in records if counts[record.tool_call_id] == 1)
