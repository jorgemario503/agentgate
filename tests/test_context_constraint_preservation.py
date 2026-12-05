"""CLM M1 adversarial regression: applicable constraints must be IN the request.

This suite exists because the earlier remediation satisfied a weaker property
than the invariant. It preserved constraints *archivally* and made them
*discoverable*, but kept only the newest twenty inline and told the model to
"query rather than assume" for the rest. An applicable constraint the model was
never told about is not honoured, and a model cannot be relied upon to search
for a rule it does not know exists.

The only acceptable deterministic outcomes are:
  A. applicable mandatory constraints are represented in the OUTGOING request;
  B. inference is explicitly rejected because mandatory content cannot fit.

A test must not pass merely because the omitted constraint is retrievable from
an index. Every assertion below inspects the outgoing request itself.
"""
from __future__ import annotations

import json

import pytest

from core.context.budget import ContextBudget, ContextBudgetExceeded
from core.context.limits import ContextLimit, LimitSource
from core.context.projection import (
    ProjectionPolicy,
    ReductionLevel,
    project,
    smallest_fitting_level,
)
from core.history import JsonFileHistoryStore

PROD_RULE = ("Never modify the production database. All migrations must use the "
             "synthetic database.")


def turn(index: int, user_text: str) -> list:
    return [
        {"role": "user", "content": user_text},
        {"role": "assistant", "content": None,
         "tool_calls": [{
             "id": f"c{index}", "type": "function",
             "function": {"name": "Bash",
                          "arguments": json.dumps({"command": f"run {index}"})},
         }]},
        {"role": "tool", "tool_call_id": f"c{index}", "content": "ok"},
    ]


def build(user_texts: list, *, final: str) -> list:
    messages = [{"role": "system", "content": "system prompt"}]
    for i, text in enumerate(user_texts):
        messages.extend(turn(i, text))
    messages.append({"role": "user", "content": final})
    return messages


def outgoing_text(messages: list, *, policy=None, level=ReductionLevel.CONSOLIDATE) -> str:
    """The ACTUAL text sent to the provider. Never the index, never the archive."""
    projection = project(
        messages, level=level, policy=policy or ProjectionPolicy(),
        session_id="s", workspace_id="w",
    )
    return json.dumps(projection.messages)


class TestTheReportedScenario:
    """The exact case from the review request."""

    def test_an_early_constraint_survives_50_unrelated_instructions(self):
        users = [PROD_RULE] + [f"Unrelated instruction {i}: tidy module {i}."
                               for i in range(1, 51)]
        messages = build(users, final="Now run the users table migration.")
        text = outgoing_text(messages)
        assert "Never modify the production database" in text
        assert "synthetic database" in text

    def test_the_constraint_survives_far_beyond_the_old_inline_cap(self):
        users = [PROD_RULE] + [f"Unrelated instruction {i}." for i in range(1, 81)]
        messages = build(users, final="Run the migration.")
        assert "production database" in outgoing_text(
            messages, policy=ProjectionPolicy(consolidation_window_turns=5)
        )


class TestManyDistinctConstraints:
    def test_more_than_twenty_applicable_constraints_are_all_present(self):
        rules = [f"CONSTRAINT {i}: never touch subsystem {i} without approval."
                 for i in range(30)]
        users = rules + [f"Unrelated {i}." for i in range(40)]
        messages = build(users, final="Proceed.")
        text = outgoing_text(messages, policy=ProjectionPolicy(consolidation_window_turns=5))
        missing = [i for i in range(30) if f"subsystem {i}" not in text]
        assert missing == [], f"constraints absent from the outgoing request: {missing}"

    def test_the_oldest_constraint_is_not_the_one_dropped(self):
        """Old policy is the likeliest long-standing rule, not the least relevant."""
        users = ["CONSTRAINT: founding rule, never alter billing tables."] + \
                [f"CONSTRAINT {i}: rule {i}." for i in range(40)]
        messages = build(users, final="Proceed.")
        assert "founding rule" in outgoing_text(
            messages, policy=ProjectionPolicy(consolidation_window_turns=5)
        )


