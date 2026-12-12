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


# ---------------------------------------------------------------------------
# A persisted summary must not reach another session's prompt by generic recall
# ---------------------------------------------------------------------------

def _agentdb_store(tmp_path):
    """A real AgentDB store with readable test records."""
    from agentdb import AgentDB

    policy = tmp_path / "permissions.yaml"
    policy.write_text(
        "default_policy: deny\n"
        "agents:\n"
        "  agentgate:\n"
        "    can_read:\n      - 'memory/**'\n"
        "    can_write:\n      - 'memory/**'\n"
    )
    return AgentDB(memory_dir=str(tmp_path / "agentdb"), permissions_path=str(policy))


def _render(store, query, *, session_id, tmp_path, exclude):
    """One render through real middleware, with or without the exclusion."""
    from agentdb.adapters.middleware import AgentDBMiddleware
    from agentdb.adapters.capabilities import SERVERLESS_CAPABILITIES

    kwargs = {}
    if exclude:
        from core.context.recall_exclusion import middleware_kwargs
        kwargs = middleware_kwargs(AgentDBMiddleware)
    middleware = AgentDBMiddleware(
        db=store, agent_id="agentgate", capabilities=SERVERLESS_CAPABILITIES, **kwargs
    )
    messages, result = middleware.prepare_turn(
        user_query=query, session_id=session_id, working_dirs=[str(tmp_path)],
    )
    return "\n".join(m.get("content", "") for m in messages), result


def _persist_summary(store, session_id="A"):
    """Persist a compaction summary as the runner's callback does."""
    store.write_compaction_summary(
        agent_id="agentgate", session_id=session_id,
        summary=ScriptedProvider.SUMMARY,
    )


def test_a_persisted_summary_does_not_reach_another_session(tmp_path):
    """Session B must not receive session A's handoff.

    The ordinary record matching the same query still arrives: the exclusion is a
    namespace boundary, not a blanket suppression of recall.
    """
    store = _agentdb_store(tmp_path)
    store.write(
        key="memory/note/komper", value="the migration index checklist covers the upgrade",
        origin="agent_inferred", agent_id="agentgate", session_id="A",
        repository_id="komper", task_type="bug_fix",
    )
    _persist_summary(store, "A")

    query = "migration objective decisions index checklist upgrade"

    # Premise: the summary really is recallable for this query without the exclusion,
    # otherwise "B receives nothing" would prove nothing.
    leaked, result = _render(store, query, session_id="B", tmp_path=tmp_path, exclude=False)
    assert any(r.key.startswith("memory/compaction/summary/") for r in result.records), (
        "the query does not reach the persisted summary; the assertion below is vacuous"
    )
    assert ScriptedProvider.SUMMARY in leaked

    rendered, _ = _render(store, query, session_id="B", tmp_path=tmp_path, exclude=True)
    assert "migration index checklist covers the upgrade" in rendered, (
        "an ordinary record matching the query did not reach the prompt"
    )
    for fragment in ("Objective:", "Decisions:", ScriptedProvider.SUMMARY):
        assert fragment not in rendered, (
            f"session A's handoff reached session B: found {fragment!r}"
        )


def test_the_summary_retained_in_the_compacted_transcript_survives(tmp_path, monkeypatch):
    """Excluding the record must not cost the session its own retained copy.

    The compacted transcript keeps its ``[Summary of N earlier turn(s)…]`` turn; only
    the AgentDB record is withheld from generic recall. A resume reads the transcript.
    """
    store = _agentdb_store(tmp_path)
    provider = ScriptedProvider()
    client = _deepinfra_client(monkeypatch, provider, store, tmp_path=tmp_path)

    asyncio.run(client._maybe_compact_history())

    retained = [
        m for m in client.messages
        if m.get("role") == "user" and m["content"].startswith("[Summary of")
    ]
    assert len(retained) == 1, "the compacted transcript lost its own summary"
    assert ScriptedProvider.SUMMARY in retained[0]["content"]


# ---------------------------------------------------------------------------
# The exclusion must be wired by every runner that injects generic recall
# ---------------------------------------------------------------------------

def _store_a_summary(store, session_id="A"):
    store.write_compaction_summary(
        agent_id="agentgate", session_id=session_id,
        summary=ScriptedProvider.SUMMARY,
    )


def _ordinary(store):
    store.write(
        key="memory/note/komper", value="the migration index checklist covers the upgrade",
        origin="agent_inferred", agent_id="agentgate", session_id="A",
        repository_id="komper", task_type="bug_fix",
    )


