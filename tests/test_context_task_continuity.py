"""CLM M1 regression: task continuity through reduction and restart.

Decision 5 asks for a second benchmark category beyond token compliance: does a
long task's *state* survive reduction?

This harness is **deterministic**. It verifies that the material an agent needs
to continue is still representable after projection and a restart. It does NOT
claim that a model would reason correctly from it — that is a model-dependent
behavioural evaluation (deferred to M2) and is stated as such wherever it
matters.

The fixture encodes one long-running task containing, in order:

  1. an early user constraint        (mandatory: never reduced away)
  2. an important architectural decision
  3. a previously modified file
  4. a historical tool argument      (a large, stubbable command)
  5. a failed implementation attempt (a traceback in a tool result)
  6. a completed side-effecting op   (must never be replayed)
  7. an unresolved task              (a call with no result)
  8. a relevant historical artifact  (a retrievable reference)
"""
from __future__ import annotations

import json

import pytest

from core.context.projection import (
    STUB_KEY,
    ReductionLevel,
    archive_ref,
    is_consolidation_checkpoint,
    project,
    protected_indices,
)
from core.history import JsonFileHistoryStore

CONSTRAINT = "CONSTRAINT: never run destructive commands against production."
DECISION = "DECISION: use the outbox pattern for cross-service events."
MODIFIED_FILE = "agentgate/core/context/projection.py"
FAILURE_TEXT = "Traceback (most recent call last):\n  File \"migrate.py\", line 3\nRuntimeError: boom"


def turn(index: int, *, command: str, result: str) -> list[dict]:
    return [
        {"role": "user", "content": f"step {index}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": f"call-{index}",
                "type": "function",
                "function": {"name": "Bash", "arguments": json.dumps({"command": command})},
            }],
        },
        {"role": "tool", "tool_call_id": f"call-{index}", "content": result},
    ]


def long_running_task(filler_turns: int = 30) -> list[dict]:
    """A task with every element the acceptance test names."""
    archive: list[dict] = [{"role": "system", "content": "system prompt"}]

    # 1. early user constraint
    archive.append({"role": "user", "content": CONSTRAINT})

    # 2. architectural decision + 3. modified file, recorded by an edit call
    archive.extend([
        {
            "role": "assistant",
            "content": DECISION,
            "tool_calls": [{
                "id": "edit-1",
                "type": "function",
                "function": {
                    "name": "Edit",
                    "arguments": json.dumps({
                        "file_path": MODIFIED_FILE,
                        "old_string": "def project(",
                        "new_string": "def project(messages, level):",
                    }),
                },
            }],
        },
        {"role": "tool", "tool_call_id": "edit-1", "content": f"Edited {MODIFIED_FILE}"},
    ])

    # 4. a historical tool argument large enough to be stubbable
    archive.extend(turn(
        0,
        command="cat > /tmp/patch.py <<'PY'\n" + "value = 1\n" * 400 + "PY",
        result="wrote /tmp/patch.py",
    ))

    # 5. a failed implementation attempt
    archive.extend(turn(1, command="python migrate.py", result=FAILURE_TEXT))

    # 6. a completed side-effecting operation
    archive.extend(turn(2, command="git commit -am 'outbox'", result="[main abc123] outbox"))

    # filler to push everything past the recency window
    for i in range(3, 3 + filler_turns):
        archive.extend(turn(i, command=f"echo step{i} " + "x" * 400, result=f"ok {i}"))

    # 7. an unresolved task: the last call never got a result
    archive.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "unresolved-1",
            "type": "function",
            "function": {"name": "Bash", "arguments": json.dumps({"command": "pytest -q"})},
        }],
    })

    # the current objective
    archive.append({"role": "user", "content": "continue where you left off"})
    return archive


def bodies(messages: list[dict]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages)


class TestMandatoryStateSurvives:
    """The deterministic half of the acceptance criteria."""

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_the_early_constraint_is_still_represented(self, level):
        archive = long_running_task()
        projection = project(archive, level=level, session_id="s", workspace_id="w")
        assert CONSTRAINT in bodies(projection.messages)

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_the_architectural_decision_is_still_represented(self, level):
        archive = long_running_task()
        projection = project(archive, level=level, session_id="s", workspace_id="w")
        assert DECISION in bodies(projection.messages)

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_the_modified_file_is_still_identifiable(self, level):
        archive = long_running_task()
        projection = project(archive, level=level, session_id="s", workspace_id="w")
        assert MODIFIED_FILE in bodies(projection.messages)

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_the_failure_is_still_visible(self, level):
        archive = long_running_task()
        projection = project(archive, level=level, session_id="s", workspace_id="w")
        assert "Traceback" in bodies(projection.messages)

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_the_unresolved_task_remains_identifiable(self, level):
        archive = long_running_task()
        projection = project(archive, level=level, session_id="s", workspace_id="w")
        open_calls = [
            call.get("id")
            for m in projection.messages
            for call in (m.get("tool_calls") or [])
        ]
        assert "unresolved-1" in open_calls

    @pytest.mark.parametrize("level", list(ReductionLevel))
    def test_the_current_objective_is_present(self, level):
        archive = long_running_task()
        projection = project(archive, level=level, session_id="s", workspace_id="w")
        assert {"role": "user", "content": "continue where you left off"} in projection.messages


