"""AgentGate integration for the neutral asset API.

Demonstrates that AgentGate *can* use the mechanism-only surface without any
change to production behaviour. Nothing here is wired into the runners: the
existing AgentDB integration (``prepare_turn_async``, ranking, consolidation)
stays exactly as it is. These tests show the new path is usable and compatible
alongside it.

If this file is deleted, AgentGate's behaviour is unchanged. That is the point.
"""
from __future__ import annotations

import datetime

import pytest

pytest.importorskip("agentdb")

from agentdb import AgentDB
from agentdb.governance.permission_router import PermissionDenied


@pytest.fixture
def db(tmp_path) -> AgentDB:
    return AgentDB(memory_dir=tmp_path)


def _past() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)


class TestAgentGateCanUseNeutralAssets:
    def test_a_session_asset_round_trips(self, db):
        db.assets.put(
            "memory/working/task-42",
            {"objective": "migrate users table"},
            agent_id="slack_assistant",
            type="working_note",
            metadata={"workspace_id": "/ws/42", "session_id": "t42"},
        )
        asset = db.assets.get("memory/working/task-42", agent_id="slack_assistant")
        assert asset.value["objective"] == "migrate users table"
        assert asset.type == "working_note"
        assert asset.metadata["workspace_id"] == "/ws/42"

    def test_assets_can_be_listed_by_prefix_without_ranking(self, db):
        for i in range(3):
            db.assets.put(f"memory/working/item-{i}", i,
                          agent_id="slack_assistant", type="working_note")
        db.assets.put("memory/org/policy", "x", agent_id="slack_assistant")

        working = db.assets.find(agent_id="slack_assistant",
                                 prefix="memory/working/")
        assert [a.key for a in working] == [
            "memory/working/item-0", "memory/working/item-1", "memory/working/item-2",
        ]

    def test_expired_working_notes_are_visible_until_explicitly_archived(self, db):
        db.assets.put("memory/working/stale", 1, agent_id="slack_assistant",
                      expires_at=_past())
        assert db.assets.get("memory/working/stale",
                             agent_id="slack_assistant").expired is True
        db.assets.expire("memory/working/stale", agent_id="slack_assistant")
        assert db.assets.get("memory/working/stale", agent_id="slack_assistant") is None

    def test_explicit_relation_between_assets(self, db):
        db.assets.put("memory/working/milestone", {"id": "M1"},
                      agent_id="slack_assistant", type="working_note")
        db.assets.put("memory/org/spec", {"id": "SPEC-1"},
                      agent_id="slack_assistant", type="reference")
        db.assets.relate("memory/working/milestone", "memory/org/spec",
                         "governed_by", agent_id="slack_assistant")
        related = db.assets.related("memory/working/milestone",
                                    agent_id="slack_assistant")
        assert [a.key for a in related] == ["memory/org/spec"]


class TestGovernanceStillApplies:
    def test_agentgate_permission_policy_is_enforced_on_the_neutral_path(self, tmp_path):
        """The neutral API cannot be used to bypass AgentGate's own policy."""
        policy = tmp_path / "permissions.yaml"
        policy.write_text(
            "default_policy: deny\n"
            "agents:\n"
            "  slack_assistant:\n"
            "    can_read: ['memory/working/*']\n"
            "    can_write: ['memory/working/*']\n"
        )
        db = AgentDB(memory_dir=tmp_path / "db", permissions_path=policy)

        db.assets.put("memory/working/ok", 1, agent_id="slack_assistant")
        assert db.assets.get("memory/working/ok", agent_id="slack_assistant") is not None

        # Writing outside the permitted scope is refused.
        with pytest.raises(PermissionDenied):
            db.assets.put("config/human/locked", 1, agent_id="slack_assistant")


class TestLegacyPathIsUntouched:
    def test_the_rich_api_still_exists_and_ranks(self, db):
        db.write("memory/working/a", {"text": "deploy the service"},
                 origin="agent_inferred", agent_id="slack_assistant")
        result = db.retrieve("deploy", agent_id="slack_assistant")
        assert result is not None

    def test_both_paths_coexist_on_one_store(self, db):
        db.write("memory/working/legacy", 1, origin="agent_inferred",
                 agent_id="slack_assistant")
        db.assets.put("memory/working/neutral", 2, agent_id="slack_assistant")
        keys = {a.key for a in db.assets.find(agent_id="slack_assistant")}
        assert {"memory/working/legacy", "memory/working/neutral"} <= keys
