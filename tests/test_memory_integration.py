"""SPEC-007 M02 integration tests — live boundaries, isolation, real store.

Separate from ``test_memory_observation.py`` on purpose: those are unit-level
record assertions; these drive the *integration* gaps the owner listed, and the
last group exercises a real temporary agentdb store behind a replace-capable
shim so persistence, idempotency and restart are tested before the upstream
contract exists.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from core.memory.observe import (
    MAX_TURN_RECORD_BYTES,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    CaptureBuffer,
    Occurrence,
    buffer_for,
    can_write_durably,
    flush_turn_experience,
    observe_tool_call,
    experience_key,
    experience_size,
    persist_turn_experience,
    resolve_scope_metadata,
    write_policy,
)


# --- live observation boundaries ----------------------------------------

@pytest.mark.parametrize("status,executed", [
    ("ok", True),          # success
    ("failed", True),      # handler ran and failed
    ("failed", False),     # denied by permission
    ("failed", False),     # invalid / refused before the handler
    ("skipped", False),    # loop stopped before this call
])
def test_each_boundary_is_observable(status, executed):
    buf = CaptureBuffer(session_id="live")
    buf.record(Occurrence("c1", "Bash", status, executed=executed, message_index=7))
    body = buf.take_turn(turn_num=1)
    assert body["calls"] == 1
    assert body["by_status"] == {status: 1}
    rec = body["evidence"][0]
    assert rec["message_index"] == 7 and rec["tool_call_id"]


def test_cancelled_turn_is_interrupted_not_success():
    buf = CaptureBuffer(session_id="live")
    buf.record(Occurrence("c1", "Bash", "ok", message_index=1))
    body = buf.take_turn(turn_num=1, outcome=STATUS_INTERRUPTED)
    assert body["outcome"] == STATUS_INTERRUPTED
    assert body["outcome"] != STATUS_COMPLETED
    assert body["by_status"] == {"ok": 1}


def test_file_and_skill_activity_are_observable():
    buf = CaptureBuffer(session_id="live")
    buf.record(Occurrence("c1", "Read", "ok", message_index=1,
                          outcome={"path": "/w/a.py"}))
    buf.record(Occurrence("c2", "Write", "ok", message_index=2,
                          outcome={"path": "/w/b.py", "bytes_written": 9}))
    buf.record(Occurrence("c3", "Edit", "failed", message_index=3,
                          outcome={"path": "/w/c.py"}))
    buf.record(Occurrence("c4", "skill_read", "ok", message_index=4,
                          outcome={"skill": "milestone-implement"}))
    body = buf.take_turn(turn_num=1)
    assert body["files"]["read"] == ["/w/a.py"]
    assert body["files"]["written"] == [{"path": "/w/b.py", "bytes": 9}]
    assert "edited" not in body["files"]          # a failed edit is not a fact
    assert body["skills"] == {"milestone-implement": "ok"}


# --- buffer isolation and cleanup ---------------------------------------

def test_buffers_are_isolated_per_session():
    store: dict = {}
    a = buffer_for(store, "session-a")
    b = buffer_for(store, "session-b")
    a.record(Occurrence("c1", "Bash", "ok", message_index=1))
    assert len(a.occurrences) == 1 and len(b.occurrences) == 0
    assert buffer_for(store, "session-a") is a


def test_take_turn_clears_only_this_turn():
    buf = CaptureBuffer(session_id="s")
    buf.record(Occurrence("c1", "Bash", "ok", message_index=1))
    first = buf.take_turn(turn_num=1)
    buf.record(Occurrence("c2", "Bash", "ok", message_index=2))
    second = buf.take_turn(turn_num=2)
    assert first["calls"] == 1 and second["calls"] == 1
    assert second["evidence"][0]["tool_call_id"] == "c2"
    assert buf.occurrences == []


def test_successive_turns_do_not_accumulate():
    buf = CaptureBuffer(session_id="s")
    sizes = []
    for turn in range(1, 6):
        for i in range(10):
            buf.record(Occurrence(f"c{turn}-{i}", "Bash", "ok", message_index=turn * 10 + i))
        sizes.append(buf.take_turn(turn_num=turn)["calls"])
    assert sizes == [10] * 5


def test_concurrent_sessions_do_not_interleave():
    store: dict = {}
    import threading

    def work(sid: str):
        for i in range(25):
            buffer_for(store, sid).record(Occurrence(f"{sid}-{i}", "Bash", "ok", message_index=i))

    threads = [threading.Thread(target=work, args=(f"s{n}",)) for n in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    bodies = {sid: buffer_for(store, sid).take_turn(turn_num=1) for sid in store}
    for sid, body in bodies.items():
        assert body["calls"] == 25
        assert all(r["tool_call_id"].startswith(sid) for r in body["evidence"])


# --- scope metadata ------------------------------------------------------

def test_repository_metadata_comes_from_authoritative_context():
    repo = Path(__file__).resolve().parents[1]
    scope = resolve_scope_metadata(workspace_path=str(repo))
    assert scope["repository_id"] == repo.name
    assert scope["environment"] == "local"  # AgentGate is single-deployment


def test_unresolvable_scope_is_unknown_not_guessed():
    assert resolve_scope_metadata(workspace_path="/tmp")["repository_id"] == "unknown"
    assert resolve_scope_metadata(workspace_path="")["repository_id"] == "unknown"


def test_environment_is_used_when_supplied():
    assert resolve_scope_metadata(workspace_path="", environment="staging")["environment"] == "staging"


def test_environment_falls_back_to_the_local_default():
    from core.memory.observe import DEFAULT_ENVIRONMENT

    assert resolve_scope_metadata(workspace_path="")["environment"] == DEFAULT_ENVIRONMENT


# --- real temporary store, behind a replace-capable shim -----------------
#
# The upstream atomic-replace contract does not exist yet (Q-09: a dedicated
# AgentDB agent owns it). These tests therefore exercise the *host* persistence
# logic against a real agentdb store whose ``write`` accepts ``replace=`` and
# performs archive-then-insert in one transaction — the exact shape SPEC-007 §A3
# proposes. They validate our side of the contract without pretending the
# installed package already satisfies it.


class _ReplaceCapableDB:
    """A real AgentDB with the proposed ``replace`` contract layered on top."""

    def __init__(self, tmp_path: Path):
        from agentdb import AgentDB

        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "database").mkdir(exist_ok=True)
        (tmp_path / "config" / "memory.yaml").write_text("profile:\n  name: budget_optimized\n")
        (tmp_path / "permissions.yaml").write_text("default_policy: allow\n")
        self._db = AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))
        self.memory_dir = str(tmp_path)
        self.assets = _ReplacingAssets(self._db)

    def write(self, replace: bool = False, **kwargs):
        # The proposed contract: `replace` is accepted here and honoured by the
        # assets shim below, so write_policy() sees a replace-capable store.
        return self._db.write(**kwargs)


class _ReplacingAssets:
    def __init__(self, db):
        self._db = db

    def put(self, key, value, *, agent_id, type="asset", session_id=None,
            metadata=None, replace=False):
        # Delegate: `replace` is a first-class contract from agentdb 0.11.0.
        # The shim previously archived-then-inserted by hand, which is the very
        # host-side workaround S3 removed; keeping it here would re-test the
        # workaround instead of the contract.
        return self._db.assets.put(
            key, value, agent_id=agent_id, type=type,
            session_id=session_id, metadata=metadata, replace=replace,
        )

    def find(self, **kw):
        return self._db.assets.find(**kw)


@pytest.fixture
def durable_db(tmp_path):
    db = _ReplaceCapableDB(tmp_path)
    assert can_write_durably(db) is True, "shim must expose replace="
    return db


def _body(n: int = 3, turn: int = 1) -> dict:
    buf = CaptureBuffer(session_id="sid-1")
    for i in range(n):
        buf.record(Occurrence(f"c{i}", "Bash", "ok", message_index=i))
    return buf.take_turn(turn_num=turn)


def test_real_store_persists_a_turn_experience(durable_db):
    body = _body()
    stored = persist_turn_experience(durable_db, body, session_id="sid-1", agent_id="t")
    assert stored is not None
    found = durable_db.assets.find(prefix="memory/experience/", agent_id="t")
    assert len(found) == 1 and found[0].value["occurrence_count"] == 3


def test_idempotent_rewrite_leaves_one_live_record(durable_db):
    body = _body()
    persist_turn_experience(durable_db, body, session_id="sid-1", agent_id="t")
    persist_turn_experience(durable_db, body, session_id="sid-1", agent_id="t")
    live = durable_db.assets.find(prefix="memory/experience/", agent_id="t")
    assert len(live) == 1, f"expected one live record, got {len(live)}"


def test_persisted_record_survives_a_restart(tmp_path, durable_db):
    persist_turn_experience(durable_db, _body(), session_id="sid-1", agent_id="t")
    key = experience_key(session_id="sid-1", turn_num=1)

    from agentdb import AgentDB

    reopened = AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))
    found = [a for a in reopened.assets.find(prefix="memory/experience/", agent_id="t") if a.key == key]
    assert len(found) == 1
    assert found[0].value["session_ref"] == "sid-1"
    assert found[0].value["occurrence_count"] == 3


def test_interrupted_turn_persists_with_its_own_outcome(durable_db):
    buf = CaptureBuffer(session_id="sid-1")
    buf.record(Occurrence("c1", "Bash", "ok", message_index=1))
    body = buf.take_turn(turn_num=2, outcome=STATUS_INTERRUPTED)
    persist_turn_experience(durable_db, body, session_id="sid-1", agent_id="t")
    stored = durable_db.assets.find(prefix="memory/experience/", agent_id="t")[0]
    assert stored.value["outcome"] == STATUS_INTERRUPTED


class _AppendContractDB:
    """An AgentDB whose ``write`` has no ``replace`` — the pre-`bbeca8a` contract.

    Deliberately *not* a mock of the store: it is a real ``AgentDB`` with only
    the one capability difference that matters to the gate, so the "unsupported"
    branch is exercised by the same code paths as production.
    """

    def __init__(self, db):
        self.__dict__["_db"] = db
        self.assets = db.assets

    def write(self, key=None, value=None, **kw):  # no `replace` parameter
        return self._db.write(key=key, value=value, **kw)

    def __getattr__(self, name):
        return getattr(self._db, name)


class _ReplaceContractDB:
    """The supported contract, as shipped from agentdb `bbeca8a`."""

    def __init__(self, db):
        self.__dict__["_db"] = db
        self.assets = db.assets

    @property
    def write(self):
        return self._db.write


def _scratch_db(tmp_path):
    from agentdb import AgentDB

    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "database").mkdir(exist_ok=True)
    (tmp_path / "config" / "memory.yaml").write_text("profile:\n  name: budget_optimized\n")
    (tmp_path / "permissions.yaml").write_text("default_policy: allow\n")
    return AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))


def test_gate_refuses_when_the_contract_is_unsupported(tmp_path):
    """Pre-`bbeca8a`: no atomic replace. The writer must refuse, not append.

    This is the half that protects the store from duplicate live rows; it must
    keep holding even after the supported contract ships.
    """
    db = _AppendContractDB(_scratch_db(tmp_path))
    assert write_policy(db) == "append"
    assert can_write_durably(db) is False

    buf = CaptureBuffer(session_id="s")
    buf.record(Occurrence("c1", "Bash", "ok", message_index=1))
    body = buf.take_turn(turn_num=1)
    assert persist_turn_experience(db, body, session_id="s", agent_id="t", buffer=buf) is None
    assert any("atomic replace" in p for p in buf.problems)
    # Nothing may have been appended as a fallback.
    assert db.assets.find(prefix="memory/experience/", agent_id="t") == []


def test_gate_permits_when_the_contract_is_supported(tmp_path):
    """From `bbeca8a`: atomic replace exists, so the write is permitted."""
    db = _ReplaceContractDB(_scratch_db(tmp_path))
    assert write_policy(db) == "replace"
    assert can_write_durably(db) is True

    buf = CaptureBuffer(session_id="s")
    buf.record(Occurrence("c1", "Bash", "ok", message_index=1))
    body = buf.take_turn(turn_num=1)
    stored = persist_turn_experience(db, body, session_id="s", agent_id="t", buffer=buf)
    assert stored is not None
    assert not [p for p in buf.problems if "atomic replace" in p]


def test_gate_matches_whichever_contract_is_actually_installed(tmp_path):
    """The gate must report the installed package's real capability.

    This test adapts to the environment instead of asserting one answer, so it
    stays meaningful on both sides of the upgrade.
    """
    db = _scratch_db(tmp_path)
    policy = write_policy(db)
    assert policy in {"append", "replace"}
    assert can_write_durably(db) is (policy == "replace")


def test_historical_replay_is_not_a_live_result():
    """Replay measurements must stay distinguishable from live observation."""
    from tools.archive_derivation import load_archive
    import glob

    archives = sorted(glob.glob(str(Path(__file__).resolve().parents[1] /
                                  "agent-sessions/*/deepinfra_history/*.json")))
    if not archives:
        pytest.skip("no archived session history available (CI checkout has none)")
    path = archives[0]
    assert load_archive(path), "fixture archive must be readable"
    # Archive-derived observations are tagged inferred; live ones are not.
    from tools.archive_derivation import derive_observations

    first = next(iter(derive_observations(load_archive(path), session_id="s")))
    assert first.inferred is True
    live = CaptureBuffer(session_id="s")
    live.record(Occurrence("c", "Bash", "ok", message_index=0))
    assert live.take_turn(turn_num=1)["inferred"] is False


# --- buffer cleanup on every terminal path (owner requirement) -----------

class _AppendOnly:
    """A store whose write has no replace= — the production gate stays closed."""
    def write(self, key=None, value=None, **kw): pass


def _drain(store, db, task_type="task_complete", persist_history=None):
    return flush_turn_experience(
        store, "s",
        turn_num=1, task_outcome_type=task_type, db=db, agent_id="a",
        persist_history=persist_history,
    )


def test_buffer_cleared_when_persistence_disabled():
    store: dict = {}
    observe_tool_call(store, "s", tool_call_id="c1", tool="Bash", status="ok", message_index=1)
    report = _drain(store, _AppendOnly())
    assert report["cleared"] is True
    assert report["persisted"] is False
    assert report["reason"] == "write_gate_closed"
    assert "s" not in store, "a closed gate must not leak one buffer per session"


@pytest.mark.parametrize("task_type", ["task_complete", "task_failed", "task_cancelled"])
def test_buffer_cleared_on_every_terminal_outcome(task_type):
    store: dict = {}
    observe_tool_call(store, "s", tool_call_id="c1", tool="Bash", status="ok", message_index=1)
    _drain(store, _AppendOnly(), task_type=task_type)
    assert "s" not in store


def test_buffer_cleared_when_history_flush_fails():
    store: dict = {}
    observe_tool_call(store, "s", tool_call_id="c1", tool="Bash", status="ok", message_index=1)
    report = _drain(store, _AppendOnly(), persist_history=lambda: False)
    assert report["cleared"] is True and report["reason"] == "history_not_durable"
    assert "s" not in store


def test_buffer_cleared_when_history_flush_raises():
    def boom() -> bool:
        raise RuntimeError("disk gone")

    store: dict = {}
    observe_tool_call(store, "s", tool_call_id="c1", tool="Bash", status="ok", message_index=1)
    report = _drain(store, _AppendOnly(), persist_history=boom)
    assert report["cleared"] is True and "s" not in store


def test_empty_buffer_is_cleared_without_a_write():
    store: dict = {}
    report = _drain(store, _AppendOnly())
    assert report["reason"] == "no_buffer" and "s" not in store
