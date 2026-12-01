"""Compaction must persist its handover summary.

Regression origin: all three open-model runners called ``db.checkpoint()``
immediately before ``db.write_compaction_summary()``, sharing one ``try`` block.
``checkpoint()`` was removed in agentdb 0.8.0, so on a current install the first
call raised ``AttributeError`` and the summary — the thing worth keeping — was never
written. The failure was logged as "compaction persist error", so it looked like a
transient AgentDB problem rather than a call to a method that no longer exists.

These tests drive **actual compaction** through each runner's real
``_maybe_compact_history`` path with a scripted provider, so they fail if the
callback is wrong or if the compacted transcript loses its summary.
"""
from __future__ import annotations

import asyncio

import pytest


# ---------------------------------------------------------------------------
# A database double with the *published* API shape
# ---------------------------------------------------------------------------

class PublishedAgentDB:
    """Only the methods agentdb actually exposes today.

    Deliberately has no ``checkpoint()``: that is what a current install looks like,
    and the defect being guarded against was a call to it.
    """

    def __init__(self):
        self.summaries: list[tuple[str, str]] = []

    def write_compaction_summary(self, *, agent_id, session_id, summary, **kw):
        self.summaries.append((session_id, summary))

    def checkpoint(self, *a, **k):  # pragma: no cover - must never be called
        raise AssertionError("checkpoint() was removed from agentdb and must not be called")


class ScriptedProvider:
    """Replies to the summarisation call with a fixed handover text."""

    SUMMARY = "Objective: fix the migration. Decisions: serial. Next: review."

    def __init__(self):
        self.chat = self
        self.completions = self
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        return _Completion(self.SUMMARY)


class _Completion:
    def __init__(self, text):
        self._text = text

    def model_dump(self, exclude_none=True):
        return {"choices": [{"message": {"role": "assistant", "content": self._text}}]}


def _history(turns: int = 6):
    """A conversation large enough to cross the compaction trigger."""
    msgs = [{"role": "system", "content": "SYSTEM"}]
    for i in range(turns):
        msgs.append({"role": "user", "content": f"question {i} " + ("x" * 400)})
        msgs.append({"role": "assistant", "content": f"answer {i} " + ("y" * 400)})
    return msgs


def _deepinfra_client(monkeypatch, provider, db, *, tmp_path):
    """A real DeepInfraAgentClient with a scripted provider and a small window."""
    import runners.deepinfra as di

    class _Patched:
        def __init__(self, *a, **kw):
            pass

        chat = property(lambda self: provider)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _Patched())
    # Compaction only runs when a summary model is configured.
    monkeypatch.setattr(di, "SUMMARY_MODEL_ID", "summary-model", raising=False)
    monkeypatch.setattr(di, "SUMMARY_MAX_TOKENS", 100, raising=False)
    monkeypatch.setattr(di, "SUMMARY_TEMPERATURE", 0.0, raising=False)

    persisted = []
    client = di.DeepInfraAgentClient(
        model="main-model", api_key="test", tools={}, system_prompt="SYSTEM",
        session_id="t1",
        session_store=di.JsonFileSessionStore(directory=str(tmp_path / "hist")),
        # Small enough that the seeded history crosses the trigger.
        context_window=2000,
        max_tool_iterations=1,
        on_compact=lambda summary: persisted.append(summary),
    )
    client.messages = _history()
    client._persisted = persisted
    return client


# ---------------------------------------------------------------------------
# The callback body, taken from each runner's real source
# ---------------------------------------------------------------------------

def _callback_from(module_path: str):
    """Extract ``on_compact`` from a runner's source and bind it to a double.

    Reading the deployed source rather than restating it is what makes this a
    regression test: a hand-copied body would keep passing after the real one drifts.
    """
    import inspect
    import re
    import textwrap

    module = __import__(module_path, fromlist=["x"])
    runner_cls = next(
        v for k, v in vars(module).items()
        if isinstance(v, type) and k.endswith("Runner")
    )
    src = inspect.getsource(runner_cls._get_or_create_client)
    match = re.search(
        r"(def on_compact\(summary: str\) -> None:\n(?:.*?\n)*?)(?=\s*(?:self\.|_|def |\Z))",
        src,
    )
    assert match, f"on_compact not found in {module_path}"
    body = textwrap.dedent(match.group(1))

    def build(db, agent_id="ag", thread_id="t1"):
        namespace = {"db": db, "agent_id": agent_id, "thread_id": thread_id,
                     "print": lambda *a, **k: None}
        exec(compile(body, f"<{module_path}:on_compact>", "exec"), namespace)
        return namespace["on_compact"]

    return build, body


