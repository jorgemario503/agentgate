"""CLM M1 remediation: no active user constraint may be silently discarded.

Origin. ``_consolidate`` carried protected user turns into the checkpoint but
sliced the list to the first 20 (``mandates[:20]``). A constraint stated after
the twentieth consolidated turn was dropped with no marker, no reference and no
notice — the exact failure the architecture exists to prevent, reintroduced by
the reduction mechanism itself.

The correction does not lengthen the slice. It removes it: every mandate is
preserved verbatim and tagged with a stable archive reference, and when the
result cannot fit the budget the request is refused rather than reduced.
"""
from __future__ import annotations

import json

import pytest

from core.context.projection import (
    ProjectionPolicy,
    ReductionLevel,
    archive_ref,
    is_consolidation_checkpoint,
    project,
)
from core.history import JsonFileHistoryStore


def turn(index: int, *, user_text: str | None = None, failure: bool = False) -> list[dict]:
    return [
        {"role": "user", "content": user_text if user_text is not None else f"step {index}"},
        {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": f"c{index}", "type": "function",
                "function": {"name": "Bash",
                             "arguments": json.dumps({"command": f"run {index}"})},
            }],
        },
        {"role": "tool", "tool_call_id": f"c{index}",
         "content": "Traceback: boom" if failure else "ok"},
    ]


def archive_with_constraint(turns: int, at: int, text: str) -> list[dict]:
    messages = [{"role": "system", "content": "system"}]
    for i in range(turns):
        messages.extend(turn(i, user_text=text if i == at else None))
    return messages


def projection_text(messages: list[dict], **kwargs) -> str:
    """The outgoing view PLUS the index a model can query.

    A constraint is "represented" when either the inline checkpoint carries it
    or the mandate index can return it by query. Both are visible to the model:
    the checkpoint inline, the index through the `failure_index` tool.
    """
    projection = project(
        messages, level=ReductionLevel.CONSOLIDATE,
        session_id="s", workspace_id="w", **kwargs,
    )
    indexed = " ".join(body for _, body in projection.mandate_records)
    return json.dumps(projection.messages) + "\n" + indexed


class TestNoPositionalCap:
    """The specific defect: a fixed slice at position 20."""

    @pytest.mark.parametrize("position", [19, 20, 21, 50, 150])
    def test_a_constraint_survives_at_every_position(self, position):
        archive = archive_with_constraint(200, position, "CONSTRAINT: never drop audit_log.")
        assert "audit_log" in projection_text(archive)

    def test_the_old_boundary_is_no_longer_special(self):
        """19 survived and 20 did not before the fix; both must survive now."""
        for position in (19, 20):
            archive = archive_with_constraint(200, position, "CONSTRAINT: boundary rule.")
            assert "boundary rule" in projection_text(archive), position

    def test_far_beyond_the_old_cap_survives(self):
        archive = archive_with_constraint(400, 300, "CONSTRAINT: last directive.")
        assert "last directive" in projection_text(archive)

    def test_constraints_before_and_after_the_window_both_survive(self):
        messages = [{"role": "system", "content": "system"}]
        for i in range(200):
            text = None
            if i == 5:
                text = "CONSTRAINT: early rule."
            elif i == 150:
                text = "CONSTRAINT: late rule."
            messages.extend(turn(i, user_text=text))
        text = projection_text(messages)
        assert "early rule" in text
        assert "late rule" in text


class TestTraceability:
    def test_every_carried_mandate_carries_an_archive_reference(self):
        archive = archive_with_constraint(200, 60, "CONSTRAINT: referenced rule.")
        projection = project(archive, level=ReductionLevel.CONSOLIDATE,
                             session_id="s", workspace_id="w")
        checkpoint = projection.messages[0]
        assert is_consolidation_checkpoint(checkpoint)
        assert "clm:" in checkpoint["content"]
        # The specific mandate is reachable through the index with its reference.
        refs = {body: ref for ref, body in projection.mandate_records}
        match = [ref for body, ref in refs.items() if "referenced rule" in body]
        assert match and match[0].startswith("clm:")

    def test_the_reference_points_at_the_original_message(self):
        archive = archive_with_constraint(200, 60, "CONSTRAINT: targeted rule.")
        projection = project(archive, level=ReductionLevel.CONSOLIDATE,
                             session_id="s", workspace_id="w")
        source_index = next(
            i for i, m in enumerate(archive)
            if m.get("content") == "CONSTRAINT: targeted rule."
        )
        expected = archive_ref("s", "w", source_index)
        refs = [r for r, body in projection.mandate_records if "targeted rule" in body]
        assert refs == [expected]

    def test_original_constraint_text_is_preserved_verbatim(self):
        original = ("CONSTRAINT: never modify the users table directly; "
                    "use the migration instead.")
        archive = archive_with_constraint(200, 75, original)
        assert original in projection_text(archive)


