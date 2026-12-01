"""A resume must not re-supply a handoff the transcript already carries.

`build_resume_block` replays the last two turns. A compacted transcript *begins* with
a `[Summary of N earlier turn(s)…]` turn, so the resume block used to replay the
session's own handoff while also telling the model to read it in the file — the same
objective, decisions, blockers and next step, twice.

Recognition is structural: the marker the runners emit, not a comparison of wording.
Two sessions can produce handoffs that read alike, so text equality would be both
too weak (paraphrase) and too strong (identical boilerplate).

Two tests fail without the dedupe
(``test_zero_duplicate_handoffs_when_state_is_already_present`` and
``test_a_transcript_with_only_a_handoff_is_not_reported_empty``). The rest are guards:
they pin the recognition predicate and the scenarios that must stay unchanged, and
pass before and after — the "no regression" half of the contract.
"""
from __future__ import annotations

import json

from core.prompts import (
    COMPACTION_SUMMARY_MARKER,
    build_resume_block,
    is_compaction_handoff,
    retained_handoff,
)

SUMMARY = ("Objective: fix the migration. Decisions: serial migrations. "
           "Blockers: none. Next: review the index.")


def _write(tmp_path, name, messages):
    path = tmp_path / name
    path.write_text(json.dumps(messages))
    return str(path)


def _compacted(tmp_path, summary=SUMMARY, tail=True):
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user",
         "content": f"[Summary of 6 earlier turn(s), compacted to save context]\n{summary}"},
    ]
    if tail:
        msgs += [
            {"role": "user", "content": "continue"},
            {"role": "assistant", "content": "next step is the index"},
        ]
    return _write(tmp_path, "compacted.json", msgs)


def _intact(tmp_path):
    return _write(tmp_path, "intact.json", [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "start the migration work"},
        {"role": "assistant", "content": "reading the schema"},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "next step is the index"},
    ])


def _empty(tmp_path):
    return _write(tmp_path, "empty.json", [{"role": "system", "content": "SYS"}])


# ---------------------------------------------------------------------------
# Recognition
# ---------------------------------------------------------------------------

def test_a_handoff_is_recognised_by_its_marker():
    assert is_compaction_handoff(
        {"role": "user", "content": f"{COMPACTION_SUMMARY_MARKER} 2 earlier turn(s)]\nx"}
    )
    # Leading whitespace tolerated; other roles are not handoffs.
    assert is_compaction_handoff({"role": "user", "content": "  [Summary of 3 …]"})
    assert not is_compaction_handoff({"role": "assistant", "content": "[Summary of 3 …]"})
    assert not is_compaction_handoff({"role": "user", "content": "a normal question"})
    assert not is_compaction_handoff("not a dict")


def test_the_retained_handoff_is_returned(tmp_path):
    path = _compacted(tmp_path)
    messages = json.loads(open(path).read())
    assert "Objective: fix the migration" in retained_handoff(messages)


def test_wording_alone_does_not_make_a_handoff(tmp_path):
    """A user pasting the same words is not a compaction handoff."""
    path = _write(tmp_path, "w.json", [
        {"role": "user", "content": f"Objective: fix the migration. {SUMMARY}"},
    ])
    assert retained_handoff(json.loads(open(path).read())) == ""


# ---------------------------------------------------------------------------
# Acceptance criteria
# ---------------------------------------------------------------------------

def test_zero_duplicate_handoffs_when_state_is_already_present(tmp_path):
    """Criterion 1: a retained handoff is not repeated."""
    block = build_resume_block(_compacted(tmp_path), "/ws")

    assert "Objective: fix the migration" not in block, (
        "the resume block repeated a handoff already in the transcript"
    )
    assert "already in the retained turns" in block, (
        "the block should point at the retained handoff rather than stay silent"
    )


def test_the_handoff_survives_in_the_transcript_it_stays_in(tmp_path):
    """Removing the replay must not remove the state itself."""
    path = _compacted(tmp_path)
    messages = json.loads(open(path).read())
    assert any(is_compaction_handoff(m) for m in messages)
    assert SUMMARY in retained_handoff(messages)


def test_distinct_recent_turns_still_replay_after_a_handoff(tmp_path):
    """Dedupe removes the handoff, not the work done after it."""
    block = build_resume_block(_compacted(tmp_path), "/ws")
    assert "next step is the index" in block, (
        "turns after the handoff were dropped along with it"
    )


def test_a_transcript_with_only_a_handoff_is_not_reported_empty(tmp_path):
    """The handoff *is* the state; there is nothing else to replay."""
    block = build_resume_block(_compacted(tmp_path, tail=False), "/ws")
    assert "already in the retained turns" in block
    assert "history file has no turns" not in block.lower()


def test_an_intact_transcript_is_unaffected(tmp_path):
    """Criterion 4: no handoff added, and nothing claimed that is not there."""
    block = build_resume_block(_intact(tmp_path), "/ws")
    assert "already in the retained turns" not in block
    assert "next step is the index" in block


def test_an_empty_transcript_is_unaffected(tmp_path):
    """Criterion 2's precondition: nothing retained, nothing invented."""
    block = build_resume_block(_empty(tmp_path), "/ws")
    assert "already in the retained turns" not in block
    assert "Objective:" not in block


def test_the_handoff_text_is_not_paid_for_twice(tmp_path):
    """What dedupe removes is the duplication, measured on the full prompt.

    The resume block is appended to a prompt that already contains the transcript, so
    the cost being avoided is the handoff appearing a *second* time. Comparing block
    sizes in isolation would count the pointer line as a cost and miss the point.
    """
    path = _compacted(tmp_path)
    messages = json.loads(open(path).read())
    block = build_resume_block(path, "/ws")

    # In the conversation as it reaches the model, the handoff text appears once —
    # in the retained transcript — and not again in the resume block.
    full_prompt = json.dumps(messages) + block
    assert full_prompt.count("Objective: fix the migration") == 1, (
        "the handoff is present twice in the prompt"
    )
    assert SUMMARY not in block
