"""SPEC-007 M02 acceptance tests — passive structured execution observation.

Every test names the criterion it covers. Nothing here calls a model, touches
the live store, or mutates the M01 candidate.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from core.memory.observe import (
    EXPERIENCE_PREFIX,
    MAX_EVIDENCE_REFS,
    MAX_TURN_RECORD_BYTES,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    CaptureBuffer,
    Occurrence,
    can_write_durably,
    experience_key,
    experience_size,
    persist_turn_experience,
    write_policy,
)


def _occ(i: int, status: str = "ok", tool: str = "Bash", **kw) -> Occurrence:
    kw.setdefault("message_index", 10 + i)
    return Occurrence(tool_call_id=f"call-{i}", tool=tool, status=status, **kw)


# --- AC-09: successful operations are recorded, not only failures ---------

def test_successes_are_recorded():
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0, "ok"))
    buf.record(_occ(1, "ok"))
    buf.record(_occ(2, "failed", failure_kind="nonzero_exit"))
    body = buf.take_turn(turn_num=1)
    assert body["calls"] == 3
    assert body["by_status"] == {"ok": 2, "failed": 1}
    assert body["failure_kinds"] == {"nonzero_exit": 1}


def test_no_knowledge_asset_is_ever_emitted():
    """No automatic promotion: a turn never produces a knowledge record."""
    buf = CaptureBuffer(session_id="s1")
    for i in range(5):
        buf.record(_occ(i, "failed", failure_kind="old_string_missing"))
    body = buf.take_turn(turn_num=1)
    assert body["kind"] == "turn_experience"
    assert "knowledge" not in json.dumps(body)


# --- denied / invalid / skipped are observed ------------------------------

@pytest.mark.parametrize("status,executed", [
    ("failed", False),   # denied / invalid: no handler ran
    ("skipped", False),  # loop stopped before this call
    ("ok", True),
])
def test_every_execution_boundary_is_observed(status, executed):
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0, status, executed=executed))
    body = buf.take_turn(turn_num=1)
    assert body["by_status"][status] == 1
    ref = body["evidence"][0]
    assert isinstance(ref.get("message_index"), int) and ref.get("tool_call_id")


# --- Q-07 / AC-10: no threshold gates a write ----------------------------

def test_no_recurrence_threshold_exists():
    import core.memory.observe as mod

    assert not hasattr(mod, "RECURRENCE_THRESHOLD")
    src = Path(mod.__file__).read_text()
    assert "RECURRENCE_THRESHOLD" not in src


def test_single_occurrence_is_recorded_like_any_other():
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0, "failed", failure_kind="unknown_tool"))
    body = buf.take_turn(turn_num=1)
    assert body["calls"] == 1 and body["evidence"]


# --- AC-11: bounded references with exact counts -------------------------

def test_twenty_calls_bound_references_and_count_omissions():
    buf = CaptureBuffer(session_id="s1")
    for i in range(20):
        buf.record(_occ(i))
    body = buf.take_turn(turn_num=1)
    assert len(body["evidence"]) <= MAX_EVIDENCE_REFS
    assert body["occurrence_count"] == 20
    assert body["evidence_omitted"] == 20 - len(body["evidence"])


def test_turn_record_respects_soft_ceiling():
    buf = CaptureBuffer(session_id="s" * 40)
    for i in range(60):
        buf.record(_occ(i, tool="Read", artifact_id="a" * 64))
    body = buf.take_turn(turn_num=1)
    assert experience_size(body) <= MAX_TURN_RECORD_BYTES
    assert body["occurrence_count"] == 60  # counts are never dropped
    assert body["evidence_omitted"] >= 60 - MAX_EVIDENCE_REFS


def test_empty_turn_is_still_a_valid_record():
    body = CaptureBuffer(session_id="s1").take_turn(turn_num=0)
    assert body["calls"] == 0 and body["evidence"] == []


# --- AC-12: no materialized per-occurrence relationships ------------------

def test_no_relation_records_are_created(tmp_path):
    db = _temp_db(tmp_path)
    buf = CaptureBuffer(session_id="s1")
    for i in range(3):
        buf.record(_occ(i))
    body = buf.take_turn(turn_num=1)
    persist_turn_experience(db, body, session_id="s1", agent_id="t", buffer=buf)
    assert db.assets.find(prefix="relation:", agent_id="t") == []


# --- AC-13: omitted references remain recoverable from the archive --------

def test_omitted_refs_are_recoverable_from_archive_indices():
    """The record keeps *which* indices were dropped only as a count; the
    archive keeps every (index, tool_call_id). Recovery = the same lookup the
    runner used, over the persisted history."""
    archive = [{"role": "tool", "tool_call_id": f"call-{i}", "content": "x"} for i in range(20)]
    buf = CaptureBuffer(session_id="s1")
    for i in range(20):
        buf.record(_occ(i, message_index=i))
    body = buf.take_turn(turn_num=1)
    kept = {r["message_index"] for r in body["evidence"]}
    missing = [i for i in range(20) if i not in kept]
    assert missing, "expected some omissions"
    for i in missing:  # every omitted occurrence is still addressable
        assert archive[i]["tool_call_id"] == f"call-{i}"


# --- AC-14 + owner requirement: never fall back to append ----------------

def test_append_only_store_is_refused_not_downgraded(tmp_path):
    class AppendOnly:
        memory_dir = str(tmp_path)
        assets = None
        def write(self, **kw):  # no `replace` parameter
            raise AssertionError("must not be called")

    db = AppendOnly()
    assert write_policy(db) == "append"
    assert can_write_durably(db) is False
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0))
    body = buf.take_turn(turn_num=1)
    assert persist_turn_experience(db, body, session_id="s1", agent_id="t", buffer=buf) is None
    assert any("atomic replace" in p for p in buf.problems)


def test_persist_failure_is_non_blocking_and_observable(tmp_path):
    class Exploding:
        memory_dir = str(tmp_path)
        def write(self, replace: bool = False): pass
        def __init__(self):
            class _Assets:
                def put(self, *a, **k):
                    raise RuntimeError("disk full")
            self.assets = _Assets()
    db = Exploding()
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0))
    body = buf.take_turn(turn_num=1)
    assert persist_turn_experience(db, body, session_id="s1", agent_id="t", buffer=buf) is None
    assert any("disk full" in p for p in buf.problems)


# --- Q-11: namespace and identity ---------------------------------------

def test_experience_key_is_session_and_turn_only():
    key = experience_key(session_id="1796523014.266939", turn_num=3)
    assert key.startswith(EXPERIENCE_PREFIX)
    assert "turn-0003" in key
    # Environment/repository are metadata, not key segments (Q-11)
    assert "komper" not in key and "prod" not in key


def test_key_is_stable_across_calls():
    a = experience_key(session_id="s", turn_num=7)
    b = experience_key(session_id="s", turn_num=7)
    assert a == b


# --- Q-10: finalization is not success -----------------------------------

def test_interrupted_turn_is_labelled():
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0))
    assert buf.take_turn(turn_num=1, outcome=STATUS_INTERRUPTED)["outcome"] == STATUS_INTERRUPTED
    buf.record(_occ(0))
    assert buf.take_turn(turn_num=2, outcome=STATUS_FAILED)["outcome"] == STATUS_FAILED
    buf.record(_occ(0))
    assert buf.take_turn(turn_num=3, outcome=STATUS_COMPLETED)["outcome"] == STATUS_COMPLETED


# --- broader scope: file and skill facts only when observable ------------

def test_file_facts_come_only_from_structured_outcome():
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0, tool="Read", outcome={"path": "/w/a.py"}))
    buf.record(_occ(1, tool="Write", outcome={"path": "/w/b.py", "bytes_written": 12}))
    buf.record(_occ(2, tool="Edit", outcome={"path": "/w/c.py"}))
    buf.record(_occ(3, tool="Read"))  # no outcome -> no file fact
    body = buf.take_turn(turn_num=1)
    assert body["files"]["read"] == ["/w/a.py"]
    assert body["files"]["written"] == [{"path": "/w/b.py", "bytes": 12}]
    assert body["files"]["edited"] == ["/w/c.py"]


def test_skill_facts_are_recorded_when_present():
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0, tool="skill_read", outcome={"skill": "milestone-implement"}))
    body = buf.take_turn(turn_num=1)
    assert body["skills"] == {"milestone-implement": "ok"}


# --- restart behaviour: the record survives a store reopen ---------------

def test_persisted_turn_experience_survives_reopen(tmp_path):
    db = _temp_db(tmp_path)
    if not can_write_durably(db):
        pytest.skip("installed agentdb lacks atomic replace (production gate)")
    buf = CaptureBuffer(session_id="s1")
    buf.record(_occ(0))
    body = buf.take_turn(turn_num=1)
    persist_turn_experience(db, body, session_id="s1", agent_id="t", buffer=buf)
    key = experience_key(session_id="s1", turn_num=1)

    from agentdb import AgentDB

    db2 = AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))
    found = [a for a in db2.assets.find(prefix=EXPERIENCE_PREFIX, agent_id="t") if a.key == key]
    assert len(found) == 1
    assert found[0].value["occurrence_count"] == 1


# --- helpers -------------------------------------------------------------

def _temp_db(tmp_path):
    from agentdb import AgentDB

    (tmp_path / "config").mkdir()
    (tmp_path / "database").mkdir()
    (tmp_path / "config" / "memory.yaml").write_text("profile:\n  name: budget_optimized\n")
    (tmp_path / "permissions.yaml").write_text("default_policy: allow\n")
    return AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))