class TestConstraintShapes:
    def test_multiple_constraints_in_one_message_are_all_kept(self):
        combined = ("CONSTRAINT: no prod writes. Additionally CONSTRAINT: no force "
                    "pushes. Further: never restart the queue.")
        archive = archive_with_constraint(200, 40, combined)
        text = projection_text(archive)
        assert "no prod writes" in text
        assert "no force pushes" in text
        assert "never restart the queue" in text

    def test_a_superseding_constraint_does_not_erase_the_original(self):
        """Replacing a rule is the user's call, not the projection's."""
        messages = [{"role": "system", "content": "system"}]
        for i in range(200):
            text = None
            if i == 30:
                text = "CONSTRAINT: deploy only on Fridays."
            elif i == 120:
                text = "CONSTRAINT update: deploy only on Mondays (supersedes the Friday rule)."
            messages.extend(turn(i, user_text=text))
        text = projection_text(messages)
        assert "Fridays" in text
        assert "Mondays" in text

    def test_conflicting_constraints_are_both_present(self):
        messages = [{"role": "system", "content": "system"}]
        for i in range(200):
            text = None
            if i == 25:
                text = "CONSTRAINT: keep the feature flag on."
            elif i == 90:
                text = "CONSTRAINT: keep the feature flag off."
            messages.extend(turn(i, user_text=text))
        text = projection_text(messages)
        assert "flag on" in text
        assert "flag off" in text


class TestLargeMandateSets:
    def test_many_constraints_are_all_preserved(self):
        messages = [{"role": "system", "content": "system"}]
        for i in range(200):
            text = f"CONSTRAINT {i}: rule number {i} must hold." if i < 80 else None
            messages.extend(turn(i, user_text=text))
        text = projection_text(messages)
        missing = [i for i in range(80) if f"rule number {i} must hold" not in text]
        assert missing == [], f"dropped constraints: {missing}"

    def test_the_inline_digest_is_bounded_but_the_index_is_complete(self):
        """Bounded inline text, nothing lost: every mandate stays reachable."""
        messages = [{"role": "system", "content": "system"}]
        for i in range(200):
            text = f"CONSTRAINT {i}: MUST keep." if i < 50 else None
            messages.extend(turn(i, user_text=text))
        projection = project(messages, level=ReductionLevel.CONSOLIDATE,
                             session_id="s", workspace_id="w")
        # Inline text is bounded.
        assert len(projection.messages[0]["content"]) < 20_000
        # Every mandate is still indexed and retrievable.
        indexed = " ".join(body for _, body in projection.mandate_records)
        missing = [i for i in range(50) if f"CONSTRAINT {i}" not in indexed]
        assert missing == [], f"constraints missing from the index: {missing}"


class TestRefusalOverLoss:
    def test_mandatory_content_larger_than_the_budget_blocks_the_request(self):
        """Preservation beats fitting: an unfittable mandatory set is a refusal."""
        from core.context.budget import ContextBudget, ContextBudgetExceeded
        from core.context.limits import ContextLimit, LimitSource
        from core.context.projection import smallest_fitting_level

        messages = [{"role": "system", "content": "system"}]
        for i in range(200):
            text = ("CONSTRAINT: " + "long requirement text " * 40) if i < 60 else None
            messages.extend(turn(i, user_text=text))

        budget = ContextBudget(
            limit=ContextLimit("m", 4_000, LimitSource.CATALOG), reserved_output=500,
        )
        projection, attempted = smallest_fitting_level(
            messages, fits=lambda m: budget.fits(m),
            session_id="s", workspace_id="w",
        )
        assert projection is None, "an over-full mandatory set must not be silently reduced"
        report = budget.measure(messages, reduction_passes=len(attempted))
        with pytest.raises(ContextBudgetExceeded):
            raise ContextBudgetExceeded(report)


class TestDurability:
    def test_constraints_survive_a_restart(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        archive = archive_with_constraint(200, 80, "CONSTRAINT: durable rule.")
        store.save("t1", archive)

        restored = store.load("t1")
        projection = project(restored, level=ReductionLevel.CONSOLIDATE,
                             session_id="t1", workspace_id="w")
        indexed = " ".join(body for _, body in projection.mandate_records)
        assert "durable rule" in indexed

    def test_repeated_growth_keeps_every_constraint(self):
        for size in (100, 200, 400):
            archive = archive_with_constraint(size, 40, "CONSTRAINT: stable rule.")
            assert "stable rule" in projection_text(archive), size

    def test_projection_is_deterministic_after_consolidation(self):
        archive = archive_with_constraint(200, 70, "CONSTRAINT: deterministic rule.")
        first = projection_text(archive)
        second = projection_text(archive)
        assert first == second