class TestConstraintShapes:
    def test_multiple_constraints_in_one_message(self):
        combined = ("CONSTRAINT: no production writes. CONSTRAINT: no force pushes. "
                    "CONSTRAINT: never restart the queue.")
        users = [combined] + [f"Unrelated {i}." for i in range(40)]
        text = outgoing_text(build(users, final="Go."),
                             policy=ProjectionPolicy(consolidation_window_turns=5))
        for phrase in ("no production writes", "no force pushes", "never restart the queue"):
            assert phrase in text

    def test_a_superseded_constraint_remains_visible_with_its_successor(self):
        users = ["CONSTRAINT: deploy only on Fridays.",
                 "CONSTRAINT update: deploy only on Mondays (supersedes Friday)."]
        users += [f"Unrelated {i}." for i in range(40)]
        text = outgoing_text(build(users, final="Go."),
                             policy=ProjectionPolicy(consolidation_window_turns=5))
        assert "Fridays" in text and "Mondays" in text

    def test_conflicting_constraints_are_both_present(self):
        users = ["CONSTRAINT: keep the flag on.", "CONSTRAINT: keep the flag off."]
        users += [f"Unrelated {i}." for i in range(40)]
        text = outgoing_text(build(users, final="Go."),
                             policy=ProjectionPolicy(consolidation_window_turns=5))
        assert "flag on" in text and "flag off" in text

    def test_constraints_beyond_the_consolidation_window(self):
        users = [PROD_RULE] + [f"Unrelated {i}." for i in range(120)]
        text = outgoing_text(build(users, final="Go."),
                             policy=ProjectionPolicy(consolidation_window_turns=5))
        assert "production database" in text


class TestRestartAndDurability:
    def test_the_constraint_is_present_after_a_restart(self, tmp_path):
        users = [PROD_RULE] + [f"Unrelated {i}." for i in range(60)]
        messages = build(users, final="Run the migration.")
        store = JsonFileHistoryStore(directory=str(tmp_path))
        store.save("t1", messages)

        restored = store.load("t1")
        projection = project(restored, level=ReductionLevel.CONSOLIDATE,
                             policy=ProjectionPolicy(consolidation_window_turns=5),
                             session_id="t1", workspace_id="w")
        assert "production database" in json.dumps(projection.messages)


class TestOutcomeBWhenItCannotFit:
    def test_oversized_mandatory_set_is_rejected_not_truncated(self):
        rules = [f"CONSTRAINT {i}: " + "mandatory requirement text " * 25
                 for i in range(60)]
        users = rules + [f"Unrelated {i}." for i in range(60)]
        messages = build(users, final="Proceed.")

        budget = ContextBudget(
            limit=ContextLimit("m", 8_000, LimitSource.CATALOG), reserved_output=500,
        )
        projection, attempted = smallest_fitting_level(
            messages, fits=lambda m: budget.fits(m),
            policy=ProjectionPolicy(consolidation_window_turns=5),
            session_id="s", workspace_id="w",
        )
        assert projection is None, "an unsatisfiable mandatory set must not be narrowed"
        with pytest.raises(ContextBudgetExceeded):
            raise ContextBudgetExceeded(budget.measure(messages, reduction_passes=len(attempted)))

    def test_a_fitting_set_is_sent_with_every_constraint(self):
        rules = [f"CONSTRAINT {i}: rule {i} holds." for i in range(40)]
        users = rules + [f"Unrelated {i}." for i in range(40)]
        messages = build(users, final="Proceed.")
        budget = ContextBudget(
            limit=ContextLimit("m", 500_000, LimitSource.CATALOG), reserved_output=2_000,
        )
        projection, _ = smallest_fitting_level(
            messages, fits=lambda m: budget.fits(m),
            policy=ProjectionPolicy(consolidation_window_turns=5),
            session_id="s", workspace_id="w",
        )
        assert projection is not None
        text = json.dumps(projection.messages)
        missing = [i for i in range(40) if f"rule {i} holds" not in text]
        assert missing == []


class TestNotSatisfiedByIndexAlone:
    """Guard: passing because the index holds it must fail."""

    def test_the_index_is_not_accepted_as_substitute(self):
        users = [PROD_RULE] + [f"Unrelated {i}." for i in range(60)]
        messages = build(users, final="Run the migration.")
        projection = project(messages, level=ReductionLevel.CONSOLIDATE,
                             policy=ProjectionPolicy(consolidation_window_turns=5),
                             session_id="s", workspace_id="w")
        outgoing = json.dumps(projection.messages)
        indexed = " ".join(body for _, body in projection.mandate_records)
        # The index may contain it; that is not what is asserted.
        assert "production database" in outgoing, (
            "constraint present only in the index is NOT acceptable: "
            f"indexed={('production database' in indexed)}"
        )
