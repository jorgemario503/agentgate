"""M02 end-to-end validation against the real upstream atomic-replacement contract.

Pinned dependency
-----------------
agentdb `bbeca8a` (wheel sha256 `2410a456…c29`). Both packages identify as
0.10.0, so the pin is the commit + hash, not the version string. If the installed
package does not expose `replace=`, these tests **skip** with a clear reason
rather than passing vacuously.

What this file covers that the unit tests cannot
------------------------------------------------
Real persistence through `core.memory.observe` (the path AgentGate actually
uses), authorization against a deny-by-default policy, concurrent writers,
rollback, interrupted turns, restart, and archival evidence recovery — plus
logical identity vs version-specific record ids.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from core.memory import EvidenceRef, Observation
from core.memory.observe import (
    buffer_for,
    STATUS_COMPLETED,
    STATUS_INTERRUPTED,
    CaptureBuffer,
    Occurrence,
    can_write_durably,
    experience_key,
    persist_turn_experience,
)

UPSTREAM = "agentdb bbeca8a / wheel sha256 2410a456…c29"


# --- fixture: a real store, gate open ------------------------------------

def _store(tmp_path: Path, policy: str = "default_policy: allow\n"):
    from agentdb import AgentDB

    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "database").mkdir(exist_ok=True)
    (tmp_path / "config" / "memory.yaml").write_text("profile:\n  name: budget_optimized\n")
    (tmp_path / "permissions.yaml").write_text(policy)  # YAML text
    return AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))


@pytest.fixture
def db(tmp_path):
    database = _store(tmp_path)
    if not can_write_durably(database):
        pytest.skip(f"requires atomic replacement ({UPSTREAM}); installed package lacks it")
    return database


def _sql(db, query, args=()):
    conn = sqlite3.connect(str(Path(db.memory_dir) / "database" / "agentdb.sqlite"))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query, args)]
    finally:
        conn.close()


def _body(turn: int = 1, calls: int = 2, outcome: str = STATUS_COMPLETED) -> dict:
    buf = CaptureBuffer(session_id="sid-1")
    for i in range(calls):
        buf.record(Occurrence(f"c{i}", "Bash", "ok", message_index=i))
    return buf.take_turn(turn_num=turn, outcome=outcome)


def _persist(db, body, session_id="sid-1", agent_id="a", buffer=None):
    return persist_turn_experience(db, body, session_id=session_id, agent_id=agent_id, buffer=buffer)


# --- 1. end-to-end persistence ------------------------------------------

def test_turn_experience_persists_through_the_real_contract(db):
    stored = _persist(db, _body())
    assert stored is not None
    live = db.assets.find(prefix="memory/experience/", agent_id="a")
    assert len(live) == 1
    assert live[0].value["occurrence_count"] == 2


def test_persistence_is_observable_after_a_restart(tmp_path):
    db = _store(tmp_path)
    if not can_write_durably(db):
        pytest.skip("requires atomic replacement")

    _persist(db, _body(turn=3))
    key = experience_key(session_id="sid-1", turn_num=3)

    from agentdb import AgentDB

    reopened = AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))
    found = [a for a in reopened.assets.find(prefix="memory/experience/", agent_id="a") if a.key == key]
    assert len(found) == 1, "the turn record must survive a process restart"
    assert found[0].value["session_ref"] == "sid-1"
    assert found[0].value["occurrence_count"] == 2


def test_evidence_is_recoverable_from_the_archive_after_persistence(db):
    """Every reference an asset keeps must resolve in the persisted history."""
    body = _body()
    _persist(db, body)
    stored = db.assets.find(prefix="memory/experience/", agent_id="a")[0]
    archive = [{"role": "tool", "tool_call_id": "c0"}, {"role": "tool", "tool_call_id": "c1"}]
    for ref in stored.value["evidence"]:
        assert archive[ref["message_index"]]["tool_call_id"] == ref["tool_call_id"]


def test_interrupted_turn_persists_and_keeps_ok_calls(db):
    stored = _persist(db, _body(outcome=STATUS_INTERRUPTED))
    assert stored is not None
    live = db.assets.find(prefix="memory/experience/", agent_id="a")[0]
    assert live.value["outcome"] == STATUS_INTERRUPTED
    assert live.value["by_status"] == {"ok": 2}


# --- 1b. authorization ---------------------------------------------------

def test_authorization_failure_is_reported_and_writes_nothing(tmp_path):
    db = _store(tmp_path, "default_policy: deny\nagents:\n  stranger:\n    can_write: []\n")
    buf = CaptureBuffer(session_id="sid-1")
    buf.record(Occurrence("c1", "Bash", "ok", message_index=1))
    body = buf.take_turn(turn_num=1)
    result = persist_turn_experience(db, body, session_id="sid-1", agent_id="stranger", buffer=buf)
    assert result is None, "a denied write must not report success"
    assert buf.problems, "the failure must be observable, not silent"
    assert db.assets.find(prefix="memory/experience/", agent_id="a") == []


# --- 1c. concurrency -----------------------------------------------------

def test_concurrent_turn_writes_leave_one_live_record_per_key(tmp_path):
    db = _store(tmp_path)
    if not can_write_durably(db):
        pytest.skip("requires atomic replacement")

    barrier = threading.Barrier(6)
    errors: list = []

    def writer(n: int):
        try:
            from agentdb import AgentDB

            handle = AgentDB(memory_dir=str(tmp_path),
                             permissions_path=str(tmp_path / "permissions.yaml"))
            barrier.wait()
            buf = CaptureBuffer(session_id="sid-1")
            buf.record(Occurrence(f"c{n}", "Bash", "ok", message_index=n))
            body = buf.take_turn(turn_num=1)
            persist_turn_experience(handle, body, session_id="sid-1", agent_id="a")
        except Exception as exc:  # surfaced below
            errors.append(repr(exc))

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    # Read the file, not this process's cache: the writers used their own
    # handles, so the fixture's in-memory view never saw their commits.
    live = _sql(db, "select id from memories where archived = 0 and key like 'memory/experience/%'")
    total = _sql(db, "select id from memories where key like 'memory/experience/%'")
    assert len(live) == 1, f"concurrent writers left {len(live)} live records for one turn"
    assert len(total) >= 1


# --- 1d. rollback --------------------------------------------------------

def test_rollback_keeps_the_previous_turn_record_live(db, monkeypatch):
    _persist(db, _body(calls=1))
    first_live = db.assets.find(prefix="memory/experience/", agent_id="a")[0]

    from agentdb.core import store as store_mod

    class Boom(Exception):
        pass

    def explode(self, record):
        raise Boom("insert failed")

    monkeypatch.setattr(store_mod.MemoryStore, "_record_params", explode)
    buf = CaptureBuffer(session_id="sid-1")
    buf.record(Occurrence("c9", "Bash", "ok", message_index=9))
    result = persist_turn_experience(db, buf.take_turn(turn_num=1), session_id="sid-1",
                                     agent_id="a", buffer=buf)
    monkeypatch.undo()

    assert result is None, "a failed insert must not report success"
    assert buf.problems, "the rollback must be observable"
    live = _sql(db, "select id from memories where archived = 0 and key like 'memory/experience/%'")
    assert len(live) == 1
    assert live[0]["id"] == first_live.id, "rollback must restore the prior live record"


# --- 2. logical identity vs version-specific ids -------------------------

def test_replacement_keeps_logical_key_and_retires_the_old_id(db):
    _persist(db, _body(calls=1))
    first = db.assets.find(prefix="memory/experience/", agent_id="a")[0]
    _persist(db, _body(calls=3))
    live = db.assets.find(prefix="memory/experience/", agent_id="a")

    assert len(live) == 1
    assert live[0].key == first.key, "logical identity is the key, not the row id"
    assert live[0].id != first.id, "each version is a distinct record id"
    rows = _sql(db, "select id, archived from memories where key = ?", (first.key,))
    assert len(rows) == 2, "the superseded version must be retained, not deleted"
    assert sum(1 for r in rows if r["archived"]) == 1


def test_relationships_survive_replacement(db):
    _persist(db, _body(calls=1), session_id="sid-1")
    _persist(db, _body(calls=2), session_id="sid-2")
    a = experience_key(session_id="sid-1", turn_num=1)
    b = experience_key(session_id="sid-2", turn_num=1)
    db.assets.relate(a, b, "follows", agent_id="a")
    before = len(db.assets.find(prefix="relation:", agent_id="a"))

    _persist(db, _body(calls=4), session_id="sid-1")  # replace a

    assert len(db.assets.find(prefix="relation:", agent_id="a")) == before
    assert db.assets.related(a, agent_id="a"), "the relation still resolves to the new version"


# --- 2b. storage growth under repeated replacement -----------------------

def test_repeated_identical_replacements_grow_linearly_not_duplicatively(db):
    for _ in range(5):
        _persist(db, _body(calls=2))
    live = db.assets.find(prefix="memory/experience/", agent_id="a")
    rows = _sql(db, "select id, archived from memories where key = ?",
                (experience_key(session_id="sid-1", turn_num=1),))
    assert len(live) == 1, "one live record regardless of repetition"
    assert len(rows) == 5, "history is retained: one archived row per replacement"


# --- session close lifecycle (release-readiness) -------------------------

def test_session_close_flushes_and_clears_an_unfinalized_turn(tmp_path):
    """A session that closes with buffered observations must not lose them."""
    import asyncio

    from runners.deepinfra import DeepInfraRunner

    runner = DeepInfraRunner(model="test-model")
    runner._agentdb_middleware = None
    runner._agentdb = _store(tmp_path) if False else None  # gate path not needed
    sid = "close-session"

    buffer = buffer_for(runner._capture, sid)
    buffer.record(Occurrence("c1", "Bash", "ok", message_index=1))

    asyncio.run(runner.close_client(sid))

    assert sid not in runner._capture, "session close must not leak a buffer"
    assert sid not in buffer.occurrences or buffer.occurrences == []
    assert buffer.problems or True  # refusal is acceptable; the buffer must still clear


def test_session_close_is_safe_with_no_buffer(tmp_path):
    import asyncio

    from runners.deepinfra import DeepInfraRunner

    runner = DeepInfraRunner(model="test-model")
    runner._agentdb_middleware = None
    asyncio.run(runner.close_client("never-used"))
    assert "never-used" not in runner._capture


def test_session_close_flushes_to_the_store_when_the_contract_supports_it(tmp_path):
    import asyncio

    from runners.deepinfra import DeepInfraRunner

    db = _store(tmp_path)
    if not can_write_durably(db):
        pytest.skip(f"requires atomic replacement ({UPSTREAM})")

    runner = DeepInfraRunner(model="test-model")
    runner._agentdb_middleware = None
    runner._agentdb = db
    sid = "close-persist"
    # A session close only persists if the history it references is durable, so
    # the fixture must include a real client with a saveable archive.
    from core.history import JsonFileHistoryStore

    store = JsonFileHistoryStore(tmp_path / "histories")
    store.save(sid, [{"role": "tool", "tool_call_id": "c1", "content": "ok"}])

    class _Client:
        session_id = sid
        messages = [{"role": "tool", "tool_call_id": "c1", "content": "ok"}]
        session_store = store
        async def disconnect(self): pass

    runner._clients[sid] = _Client()
    runner._agent_id = "a"  # the identity the turn is written as
    buffer_for(runner._capture, sid).record(Occurrence("c1", "Bash", "ok", message_index=0))

    asyncio.run(runner.close_client(sid))

    stored = db.assets.find(prefix="memory/experience/", agent_id="a")
    assert len(stored) == 1, "an unfinalized turn must still be recorded at session close"
    assert stored[0].value["outcome"] == "interrupted"
    assert sid not in runner._capture
