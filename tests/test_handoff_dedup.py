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

def test_a_handoff_is_recognised_by_its_exact_header():
    """Both headers the runners emit, and nothing looser."""
    # deepinfra / fireworks
    assert is_compaction_handoff(
        {"role": "user",
         "content": "[Summary of 6 earlier turn(s), compacted to save context]\nObjective: x"}
    )
    # local
    assert is_compaction_handoff(
        {"role": "user", "content": "[Summary of 3 earlier turn(s)]\nObjective: x"}
    )
    # Runners write the header at the start of the message; leading whitespace means
    # it is not the shape a runner produced.
    assert not is_compaction_handoff(
        {"role": "user", "content": "  [Summary of 3 earlier turn(s)]\nx"}
    )
    assert not is_compaction_handoff(
        {"role": "assistant", "content": "[Summary of 3 earlier turn(s)]"}
    )
    assert not is_compaction_handoff({"role": "user", "content": "a normal question"})
    assert not is_compaction_handoff("not a dict")


def test_a_pasted_summary_is_not_a_handoff():
    """A user can paste something that starts the same way."""
    assert not is_compaction_handoff(
        {"role": "user", "content": "[Summary of yesterday's meeting]\nDecisions: ship it"}
    )
    # A turn count that is not a number is not a runner's header either.
    assert not is_compaction_handoff(
        {"role": "user", "content": "[Summary of many earlier turn(s)]"}
    )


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


# ---------------------------------------------------------------------------
# A pasted look-alike must not suppress the digest
# ---------------------------------------------------------------------------

def test_a_pasted_summary_does_not_suppress_the_digest(tmp_path):
    """`[Summary of yesterday's meeting]` + an assistant update is ordinary history.

    The transcript never carried a runner-written handoff, so the digest repeated
    nothing and must be left exactly as it was — including the pasted message and the
    assistant's update.
    """
    path = _write(tmp_path, "pasted.json", [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "[Summary of yesterday's meeting]\nDecisions: ship it"},
        {"role": "assistant", "content": "noted, I'll start on the migration"},
    ])
    block = build_resume_block(path, "/ws")

    assert "already in the retained turns" not in block, (
        "a pasted summary was mistaken for a runner-written handoff"
    )
    assert "Summary of yesterday's meeting" in block, (
        "the pasted message was dropped from the digest"
    )
    assert "noted, I'll start on the migration" in block, (
        "the assistant update was dropped from the digest"
    )


# ---------------------------------------------------------------------------
# Through a scripted provider: the real handoff appears once on resume
# ---------------------------------------------------------------------------

def test_a_real_handoff_appears_once_in_the_resumed_request(tmp_path, monkeypatch):
    """Drive a resume through the runner and count occurrences in the request.

    The prompt is built from the same history the runner would load, and sent through
    a scripted provider, so this measures what the model actually receives rather than
    what one function returns.
    """
    import runners.deepinfra as di

    history = _compacted(tmp_path)
    system_prompt = di.build_system_prompt(
        state=di.SessionState.SESSION_RESUME,
        history_path=history,
        workspace_path="/ws",
    )

    class _Provider:
        def __init__(self):
            self.chat = self
            self.completions = self
            self.requests: list[dict] = []

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return _Completion()

    class _Completion:
        def model_dump(self, exclude_none=True):
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    provider = _Provider()

    class _Patched:
        def __init__(self, *a, **kw):
            pass

        chat = property(lambda self: provider)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _Patched())

    import asyncio

    client = di.DeepInfraAgentClient(
        model="m", api_key="k", tools={}, system_prompt=system_prompt,
        session_id="t1",
        session_store=di.JsonFileSessionStore(directory=str(tmp_path / "hist")),
        context_window=None, max_tool_iterations=1,
    )
    # A resume sends the retained transcript, with the system prompt authoritative at
    # slot 0. The handoff lives in that transcript; the digest beside it must not
    # repeat it.
    transcript = json.loads(open(history).read())
    client.messages = [{"role": "system", "content": system_prompt}] + [
        m for m in transcript if m.get("role") != "system"
    ]

    async def _one_turn():
        await client.query("continue")
        async for _ in client.receive_response():
            pass

    asyncio.run(_one_turn())

    sent = json.dumps(provider.requests[-1]["messages"])
    assert sent.count("Objective: fix the migration") == 1, (
        "the retained handoff appeared more than once, or not at all"
    )


