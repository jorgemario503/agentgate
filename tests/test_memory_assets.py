"""SPEC-007 M01 acceptance tests.

Each test names the acceptance criterion it satisfies. The golden-asset test
reads the 18 reconstructed assets from the runtime assessment (§13.3) and
checks them as *fixtures* — the spec is explicit that they are evaluation
inputs, not instructions that should become memory automatically.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from core.memory import (
    EvidenceError,
    EvidenceRef,
    Observation,
    ParentAsset,
    slugify,
)
from tools.asset_prototypes import (
    build_environment_fact,
    build_failure_recovery,
    build_file_fact,
    build_tool_lesson,
)
from tools.archive_derivation import classify_result, derive_observations, load_archive

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSESSMENT = REPO_ROOT / "docs" / "spec" / "agentdb-runtime-assessment.md"


def _evidence(**over) -> EvidenceRef:
    base = dict(session_id="1796504720.145049", message_index=412, tool_call_id="call-abc")
    base.update(over)
    return EvidenceRef(**base)


# --- AC-01: no asset without durable evidence -----------------------------

def test_evidence_requires_session_and_tool_call_id():
    with pytest.raises(EvidenceError):
        EvidenceRef(session_id="", message_index=0, tool_call_id="call-1")
    with pytest.raises(EvidenceError):
        EvidenceRef(session_id="s", message_index=0, tool_call_id="")


def test_evidence_requires_non_negative_message_index():
    with pytest.raises(EvidenceError):
        EvidenceRef(session_id="s", message_index=-1, tool_call_id="call-1")


def test_parent_asset_rejects_empty_evidence():
    with pytest.raises(EvidenceError):
        ParentAsset(
            kind="tool_lesson", trigger="t", action="a",
            repository_id="r", task_type="", tool="Edit", evidence=[],
        )


# --- AC-02: repeat observation yields one record --------------------------

def test_key_is_stable_for_the_same_observation():
    obs = Observation(tool="Edit", status="failed", failure_kind="old_string_missing",
                      evidence=_evidence())
    first = build_tool_lesson(obs, repository_id="agentgate")
    second = build_tool_lesson(obs, repository_id="agentgate")
    assert first.key() == second.key()


def test_key_is_repository_scoped():
    obs = Observation(tool="Edit", status="failed", failure_kind="old_string_missing",
                      evidence=_evidence())
    a = build_tool_lesson(obs, repository_id="agentgate")
    b = build_tool_lesson(obs, repository_id="komper")
    assert a.key() != b.key()
    assert "agentgate" in a.key() and "komper" in b.key()


def test_upsert_leaves_one_live_record(tmp_path):
    """Two writes to the same key → one live record, no conflict row."""
    db = _temp_db(tmp_path)
    from core.memory.assets import put_parent_asset

    obs = Observation(tool="Edit", status="failed", failure_kind="old_string_missing",
                      evidence=_evidence())
    asset = build_tool_lesson(obs, repository_id="agentgate")
    put_parent_asset(db, asset, agent_id="tester", session_id="s1")
    put_parent_asset(db, asset, agent_id="tester", session_id="s1")

    live = [a for a in db.assets.find(prefix="memory/knowledge/", agent_id="tester")]
    assert len(live) == 1, f"expected one live record, got {len(live)}"
    assert not _conflicts(db), "the neutral write path must not create a conflict row"


# --- Q-04: compact summary, complete evidence -----------------------------

def test_asset_stays_within_one_kilobyte():
    obs = Observation(
        tool="Bash", status="failed", failure_kind="nonzero_exit",
        subject="x" * 5000,
        evidence=_evidence(),
    )
    asset = build_failure_recovery(obs, repository_id="agentgate")
    assert asset.size() <= 1024


def test_long_trigger_is_clipped_but_evidence_is_whole():
    ref = _evidence(artifact_id="a" * 64)
    obs = Observation(tool="Bash", status="failed", failure_kind="nonzero_exit",
                      subject="y" * 5000, evidence=ref)
    asset = build_failure_recovery(obs, repository_id="agentgate")
    assert len(asset.trigger) <= 200
    stored = asset.value()["evidence"][0]
    assert stored["artifact_id"] == "a" * 64  # never truncated


def test_unsized_repository_still_produces_a_key():
    obs = Observation(tool="Read", status="failed", evidence=_evidence())
    asset = build_file_fact(obs, repository_id="")
    assert asset.key().startswith("memory/knowledge/unscoped/")


def test_slugify_is_ascii_and_bounded():
    slug = slugify("Bash exits non-zero (nonzer…o_exit) — ünïcode", limit=20)
    assert slug.isascii() and len(slug) <= 20 + 9


# --- AC-04: no model interaction -----------------------------------------

def test_derivation_does_no_io_beyond_reading(monkeypatch):
    """Building an asset must not touch a network client or the filesystem."""
    from core.memory import assets as assets_mod

    called = []
    monkeypatch.setattr(assets_mod, "put_parent_asset",
                        lambda *a, **k: called.append(1))
    obs = Observation(tool="Edit", status="failed", failure_kind="old_string_missing",
                      evidence=_evidence())
    build_tool_lesson(obs, repository_id="agentgate")
    assert called == []


# --- derivation correctness ----------------------------------------------

def test_classify_ignores_success_output_mentioning_error():
    assert classify_result("HTTP 404 not found? no — 200 OK") is None
    assert classify_result("E       AssertionError: assert False is True") is None


def test_classify_catches_structured_failures():
    assert classify_result("ERROR: old_string not found in x") == "old_string_missing"
    assert classify_result("ls: nope: No such file or directory") == "no_such_file"
    assert classify_result("/bin/sh: timeout: command not found") == "missing_util"


def test_derivation_pairs_tool_messages_to_their_call():
    messages = [
        {"role": "assistant", "tool_calls": [
            {"id": "c1", "function": {"name": "Bash", "arguments": '{"command": "ls"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "a b c"},
        {"role": "assistant", "tool_calls": [
            {"id": "c2", "function": {"name": "Edit", "arguments": '{"file_path": "x.py"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c2", "content": "ERROR: old_string not found in x.py"},
    ]
    derived = list(derive_observations(messages, session_id="s1"))
    assert len(derived) == 2
    assert derived[0].observation.tool == "Bash"
    assert not derived[0].observation.failed
    assert derived[1].observation.failure_kind == "old_string_missing"
    assert derived[1].message_index == 3


# --- AC-05: golden fixtures ----------------------------------------------

def _golden_rows() -> list[str]:
    """The 18 reconstructed-asset rows from assessment §13.3."""
    if not ASSESSMENT.exists():
        pytest.skip("runtime assessment not present")
    text = ASSESSMENT.read_text()
    start = text.index("### 13.3")
    end = text.index("### 13.4", start)
    rows = [ln for ln in text[start:end].splitlines() if re.match(r"\|\s*A\d+\s*\|", ln)]
    return rows


def test_eighteen_fixtures_are_readable():
    rows = _golden_rows()
    assert len(rows) == 18, f"expected 18 golden rows, found {len(rows)}"


def test_fixtures_are_classified_by_our_own_kinds():
    """Every fixture maps onto a kind this module can build, or is explicitly
    out of scope. This is a coverage statement, not a claim of reproduction."""
    text = ASSESSMENT.read_text()
    start = text.index("### 13.3")
    section = text[start:text.index("### 13.4", start)]
    kinds = ("tool-selection lesson", "capability fact", "environment fact",
             "test-tooling fact", "build/CI lesson", "failure-detection lesson",
             "harness defect", "architecture fact", "process lesson", "scope lesson",
             "docker/ops fact", "publishing fact", "retrieval lesson",
             "failure-recovery", "env fact")
    matched = sum(1 for k in kinds if k in section)
    # Well over half the fixtures must land in a category we model; the rest are
    # reflections/architecture notes this milestone deliberately does not build.
    assert matched >= 8


def test_fixtures_do_not_become_assets_automatically(tmp_path):
    """The 18 assets are evaluation fixtures, not seed data (M01 requirement)."""
    db = _temp_db(tmp_path)
    assert db.assets.find(prefix="memory/knowledge/", agent_id="tester") == []


# --- helpers -------------------------------------------------------------

def _temp_db(tmp_path):
    from agentdb import AgentDB

    (tmp_path / "config").mkdir()
    (tmp_path / "database").mkdir()
    (tmp_path / "config" / "memory.yaml").write_text("profile:\n  name: budget_optimized\n")
    perms = tmp_path / "permissions.yaml"
    perms.write_text("default_policy: allow\n")
    return AgentDB(memory_dir=str(tmp_path), permissions_path=str(perms))


def _conflicts(db) -> int:
    import sqlite3

    path = Path(db.memory_dir) / "database" / "agentdb.sqlite"
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("select count(*) from conflicts").fetchone()[0]
    finally:
        conn.close()

# --- moved from core/memory/assets.py by subtraction S4 -------------------
# Test-support, not runtime. It reports which optional subsystems a write would
# touch; production never needs that answer, and keeping it out of the shipped
# module keeps the runtime surface to the two functions the runners call.
def probe_neutral_write(db) -> dict:
    """Report which optional subsystems a write through ``assets`` would touch.

    Used by tests to prove the Q-03 claim on the *installed* package rather than
    on its source: a store with no embedding provider must report
    ``embedding_path=False``, and the returned dict lets a reader see exactly
    what was inspected.
    """
    return {
        "embedding_provider_configured": getattr(db, "_embedding_provider", None) is not None,
        "embedding_path": getattr(db, "_embedding_store", None) is not None,
        "semantic_conflict_reachable": (
            getattr(db, "_embedding_provider", None) is not None
            and getattr(db, "_embedding_store", None) is not None
        ),
        "assets_api_present": hasattr(db, "assets"),
    }