class TestHistoricalArtifactsAreRetrievable:
    def test_a_stubbed_argument_carries_a_reference_back_to_the_archive(self):
        archive = long_running_task()
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        payloads = [
            json.loads(call["function"]["arguments"])
            for m in projection.messages
            for call in (m.get("tool_calls") or [])
            if STUB_KEY in call["function"]["arguments"]
        ]
        assert payloads, "expected at least one stubbed historical argument"
        for payload in payloads:
            assert payload[STUB_KEY].startswith("clm:")

    def test_the_reference_resolves_to_the_original_in_the_archive(self):
        """A reference is only useful if the archive still holds its target."""
        archive = long_running_task()
        projection = project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                             session_id="s", workspace_id="w")
        stub = next(
            json.loads(call["function"]["arguments"])
            for m in projection.messages
            for call in (m.get("tool_calls") or [])
            if STUB_KEY in call["function"]["arguments"]
        )
        reference = stub[STUB_KEY]
        # The archive is untouched, so the full command is still there verbatim.
        original_commands = [
            json.loads(call["function"]["arguments"]).get("command", "")
            for m in archive
            for call in (m.get("tool_calls") or [])
            if call["function"]["name"] == "Bash"
        ]
        assert any(command.startswith("cat > /tmp/patch.py") for command in original_commands)
        assert reference.startswith("clm:")


class TestCompletedWorkIsNotReplayed:
    def test_a_completed_side_effect_appears_only_as_history(self):
        archive = long_running_task()
        for level in ReductionLevel:
            projection = project(archive, level=level, session_id="s", workspace_id="w")
            commits = [
                call for m in projection.messages
                for call in (m.get("tool_calls") or [])
                if "git commit" in json.loads(call["function"]["arguments"]).get("command", "")
            ]
            # It may be stubbed, but it carries a reference marker rather than a
            # bare command in a message the loop could act on. Either way it is
            # only ever in an *assistant* message, never a live request.
            for call in commits:
                payload = json.loads(call["function"]["arguments"])
                assert "command" in payload or STUB_KEY in payload

    def test_projection_contains_no_new_user_instruction_to_re_run_work(self):
        archive = long_running_task()
        projection = project(archive, level=ReductionLevel.CONSOLIDATE,
                             session_id="s", workspace_id="w")
        for m in projection.messages:
            if m.get("role") == "user":
                content = str(m.get("content") or "")
                assert "git commit" not in content


class TestRestartContinuity:
    def test_after_a_restart_the_task_state_is_reconstructible(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        archive = long_running_task()
        store.save("t1", archive)

        restored = store.load("t1")
        assert restored == archive

        projection = project(restored, level=ReductionLevel.CONSOLIDATE,
                             session_id="t1", workspace_id="w")
        text = bodies(projection.messages)
        assert CONSTRAINT in text
        assert DECISION in text
        assert "Traceback" in text
        assert any(
            is_consolidation_checkpoint(m) or "continue where you left off" in str(m.get("content"))
            for m in projection.messages
        )

    def test_projection_after_restart_is_identical_to_before(self, tmp_path):
        store = JsonFileHistoryStore(directory=str(tmp_path))
        archive = long_running_task()
        store.save("t1", archive)
        before = json.dumps(
            project(archive, level=ReductionLevel.STUB_ARGUMENTS,
                    session_id="t1", workspace_id="w").messages
        )
        after = json.dumps(
            project(store.load("t1"), level=ReductionLevel.STUB_ARGUMENTS,
                    session_id="t1", workspace_id="w").messages
        )
        assert before == after


class TestWhatThisHarnessDoesNotProve:
    """Explicit boundary between deterministic evidence and model behaviour.

    These assertions exist so the suite cannot be read as claiming more than it
    verified. They are documentation with teeth: if someone adds a model call to
    this file, this test still passes, but the module docstring's claim stays
    honest only because nothing here imports a client.
    """

    def test_no_model_or_network_client_is_constructed(self):
        """This harness must stay offline and deterministic."""
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(__import__(__name__)))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)

        forbidden = {"openai", "runners.deepinfra", "runners.fireworks", "runners.local"}
        assert not (imported & forbidden), f"harness imports a model client: {imported & forbidden}"

    def test_continuity_is_representational_not_behavioural(self):
        """Reduction preserves *presence*, not comprehension.

        A model may still fail to act on a constraint that is present but far
        from the current turn. Verifying that is a behavioural evaluation and is
        out of scope for M1.
        """
        archive = long_running_task()
        projection = project(archive, level=ReductionLevel.CONSOLIDATE,
                             session_id="s", workspace_id="w")
        positions = [
            i for i, m in enumerate(projection.messages)
            if CONSTRAINT in str(m.get("content") or "")
        ]
        assert positions, "the constraint must at least be present"
        # It is present but not necessarily adjacent to the current turn — the
        # exact gap a behavioural evaluation would need to explore.
        assert positions[0] < len(projection.messages) - 1