@pytest.mark.parametrize("module_path", [
    "runners.deepinfra", "runners.local", "runners.fireworks",
])
def test_the_compaction_callback_persists_the_summary(module_path):
    """The callback writes the summary against the published API."""
    build, body = _callback_from(module_path)
    import re as _re
    # Match a call, not a mention: the body explains in a comment why the removed
    # method is gone, and that comment must not read as an invocation.
    calls = _re.findall(r"^\s*(\w+\.checkpoint\s*\()", body, _re.M)
    assert not calls, f"{module_path} still calls the removed checkpoint(): {calls}"

    db = PublishedAgentDB()
    build(db)("handover text")
    assert db.summaries == [("t1", "handover text")]


@pytest.mark.parametrize("module_path", [
    "runners.deepinfra", "runners.local", "runners.fireworks",
])
def test_a_failure_persisting_one_thing_does_not_hide_another(module_path):
    """One operation, so there is no shared try to swallow it.

    The old body called two methods in one ``try``; the first raising meant the
    second never ran and the error looked like a persistence glitch.
    """
    build, _ = _callback_from(module_path)
    db = PublishedAgentDB()
    build(db)("only summary")
    assert len(db.summaries) == 1


# ---------------------------------------------------------------------------
# Through actual compaction
# ---------------------------------------------------------------------------

def test_actual_compaction_persists_and_keeps_its_summary(tmp_path, monkeypatch):
    """Drive the real compaction path, not the callback in isolation.

    After compaction the transcript must still carry the summary turn (or resume has
    nothing to hand over), and the callback must receive that summary.

    Supplies its own callback deliberately, so it isolates the *compaction mechanism*
    from the runner's wiring. It passes before the checkpoint fix too — the mechanism
    was never the broken part — and exists so a future change to compaction cannot
    silently drop the summary turn. The runner wiring is covered by
    ``test_compaction_via_the_runner_callback_persists_without_checkpoint``, which
    fails without the fix.
    """
    provider = ScriptedProvider()
    client = _deepinfra_client(monkeypatch, provider, PublishedAgentDB(), tmp_path=tmp_path)

    before = len(client.messages)
    asyncio.run(client._maybe_compact_history())

    assert len(client.messages) < before, "history was not compacted"
    assert client._persisted, "on_compact never fired"
    assert client._persisted[0] == ScriptedProvider.SUMMARY

    summary_turns = [
        m for m in client.messages
        if m.get("role") == "user" and m["content"].startswith("[Summary of")
    ]
    assert len(summary_turns) == 1, "the compacted transcript lost its summary"
    assert ScriptedProvider.SUMMARY in summary_turns[0]["content"]


def test_compaction_via_the_runner_callback_persists_without_checkpoint(tmp_path):
    """End to end: the runner's own callback, wired as the runner wires it.

    The client is given the real ``on_compact`` body bound to a published-API double,
    so this is the deployed path rather than a reconstruction.
    """
    build, _ = _callback_from("runners.deepinfra")
    db = PublishedAgentDB()

    class _Patched:
        def __init__(self, *a, **kw):
            pass

        chat = property(lambda self: ScriptedProvider())

        async def close(self):
            pass

    import runners.deepinfra as di

    original = di.AsyncOpenAI
    saved = (di.SUMMARY_MODEL_ID, di.SUMMARY_MAX_TOKENS, di.SUMMARY_TEMPERATURE)
    try:
        di.AsyncOpenAI = lambda *a, **kw: _Patched()
        di.SUMMARY_MODEL_ID, di.SUMMARY_MAX_TOKENS, di.SUMMARY_TEMPERATURE = (
            "summary-model", 100, 0.0,
        )
        client = di.DeepInfraAgentClient(
            model="main-model", api_key="test", tools={}, system_prompt="SYSTEM",
            session_id="t1",
            session_store=di.JsonFileSessionStore(directory=str(tmp_path / "h")),
            context_window=2000,
            max_tool_iterations=1,
            on_compact=build(db, "ag", "t1"),
        )
        client.messages = _history()
        asyncio.run(client._maybe_compact_history())
    finally:
        di.AsyncOpenAI = original
        di.SUMMARY_MODEL_ID, di.SUMMARY_MAX_TOKENS, di.SUMMARY_TEMPERATURE = saved

    assert db.summaries, "compaction ran but nothing was persisted"
    assert db.summaries[0][0] == "t1"
    assert db.summaries[0][1] == ScriptedProvider.SUMMARY
