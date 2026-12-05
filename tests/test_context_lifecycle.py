"""Deterministic context lifecycle: classification, eligibility, retirement.

Retention is the harness's responsibility, decided from message provenance and
execution boundaries — never from a model's judgement about what still matters.
"""
from __future__ import annotations

import json

import pytest

from core.context.projection import (
    CLASS_ACTIVE,
    CLASS_HISTORICAL,
    CLASS_PERSISTENT,
    classify_context,
    completed_execution_records,
    project,
    ReductionLevel,
    reset_prepared,
    retire_completed_requirements,
)


def turn(i, *, user=None):
    return [
        {"role": "user", "content": user or f"task {i}"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": f"c{i}", "type": "function",
                         "function": {"name": "Bash",
                                      "arguments": json.dumps({"command": "x" * 500})}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": "o" * 500},
    ]


def archive(turns=5):
    msgs = [{"role": "system", "content": "S"}]
    for i in range(turns):
        msgs.extend(turn(i))
    return msgs


class TestClassification:
    def test_system_and_user_messages_are_persistent(self):
        msgs = archive(4)
        classes = classify_context(msgs)
        assert classes[0] == CLASS_PERSISTENT
        for index, message in enumerate(msgs):
            if message.get("role") == "user":
                assert classes[index] == CLASS_PERSISTENT

    def test_the_newest_turn_is_active(self):
        msgs = archive(4)
        classes = classify_context(msgs)
        assert classes[len(msgs) - 1] == CLASS_ACTIVE

    def test_completed_records_in_older_turns_are_historical(self):
        msgs = archive(4)
        classes = classify_context(msgs)
        assert classes[2] == CLASS_HISTORICAL

    def test_an_unresolved_call_is_not_treated_as_completed(self):
        msgs = archive(3)
        msgs.append({"role": "assistant", "content": None,
                     "tool_calls": [{"id": "never", "type": "function",
                                     "function": {"name": "Bash", "arguments": "{}"}}]})
        msgs.extend(turn(99))
        classes = classify_context(msgs)
        unresolved_index = len(msgs) - 4
        assert classes[unresolved_index] == CLASS_ACTIVE


class TestEligibility:
    def test_completed_records_are_eligible(self):
        msgs = archive(4)
        eligible = completed_execution_records(msgs)
        assert eligible, "completed tool records must be eligible for consolidation"

    def test_the_newest_turn_is_never_eligible(self):
        msgs = archive(4)
        eligible = completed_execution_records(msgs)
        newest = set(range(len(msgs) - 3, len(msgs)))
        assert not (eligible & newest)

    def test_an_unanswered_call_is_not_eligible(self):
        msgs = [{"role": "system", "content": "S"},
                {"role": "user", "content": "a"},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": "gone", "type": "function",
                                 "function": {"name": "Bash", "arguments": "{}"}}]},
                {"role": "user", "content": "b"}]
        assert 2 not in completed_execution_records(msgs)


class TestRetirementNeedsMetadata:
    def test_no_metadata_retires_nothing(self):
        msgs = archive(5)
        assert retire_completed_requirements(msgs) == set()
        assert retire_completed_requirements(msgs, None) == set()
        assert retire_completed_requirements(msgs, set()) == set()

    def test_a_closed_task_retires_its_requirement(self):
        msgs = [{"role": "user", "content": "rule", "task_id": "t1"},
                {"role": "user", "content": "unclassified"}]
        assert retire_completed_requirements(msgs, {"t1"}) == {0}

    def test_an_unclassified_message_is_never_retired(self):
        msgs = [{"role": "user", "content": "standing instruction"}]
        assert retire_completed_requirements(msgs, {"t1"}) == set()

    def test_unclassified_user_text_survives_reduction(self):
        msgs = [{"role": "system", "content": "S"},
                {"role": "user", "content": "CONSTRAINT: never touch prod."}]
        for i in range(120):
            msgs.extend(turn(i))
        msgs.append({"role": "user", "content": "go"})
        reset_prepared()
        out = json.dumps(project(msgs, level=ReductionLevel.CONSOLIDATE,
                                 session_id="s", workspace_id="w").messages)
        assert "never touch prod" in out


class TestLifecycleDoesNotChangeProjection:
    def test_classification_does_not_alter_projection_output(self):
        """The lifecycle is advisory state; projection output is unchanged."""
        msgs = archive(60)
        reset_prepared()
        before = json.dumps(project(msgs, level=ReductionLevel.CONSOLIDATE,
                                    session_id="s", workspace_id="w").messages)
        classify_context(msgs)
        completed_execution_records(msgs)
        reset_prepared()
        after = json.dumps(project(msgs, level=ReductionLevel.CONSOLIDATE,
                                   session_id="s", workspace_id="w").messages)
        assert before == after