def _platform(tmp_path):
    """A PlatformConfig with its session store under tmp_path."""
    from core.sessions import SessionStore
    from runners.base import PlatformConfig

    base = tmp_path / "sessions"
    base.mkdir(parents=True, exist_ok=True)
    return PlatformConfig(session_store=SessionStore(base=str(base)), agent_id="agentgate")


def _runner(name):
    """Construct the real runner, with whatever its constructor needs."""
    import runners.claude as claude
    import runners.deepinfra as di
    import runners.fireworks as fw
    import runners.local as local

    if name == "deepinfra":
        return di.DeepInfraRunner(model="test-model")
    if name == "fireworks":
        return fw.FireworksRunner(model="test-model")
    if name == "local":
        return local.LocalRunner(
            name="ollama", base_url="http://localhost:11434/v1", model="test-model",
        )
    if name == "claude":
        return claude.ClaudeRunner()
    raise AssertionError(name)


ALL_RUNNERS = ("deepinfra", "fireworks", "local", "claude")


@pytest.mark.parametrize("runner_name", ALL_RUNNERS)
def test_the_runner_wires_the_summary_exclusion(runner_name, tmp_path, monkeypatch):
    """Each runner builds its middleware with the summary exclusion in place.

    Driven through the runner's own ``init_agentdb`` — the deployed wiring — rather
    than by constructing a middleware in the test.
    """
    import core.config as config

    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)

    store = _agentdb_store(tmp_path)
    platform = _platform(tmp_path)
    runner = _runner(runner_name)
    runner.init_agentdb(store, platform)

    from core.context.recall_exclusion import summary_exclusion_is_active
    from core.memory import KNOWLEDGE_PREFIX

    middleware = runner._agentdb_middleware
    assert middleware is not None, f"{runner_name} did not build a middleware"
    assert summary_exclusion_is_active(middleware), (
        f"{runner_name} does not exclude compaction summaries from generic recall"
    )
    assert KNOWLEDGE_PREFIX in middleware.excluded_key_prefixes()


@pytest.mark.parametrize("runner_name", ALL_RUNNERS)
def test_session_b_gets_ordinary_memory_without_summary_or_experience(
    runner_name, tmp_path, monkeypatch,
):
    """Through each runner's wired middleware: B keeps its ordinary memory.

    Session B's query matches the handoff, turn experience, and ordinary memory
    written in session A. Only the ordinary memory belongs in the prompt.
    """
    import asyncio

    import core.config as config
    from core.memory.observe import CaptureBuffer, Occurrence, persist_turn_experience

    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)

    store = _agentdb_store(tmp_path)
    _ordinary(store)
    _store_a_summary(store, "A")
    capture = CaptureBuffer(session_id="A")
    capture.record(Occurrence("call-1", "Bash", "ok", message_index=2))
    experience = persist_turn_experience(
        store, capture.take_turn(turn_num=1, outcome="completed"),
        session_id="A", agent_id="agentgate",
    )
    assert experience is not None

    platform = _platform(tmp_path)
    runner = _runner(runner_name)
    runner.init_agentdb(store, platform)
    middleware = runner._agentdb_middleware

    query = "migration objective decisions index checklist upgrade Bash turn experience"

    # Both excluded records must match before the runner applies its policy.
    from agentdb.adapters.middleware import AgentDBMiddleware
    from agentdb.adapters.capabilities import SERVERLESS_CAPABILITIES

    unfiltered = AgentDBMiddleware(
        db=store, agent_id="agentgate", capabilities=SERVERLESS_CAPABILITIES,
    )
    _, raw = asyncio.run(unfiltered.prepare_turn_async(
        user_query=query, session_id="B", working_dirs=[str(tmp_path)],
    ))
    assert any(r.key.startswith("memory/compaction/summary/") for r in raw.records), (
        "the query does not reach the persisted summary; the assertion below is vacuous"
    )
    assert any(r.key == experience.key for r in raw.records)

    messages, _ = asyncio.run(middleware.prepare_turn_async(
        user_query=query, session_id="B", working_dirs=[str(tmp_path)],
    ))
    rendered = "\n".join(m.get("content", "") for m in messages)

    assert "migration index checklist covers the upgrade" in rendered, (
        f"{runner_name}: ordinary memory did not reach session B"
    )
    assert experience.key not in rendered
    assert "occurrence_count" not in rendered
    for fragment in ("Objective:", "Decisions:", ScriptedProvider.SUMMARY):
        assert fragment not in rendered, (
            f"{runner_name}: session A's handoff reached session B ({fragment!r})"
        )