def test_the_digest_is_untouched_when_it_would_not_have_repeated_the_handoff(tmp_path):
    """A handoff outside the replay window is not a duplicate.

    Dropping a message the digest never contained would cost tokens and change
    nothing. The block must be identical to the one an un-deduped builder produces.
    """
    # Handoff first, then enough later turns that the last-two window misses it.
    path = _write(tmp_path, "long.json", [
        {"role": "system", "content": "SYS"},
        {"role": "user",
         "content": f"[Summary of 9 earlier turn(s), compacted to save context]\n{SUMMARY}"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"}, {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q3"}, {"role": "assistant", "content": "a3"},
    ])
    block = build_resume_block(path, "/ws")

    assert "already in the retained turns" not in block, (
        "the digest was rewritten for a handoff it did not contain"
    )
    assert "q3" in block and "a3" in block


# ---------------------------------------------------------------------------
# Only the candidate position counts as session state
# ---------------------------------------------------------------------------

HEADER = "[Summary of 4 earlier turn(s), compacted to save context]"


def test_a_later_user_message_pasting_a_header_keeps_both_messages(tmp_path):
    """A header further down the transcript is conversation, not session state.

    The user pastes an exact runner header; the assistant replies. Neither message is
    the handoff candidate — that position is the head of the transcript — so both must
    stay in the digest.
    """
    path = _write(tmp_path, "pasted_later.json", [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "let's pick up the migration work"},
        {"role": "assistant", "content": "sure, where were we?"},
        {"role": "user", "content": f"{HEADER}\nI found this in the logs, is it ours?"},
        {"role": "assistant", "content": "that is our compaction handoff, yes"},
    ])
    block = build_resume_block(path, "/ws")

    assert "already in the retained turns" not in block, (
        "a later pasted header was treated as the session's handoff"
    )
    assert "I found this in the logs, is it ours?" in block, (
        "the user's message was dropped"
    )
    assert "that is our compaction handoff, yes" in block, (
        "the assistant's reply was dropped"
    )


def test_a_header_with_same_line_text_is_not_a_handoff(tmp_path):
    """A runner puts the header on its own line; text on the same line is not one.

    Treating it as a handoff would drop a message the digest would otherwise have
    carried, so the user's text must stay.
    """
    path = _write(tmp_path, "sameline.json", [
        {"role": "system", "content": "SYS"},
        {"role": "user",
         "content": f"{HEADER} Objective: fix the migration. Next: review."},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "next step is the index"},
    ])
    block = build_resume_block(path, "/ws")

    assert "already in the retained turns" not in block, (
        "a same-line header was treated as a retained handoff"
    )
    assert "Objective: fix the migration" in block, (
        "the user's text was dropped from the digest"
    )
    assert "next step is the index" in block, (
        "the assistant's reply was dropped from the digest"
    )


def test_a_bare_header_with_no_summary_text_is_not_a_handoff(tmp_path):
    """A header line with nothing after it is not session state."""
    path = _write(tmp_path, "bare.json", [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": HEADER},
        {"role": "user", "content": "continue"},
        {"role": "assistant", "content": "next step is the index"},
    ])
    block = build_resume_block(path, "/ws")
    assert "already in the retained turns" not in block


def test_the_candidate_is_the_first_message_after_leading_system_messages():
    """Position, not a scan: leading system messages are skipped, nothing else."""
    from core.prompts import handoff_candidate

    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "system", "content": "MORE"},
        {"role": "user", "content": f"{HEADER}\nObjective: x"},
        {"role": "user", "content": "continue"},
    ]
    candidate = handoff_candidate(messages)
    assert candidate is not None
    assert candidate[0] == 2

    # A system message *after* a user message is not leading, so the candidate is
    # whatever comes first — here a normal user turn.
    other = [
        {"role": "user", "content": "just a question"},
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": f"{HEADER}\nObjective: x"},
    ]
    assert handoff_candidate(other) is None
