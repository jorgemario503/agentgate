"""Maintainer-managed guidance through the real request path.

The spec requires proof through the runner's *normal* request path, not a unit
test of the resolver. These tests install a scripted provider underneath the real
`DeepInfraAgentClient`, so the assertion is on the messages that would actually be
sent to the model — including the ephemeral context that carries the instruction.

Everything is deterministic: a temp AgentDB store, a fixed workspace, no network,
no model calls.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from core.context.managed_guidance import (
    ManagedGuidanceSelection,
    ResolvedScope,
    parse_selections,
    resolve_managed_guidance,
)

REPO = "komper"



TASK = "bug_fix"
GUIDANCE_KEY = "memory/guidance/komper/bug-fix"
#: A second guidance record, so tests that need a different value do not leave a
#: sibling under GUIDANCE_KEY (which would read as ambiguous and send nothing).
BULLET_KEY = "memory/guidance/komper/bug-fix-bulleted"
INSTRUCTION = "Verify an upgrade from a database created by the previous release."


# ---------------------------------------------------------------------------
# Fixtures: a real store, a real runner, a scripted provider
# ---------------------------------------------------------------------------

class ScriptedProvider:
    """Captures the outgoing request and replies with a plain assistant turn."""

    def __init__(self):
        self.requests = []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return _ScriptedCompletion()

    @property
    def last_messages(self):
        return self.requests[-1]["messages"] if self.requests else []

    def text_sent(self) -> str:
        """Every character of every message sent, as one blob."""
        return json.dumps(self.last_messages)


class _ScriptedCompletion:
    def model_dump(self, exclude_none=True):
        return {
            "choices": [{
                "message": {"role": "assistant", "content": "done"},
                "finish_reason": "stop",
            }],
        }


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A real AgentDB with a deny-by-default policy, as AgentGate configures."""
    from agentdb import AgentDB

    policy = tmp_path / "permissions.yaml"
    policy.write_text(
        "default_policy: deny\n"
        "agents:\n"
        "  agentgate:\n"
        "    can_read:\n      - 'memory/**'\n"
        "    can_write:\n      - 'memory/**'\n"
    )
    db = AgentDB(memory_dir=str(tmp_path / "agentdb"), permissions_path=str(policy))

    # A maintainer publishes the instruction as an ordinary record.
    db.write(
        key=GUIDANCE_KEY, value=INSTRUCTION, origin="human_approved",
        agent_id="agentgate", session_id=None,
        repository_id=REPO, task_type=TASK,
    )
    return db


@pytest.fixture
def scripted(monkeypatch):
    provider = ScriptedProvider()

    import runners.deepinfra as di

    class _PatchedClient:
        def __init__(self, *a, **kw):
            pass

        chat = property(lambda self: provider)

        async def close(self):
            pass

    monkeypatch.setattr(di, "AsyncOpenAI", lambda *a, **kw: _PatchedClient())
    monkeypatch.setenv("DEEPINFRA_API_KEY", "test")
    return provider


def _client(scripted, *, context_window=None):
    """A real DeepInfraAgentClient with the scripted provider underneath."""
    import tempfile

    import runners.deepinfra as di

    return di.DeepInfraAgentClient(
        model="test-model",
        api_key="test",
        tools={},
        system_prompt="SYSTEM",
        session_id="t1",
        session_store=di.JsonFileSessionStore(directory=tempfile.mkdtemp()),
        context_window=context_window,
        max_tool_iterations=1,
    )


def _send(client, prompt, ephemeral=None):
    """Drive one real request through the runner's normal path."""
    async def go():
        await client.query(prompt, ephemeral_context=ephemeral)
        async for _ in client.receive_response():
            pass
    asyncio.run(go())
    return client


# ---------------------------------------------------------------------------
# The decision itself
# ---------------------------------------------------------------------------

def test_matching_scope_yields_one_instruction(store):
    selections = parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}")
    resolved = resolve_managed_guidance(
        selections=selections,
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    assert resolved is not None
    assert resolved.text == INSTRUCTION


@pytest.mark.parametrize("repo,task", [
    ("other-repo", TASK),      # wrong repository
    (REPO, "feature"),         # wrong task type
])
def test_wrong_scope_yields_nothing(store, repo, task):
    selections = parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}")
    assert resolve_managed_guidance(
        selections=selections,
        scope=ResolvedScope(repo, task, "agentgate"),
        select_unique=store.select_unique,
    ) is None


@pytest.mark.parametrize("scope", [
    ResolvedScope(None, TASK, "agentgate"),
    ResolvedScope(REPO, None, "agentgate"),
    ResolvedScope(None, None, "agentgate"),
])
def test_unresolved_scope_yields_nothing(store, scope):
    selections = parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}")
    assert resolve_managed_guidance(
        selections=selections, scope=scope, select_unique=store.select_unique,
    ) is None


def test_denied_read_yields_nothing(store):
    selections = parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}")
    # An identity the policy does not permit to read memory/**.
    assert resolve_managed_guidance(
        selections=selections,
        scope=ResolvedScope(REPO, TASK, "stranger"),
        select_unique=store.select_unique,
    ) is None


def test_withdrawn_mapping_yields_nothing(store):
    """Withdrawal is removing the selection; the record may still exist."""
    assert resolve_managed_guidance(
        selections=(),
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    ) is None


def test_a_rescoped_record_yields_nothing(store, tmp_path):
    """The mapping naming a key is not enough — the record must still apply."""
    selections = parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}")
    store.write(
        key=GUIDANCE_KEY, value=INSTRUCTION, origin="human_approved",
        agent_id="agentgate", repository_id="some-other-repo", task_type=TASK,
    )
    assert resolve_managed_guidance(
        selections=selections,
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    ) is None


def test_ambiguous_mapping_yields_nothing(store):
    selections = (
        ManagedGuidanceSelection(REPO, TASK, GUIDANCE_KEY),
        ManagedGuidanceSelection(REPO, TASK, "memory/guidance/second"),
    )
    assert resolve_managed_guidance(
        selections=selections,
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    ) is None


# ---------------------------------------------------------------------------
# Through the real request path
# ---------------------------------------------------------------------------

def test_the_instruction_reaches_the_outgoing_request(store, scripted):
    """The matching task receives exactly one short instruction."""
    selections = parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}")
    resolved = resolve_managed_guidance(
        selections=selections,
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    )

    client = _client(scripted)
    _send(client, "fix the migration", ephemeral=resolved.text)

    sent = scripted.text_sent()
    assert INSTRUCTION in sent, "the instruction did not reach the provider request"
    # Exactly once: not repeated across the system prompt and the ephemeral block.
    assert sent.count(INSTRUCTION) == 1


def test_no_guidance_when_scope_does_not_match(store, scripted):
    resolved = resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=ResolvedScope("other-repo", TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    client = _client(scripted)
    _send(client, "fix the migration", ephemeral=resolved.text if resolved else None)
    assert INSTRUCTION not in scripted.text_sent()


def test_a_resume_does_not_replay_stale_guidance(store, scripted):
    """Scope is re-resolved per request; a resume carries no remembered copy."""
    client = _client(scripted)
    _send(client, "first task", ephemeral=INSTRUCTION)

    # The maintainer withdraws: the next request resolves nothing.
    selections = parse_selections("")
    resolved = resolve_managed_guidance(
        selections=selections,
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    assert resolved is None
    _send(client, "resumed task", ephemeral=None)

    # The newest request must be clean, even though an earlier one had guidance.
    assert INSTRUCTION not in json.dumps(scripted.last_messages)


def test_the_instruction_is_absent_from_saved_history(store, scripted, tmp_path):
    """Guidance rides the ephemeral context and is never persisted."""
    resolved = resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    history = tmp_path / "history"
    import runners.deepinfra as di

    client = di.DeepInfraAgentClient(
        model="test-model", api_key="test", tools={}, system_prompt="SYSTEM",
        session_id="t1",
        session_store=di.JsonFileSessionStore(directory=str(history)),
        context_window=None, max_tool_iterations=1,
    )
    _send(client, "fix the migration", ephemeral=resolved.text)
    client.session_store.save(client.session_id, client.messages)

    saved = history / "t1.json"
    assert saved.exists()
    assert INSTRUCTION not in saved.read_text(), (
        "guidance was written into saved conversation history"
    )


def test_a_scope_switch_omits_the_old_instruction(store, scripted):
    """Switching repository mid-session drops guidance written for the old one."""
    first = resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    assert first is not None

    # Same session, now working in another repository.
    switched = resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=ResolvedScope("another-repo", TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    assert switched is None

    client = _client(scripted)
    _send(client, "now working elsewhere", ephemeral=None)
    assert INSTRUCTION not in scripted.text_sent()


# ---------------------------------------------------------------------------
# Ambiguity: the upstream gap this integration exposed
# ---------------------------------------------------------------------------

def test_two_live_siblings_make_the_selection_ambiguous(store):
    """A repeat write() leaves two live records under one key.

    `read()` returns whichever it encounters and gives no signal that it chose, so
    the host cannot tell it is reading *the* maintainer's record. The configured
    pointer is therefore treated as ambiguous and no guidance is sent.

    `AgentDB.count_live_by_key()` is the narrow upstream addition that makes this
    detectable; without it, AgentGate would have to inspect the store directly.
    """
    from core.context.managed_guidance import (
        ResolvedScope, parse_selections, resolve_managed_guidance,
    )

    store.write(
        key=GUIDANCE_KEY, value="a different instruction",
        origin="human_approved", agent_id="agentgate",
        repository_id="other-repo", task_type=TASK,
    )
    # In isolation mode the count is authorized, so pass the identity.
    # Two live siblings: select_unique declines to choose.
    assert store.select_unique(GUIDANCE_KEY, agent_id="agentgate") is None

    resolved = resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    assert resolved is None, "an ambiguous selection delivered guidance"


def test_archiving_the_sibling_restores_the_selection(store):
    from core.context.managed_guidance import (
        ResolvedScope, parse_selections, resolve_managed_guidance,
    )

    sibling = store.write(
        key=GUIDANCE_KEY, value="a different instruction",
        origin="human_approved", agent_id="agentgate",
        repository_id="other-repo", task_type=TASK,
    )
    scope = ResolvedScope(REPO, TASK, "agentgate")
    assert resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=scope, select_unique=store.select_unique,
    ) is None

    store._store.archive_record(sibling.id)
    resolved = resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=scope, select_unique=store.select_unique,
    )
    assert resolved is not None and resolved.text == INSTRUCTION


# ---------------------------------------------------------------------------
# Against the released API, with generic memory also enabled
# ---------------------------------------------------------------------------

def test_guidance_coexists_with_generic_memory_recall(store, scripted):
    """The managed asset must not arrive through generic recall as well.

    Generic memory is enabled on the same turn: an ordinary record that matches
    the query is injected through the memory path, and the managed instruction
    arrives exactly once through its own.
    """
    store.write(
        key="memory/note/komper", value="the deploy checklist covers index usage",
        origin="agent_inferred", agent_id="agentgate", session_id="s-1",
        repository_id=REPO, task_type=TASK,
    )
    resolved = resolve_managed_guidance(
        selections=parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"),
        scope=ResolvedScope(REPO, TASK, "agentgate"),
        select_unique=store.select_unique,
    )
    assert resolved is not None

    client = _client(scripted)
    # Both paths active on the same turn.
    _send(client, "deploy checklist", ephemeral=resolved.text)

    sent = scripted.text_sent()
    assert sent.count(INSTRUCTION) == 1, "managed guidance did not arrive exactly once"


def test_an_older_agentdb_omits_guidance_rather_than_guessing(monkeypatch):
    """Without select_unique, the feature is omitted — not degraded to read()."""
    import runners.deepinfra as di

    runner = di.DeepInfraRunner.__new__(di.DeepInfraRunner)
    runner._agentdb = object()          # an 0.8.0 store: no select_unique

    import core.config as config

    monkeypatch.setattr(
        config, "managed_guidance_selections",
        lambda: (parse_selections(f"{REPO}:{TASK}:{GUIDANCE_KEY}"), []),
    )
    assert runner._managed_guidance_text("t1", "/ws", "/tmp") == ""


# ---------------------------------------------------------------------------
# Through run_prompt(): the real entry point, generic recall enabled
# ---------------------------------------------------------------------------

def _platform(tmp_path, store):
    """A PlatformConfig whose session store lives under tmp_path."""
    from core.sessions import SessionStore
    from runners.base import PlatformConfig

    base = tmp_path / "sessions"
    base.mkdir(parents=True, exist_ok=True)
    return PlatformConfig(session_store=SessionStore(base=str(base)), agent_id="agentgate")


def _runner_with_agentdb(
    scripted, store, monkeypatch, *, repo, task, key=GUIDANCE_KEY, bind=True,
):
    """A DeepInfraRunner wired to a real AgentDB, as the bots wire it.

    ``bind`` controls the runtime seam. The open-model path has no verified
    per-thread work-item binding, so it returns None and selected guidance is
    inactive there. ``bind=True`` overrides the seam to simulate a runtime that
    does have one — the configuration the feature is built for, and the only way to
    exercise delivery.
    """
    import core.config as config
    import runners.deepinfra as di

    monkeypatch.setattr(config, "AGENTGATE_MANAGED_GUIDANCE",
                        f"{repo}:{task}:{key}" if task else f"{repo}:bug_fix:{key}")
    monkeypatch.setattr(config, "AGENTGATE_MANAGED_GUIDANCE_REPOSITORY", repo)
    monkeypatch.setattr(config, "AGENTGATE_MANAGED_GUIDANCE_TASK_TYPE", task or "")
    monkeypatch.setattr(config, "AGENTGATE_MANAGED_GUIDANCE_AGENT_ID", "agentgate")
    # Generic memory recall must be on, so the exclusion is actually exercised.
    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)
    # A placeholder id is not in the provider catalog, so a context limit has
    # to come from configuration — the same path an operator would take.
    monkeypatch.setenv("DEEPINFRA_CONTEXT_WINDOW", "131072")

    runner = di.DeepInfraRunner(model="test-model")
    if bind:
        # A runtime with a verified per-thread binding. The task is the operator's
        # configured value, so an unset task means no binding either.
        def _verified(self, thread_id, workspace_path, store_base):
            if not task:
                return None
            return (repo, task)
        runner._verified_work_item_binding = _verified.__get__(runner, type(runner))
    else:
        runner._verified_work_item_binding = lambda *a, **k: None
    return runner


async def _drive(runner, platform, thread_id, workspace, prompt):
    async def post_fn(text):
        return None

    return await runner.run_prompt(
        thread_id=thread_id, workspace_path=workspace, prompt=prompt,
        resume_session_id=None, post_fn=post_fn, platform=platform,
    )


def _run_once(runner, store, tmp_path, prompt, *, thread_id="t1", repo=REPO):
    """Wire AgentDB into the runner and drive exactly one real turn.

    The workspace is a real repository named after ``repo``, so the session has the
    work-item evidence a real one would: a session in ``komper`` is that work item,
    and a session in another repository is not.
    """
    import asyncio

    platform = _platform(tmp_path, store)
    runner._agentdb = store
    runner.init_agentdb(store, platform)
    # Named exactly as the repository, since the resolved root's basename is what
    # identifies the work item.
    workspace = tmp_path / repo
    (workspace / ".git").mkdir(parents=True, exist_ok=True)
    asyncio.run(_drive(runner, platform, thread_id, str(workspace), prompt))
    return workspace


def test_run_prompt_delivers_the_instruction_once(store, scripted, tmp_path, monkeypatch):
    """Matching binding, authorized caller, generic recall on: one instruction."""
    store.write(
        key="memory/note/komper", value="the deploy checklist covers index usage",
        origin="agent_inferred", agent_id="agentgate", session_id="s-1",
        repository_id=REPO, task_type=TASK,
    )
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=TASK)
    _run_once(runner, store, tmp_path, "deploy checklist")

    sent = scripted.text_sent()
    assert sent.count(INSTRUCTION) == 1, (
        f"expected the instruction exactly once, found {sent.count(INSTRUCTION)}"
    )


@pytest.mark.parametrize("repo,task,label", [
    (REPO, None, "unresolved task scope"),
    (None, TASK, "unresolved repository"),
    ("another-repo", TASK, "scope mismatch"),
])
def test_run_prompt_sends_nothing_without_a_matching_binding(
    store, scripted, tmp_path, monkeypatch, repo, task, label,
):
    """Unresolved scope and scope mismatch both yield zero."""
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=repo, task=task)
    _run_once(runner, store, tmp_path, "deploy checklist")
    assert INSTRUCTION not in scripted.text_sent(), label


def test_run_prompt_sends_nothing_after_withdrawal(store, scripted, tmp_path, monkeypatch):
    """Withdrawal (the record gone) yields zero on the next real turn."""
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=TASK)
    _run_once(runner, store, tmp_path, "deploy checklist")
    assert INSTRUCTION in scripted.text_sent()

    store.delete(GUIDANCE_KEY, agent_id="agentgate", trust_zone="human_approved")
    _run_once(runner, store, tmp_path, "deploy checklist")
    assert INSTRUCTION not in scripted.text_sent(), "guidance survived withdrawal"


def test_run_prompt_keeps_guidance_out_of_recall_even_when_not_selected(
    store, scripted, tmp_path, monkeypatch,
):
    """The namespace is excluded from recall regardless of the binding.

    With the task unset no instruction is selected — but the record must still not
    arrive through generic recall, so nothing of it appears in the request.
    """
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=None)
    _run_once(runner, store, tmp_path, "Verify upgrade database previous release")
    assert INSTRUCTION not in scripted.text_sent()


# ---------------------------------------------------------------------------
# Scope comes from the host binding, never from conversation history
# ---------------------------------------------------------------------------

def test_history_mentioning_the_repository_does_not_establish_scope(
    store, scripted, tmp_path, monkeypatch,
):
    """A path in conversation history is not a binding.

    Guards the property rather than reproducing a defect: the previous head also
    declined here, but for the accidental reason that the task type was unset. This
    test states the rule directly, so a future change that reintroduces
    history-derived scope fails it.

    The session's saved history names the configured repository. That is evidence
    the guidance *could* apply, not proof this work item is that repository — and
    with the task unset the runner has no binding, so nothing is sent.
    """
    import json

    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=None)

    platform = _platform(tmp_path, store)
    runner._agentdb = store
    runner.init_agentdb(store, platform)

    history = platform.session_store.base + "/deepinfra_history"
    import os
    os.makedirs(history, exist_ok=True)
    with open(f"{history}/t1.json", "w") as f:
        json.dump([
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": f"let's work on /Users/jm/Documents/github/{REPO}"},
            {"role": "assistant", "content": "ok"},
        ], f)

    workspace = tmp_path / "scratch"
    workspace.mkdir(exist_ok=True)          # not a repository
    import asyncio
    asyncio.run(_drive(runner, platform, "t1", str(workspace), "deploy checklist"))

    assert INSTRUCTION not in scripted.text_sent(), (
        "a repository named in history was treated as the work-item binding"
    )


def test_a_conflicting_binding_omits_guidance(store, scripted, tmp_path, monkeypatch):
    """A record whose own scope conflicts with the binding yields nothing.

    The binding names the work item; the record must agree with it. A record
    published for another repository cannot be delivered just because the operator
    pointed the mapping at it.
    """
    store.write(
        key=GUIDANCE_KEY, value=INSTRUCTION, origin="human_approved",
        agent_id="agentgate", session_id=None,
        repository_id="another-repo", task_type=TASK,      # not the bound repo
    )
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=TASK)
    _run_once(runner, store, tmp_path, "deploy checklist")
    assert INSTRUCTION not in scripted.text_sent()


def test_a_session_with_no_repository_evidence_still_follows_the_binding(
    store, scripted, tmp_path, monkeypatch,
):
    """The configured binding is the worker's active work item.

    A dedicated worker serves one repository and one task. The scratch directory is
    not a repository, and the binding is what says which work item this is — so a
    matching request still receives the instruction exactly once.
    """
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=TASK)

    import asyncio
    platform = _platform(tmp_path, store)
    runner._agentdb = store
    runner.init_agentdb(store, platform)
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    asyncio.run(_drive(runner, platform, "t1", str(scratch), "deploy checklist"))

    assert scripted.text_sent().count(INSTRUCTION) == 1


# ---------------------------------------------------------------------------
# Whole-record exclusion, including Markdown bullets inside a value
# ---------------------------------------------------------------------------

BULLETED = (
    "Verify the upgrade from the previous release.\n"
    "Steps:\n"
    "- Rollback: revert the migration if it fails\n"
    "- Compare: restore the previous schema dump"
)


def test_a_bulleted_instruction_is_excluded_whole_from_recall(
    store, scripted, tmp_path, monkeypatch,
):
    """A Markdown bullet inside a value is part of the record, not a new one.

    A line filter read ``- Rollback: ...`` as the start of a new record, ended the
    managed record there, and leaked the rest. Excluding on the structured key drops
    the whole record before rendering, so no bullet of it survives — and an ordinary
    memory in the same recall result still arrives.
    """
    # A distinct key: the fixture already published one record under GUIDANCE_KEY,
    # and a second write there would leave two live siblings — correctly read as
    # ambiguous, which would make this test pass for the wrong reason.
    store.write(
        key=BULLET_KEY, value=BULLETED, origin="human_approved",
        agent_id="agentgate", session_id=None,
        repository_id=REPO, task_type=TASK,
    )
    store.write(
        key="memory/note/komper", value="deploy checklist covers index usage",
        origin="agent_inferred", agent_id="agentgate", session_id="s-1",
        repository_id=REPO, task_type=TASK,
    )
    runner = _runner_with_agentdb(
        scripted, store, monkeypatch, repo=REPO, task=TASK, key=BULLET_KEY,
    )
    _run_once(runner, store, tmp_path, "deploy checklist verify upgrade rollback compare")

    sent = scripted.text_sent()
    # Delivered exactly once — through the selection. Recall contributes no second
    # copy, and none of the value's bullets leak independently.
    assert sent.count("Verify the upgrade from the previous release") == 1, (
        "the instruction was delivered more than once"
    )
    assert sent.count("Rollback: revert the migration") == 1
    assert sent.count("Compare: restore the previous schema dump") == 1
    # The ordinary memory in the same recall result still reaches the provider.
    assert "deploy checklist covers index usage" in sent


def test_records_after_a_managed_one_still_reach_the_provider(
    store, scripted, tmp_path, monkeypatch,
):
    """Exclusion must not swallow records that follow the managed one."""
    # A distinct key: the fixture already published one record under GUIDANCE_KEY,
    # and a second write there would leave two live siblings — correctly read as
    # ambiguous, which would make this test pass for the wrong reason.
    store.write(
        key=BULLET_KEY, value=BULLETED, origin="human_approved",
        agent_id="agentgate", session_id=None,
        repository_id=REPO, task_type=TASK,
    )
    store.write(
        key="memory/note/after", value="deploy checklist verify rollback procedure",
        origin="agent_inferred", agent_id="agentgate", session_id="s-1",
        repository_id=REPO, task_type=TASK,
    )
    runner = _runner_with_agentdb(
        scripted, store, monkeypatch, repo=REPO, task=TASK, key=BULLET_KEY,
    )
    _run_once(runner, store, tmp_path, "deploy checklist verify rollback")

    sent = scripted.text_sent()
    # The record written *after* the managed one still reaches the provider. (The
    # managed instruction itself is present exactly once, through its selection —
    # exclusion from recall is what the other test asserts.)
    assert "deploy checklist verify rollback procedure" in sent
    assert sent.count("Rollback: revert the migration") == 1, (
        "the managed record's bullet either leaked a second time or was lost"
    )


def test_guidance_is_omitted_when_key_exclusion_is_unavailable(
    store, scripted, tmp_path, monkeypatch,
):
    """Without a key-based exclusion the feature is omitted, not delivered twice.

    Guards the ordering requirement as well: the exclusion is applied when the
    middleware is built. Applying it inside the turn would run after
    ``prepare_turn_async`` had already rendered the memory block, which is the bug
    this whole mechanism exists to prevent.

    An AgentDB that cannot filter records from injection by key would let the
    instruction arrive through recall as well as through its selection, so the
    runner declines rather than risk a second path.
    """
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=TASK)
    runner._guidance_filtered = False
    platform = _platform(tmp_path, store)
    runner._agentdb = store

    import asyncio
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    asyncio.run(_drive(runner, platform, "t1", str(scratch), "deploy checklist"))
    assert INSTRUCTION not in scripted.text_sent()


# ---------------------------------------------------------------------------
# No verified binding on this runtime: selected guidance stays inactive
# ---------------------------------------------------------------------------

def test_selected_guidance_is_inactive_without_a_verified_binding(
    store, scripted, tmp_path, monkeypatch,
):
    """The open-model path has no verified work-item binding.

    Two threads through the *same* configured runner: one whose runtime could
    establish the binding, one where it cannot. The unverified thread receives no
    guidance, even with a selection configured for it.
    """
    import asyncio

    runner = _runner_with_agentdb(
        scripted, store, monkeypatch, repo=REPO, task=TASK, bind=False,
    )
    platform = _platform(tmp_path, store)
    runner._agentdb = store
    runner.init_agentdb(store, platform)
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)

    async def post(text):
        return None

    asyncio.run(runner.run_prompt(
        thread_id="unbound", workspace_path=str(scratch), prompt="deploy checklist",
        resume_session_id=None, post_fn=post, platform=platform,
    ))
    assert INSTRUCTION not in scripted.text_sent(), (
        "guidance was delivered without a verified work-item binding"
    )


def test_two_threads_one_runner_only_the_bound_thread_gets_guidance(
    store, scripted, tmp_path, monkeypatch,
):
    """The regression the requirement names.

    One configured runner, two threads. Only the thread whose runtime can verify
    the work item receives the instruction; the other is silent.
    """
    import asyncio

    runner = _runner_with_agentdb(
        scripted, store, monkeypatch, repo=REPO, task=TASK, bind=True,
    )
    platform = _platform(tmp_path, store)
    runner._agentdb = store
    runner.init_agentdb(store, platform)
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)

    async def post(text):
        return None

    # Thread A: the seam verifies the binding.
    asyncio.run(runner.run_prompt(
        thread_id="bound", workspace_path=str(scratch), prompt="deploy checklist",
        resume_session_id=None, post_fn=post, platform=platform,
    ))
    assert scripted.text_sent().count(INSTRUCTION) == 1

    # Thread B: the same runner, but the seam cannot verify a binding for it.
    runner._verified_work_item_binding = lambda *a, **k: None
    asyncio.run(runner.run_prompt(
        thread_id="unbound", workspace_path=str(scratch), prompt="deploy checklist",
        resume_session_id=None, post_fn=post, platform=platform,
    ))
    assert len(scripted.requests) == 2, f"expected two requests, got {len(scripted.requests)}"
    b = json.dumps(scripted.requests[-1]["messages"])
    a = json.dumps(scripted.requests[0]["messages"])
    assert "Repository guidance for this task" not in b, (
        f"unbound thread received guidance; A had={INSTRUCTION in a} B has={INSTRUCTION in b}"
    )


def test_unavailable_reason_names_the_missing_binding():
    from core.context.managed_guidance import managed_guidance_unavailable_reason

    assert managed_guidance_unavailable_reason(
        configured=True, filtered=True, bound=False,
    ) == "no verified work item binding"
    assert managed_guidance_unavailable_reason(
        configured=True, filtered=True, bound=True,
    ) is None


# ---------------------------------------------------------------------------
# Exact prefix: memory/guidance/ only, not a substring
# ---------------------------------------------------------------------------

def test_the_exclusion_is_an_exact_prefix_not_a_substring():
    from core.context.managed_guidance import is_guidance_key

    # Managed namespace.
    assert is_guidance_key("memory/guidance/komper/bug-fix")
    assert is_guidance_key("memory/guidance/a")
    # Ordinary keys that contain the same text elsewhere must survive.
    assert not is_guidance_key("memory/team/guidance/migration")
    assert not is_guidance_key("xmemory/guidance/y")
    assert not is_guidance_key("memory/guidance")          # no trailing slash
    assert not is_guidance_key("memory/guidance-notes/x")


def test_filter_excludes_exactly_the_guidance_prefix_with_real_middleware(
    store, scripted, tmp_path, monkeypatch,
):
    """A real middleware, an actual recall match, and an ordinary look-alike key.

    ``memory/team/guidance/migration`` contains the word "guidance" but is not in
    the managed namespace: it must still reach the provider, while the managed
    record must not — including any part of a multi-line value.
    """
    from agentdb.adapters.middleware import AgentDBMiddleware
    from agentdb.adapters.capabilities import SERVERLESS_CAPABILITIES
    from core.context.recall_exclusion import excluded_recall_prefixes

    store.write(
        key="memory/team/guidance/migration",
        value="team migration checklist covers index usage",
        origin="agent_inferred", agent_id="agentgate", session_id="s-1",
        repository_id=REPO, task_type=TASK,
    )
    # A multi-line managed value with a Markdown bullet, so a leak of any fragment
    # would be visible.
    store.write(
        key=GUIDANCE_KEY, value=BULLETED, origin="human_approved",
        agent_id="agentgate", session_id=None,
        repository_id=REPO, task_type=TASK,
    )
    middleware = AgentDBMiddleware(
        db=store, agent_id="agentgate", capabilities=SERVERLESS_CAPABILITIES,
        exclude_key_prefixes=excluded_recall_prefixes(),
    )

    messages, _ = middleware.prepare_turn(
        user_query="deploy checklist verify upgrade team migration rollback",
        session_id="s-1",
        working_dirs=[str(tmp_path)],
    )
    rendered = "\n".join(m["content"] for m in messages)

    assert "team migration checklist covers index usage" in rendered, (
        "an ordinary key containing 'guidance' was wrongly excluded"
    )
    # No part of the managed record, including its bullets.
    assert "Verify the upgrade from the previous release" not in rendered
    assert "Rollback: revert the migration" not in rendered
    assert "Compare: restore the previous schema dump" not in rendered


def test_filter_setup_failure_leaves_guidance_inactive(store, scripted, tmp_path, monkeypatch):
    """If the exclusion cannot be installed, guidance is not delivered at all."""
    from core.context.recall_exclusion import exclusion_is_active

    class NoSurface:
        pass

    assert exclusion_is_active(NoSurface()) is False

    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=TASK)
    runner._guidance_filtered = False
    platform = _platform(tmp_path, store)
    runner._agentdb = store

    import asyncio
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)

    async def post(text):
        return None

    asyncio.run(runner.run_prompt(
        thread_id="t1", workspace_path=str(scratch), prompt="deploy checklist",
        resume_session_id=None, post_fn=post, platform=platform,
    ))
    assert INSTRUCTION not in scripted.text_sent()


# ---------------------------------------------------------------------------
# Through run_prompt(): real middleware, one query matching both records
# ---------------------------------------------------------------------------

def test_run_prompt_excludes_managed_record_and_keeps_the_ordinary_one(
    store, scripted, tmp_path, monkeypatch,
):
    """The requirement, exercised end to end.

    One query matches both a ``memory/guidance/`` record and
    ``memory/team/guidance/migration``. The ordinary record must reach the provider
    and the entire managed record — including its Markdown bullets — must not.
    """
    store.write(
        key="memory/team/guidance/migration",
        value="team migration checklist covers index usage",
        origin="agent_inferred", agent_id="agentgate", session_id="s-1",
        repository_id=REPO, task_type=TASK,
    )
    store.write(
        key=GUIDANCE_KEY, value=BULLETED, origin="human_approved",
        agent_id="agentgate", session_id=None,
        repository_id=REPO, task_type=TASK,
    )
    # Selection inactive: the runtime has no verified binding, so this exercises the
    # recall path alone.
    runner = _runner_with_agentdb(
        scripted, store, monkeypatch, repo=REPO, task=TASK, bind=False,
    )
    _run_once(
        runner, store, tmp_path,
        "deploy checklist verify upgrade team migration rollback compare",
    )

    sent = scripted.text_sent()
    assert "team migration checklist covers index usage" in sent, (
        "the ordinary record containing 'guidance' did not reach the provider"
    )
    assert "Verify the upgrade from the previous release" not in sent
    assert "Rollback: revert the migration" not in sent
    assert "Compare: restore the previous schema dump" not in sent


def test_unconfirmed_exclusion_skips_agentdb_recall_entirely(
    store, scripted, tmp_path, monkeypatch,
):
    """When the exclusion is not confirmed active, AgentDB recall is not injected.

    The runner's middleware is built **without** ``exclude_key_prefixes``, which is
    what an AgentDB too old to support it would give. The query is verified to match
    the managed record first — otherwise "no recall block" would prove nothing — and
    the provider must then receive the user turn with no recall and no guidance.
    """
    from agentdb.adapters.middleware import AgentDBMiddleware
    from agentdb.adapters.capabilities import SERVERLESS_CAPABILITIES

    # 1. The query matches the managed record, through middleware with no exclusion.
    unfiltered = AgentDBMiddleware(
        db=store, agent_id="agentgate", capabilities=SERVERLESS_CAPABILITIES,
    )
    messages, result = unfiltered.prepare_turn(
        user_query="deploy checklist verify upgrade",
        session_id="s-1", working_dirs=[str(tmp_path)],
    )
    assert any(r.key == GUIDANCE_KEY for r in result.records), (
        "the query does not match the managed record; the assertion below would be vacuous"
    )
    assert INSTRUCTION in "\n".join(m["content"] for m in messages), (
        "the managed record did not render without exclusion"
    )

    # 2. The runner, built as an AgentDB without the option would leave it.
    runner = _runner_with_agentdb(scripted, store, monkeypatch, repo=REPO, task=TASK)
    platform = _platform(tmp_path, store)
    runner._agentdb = store
    runner.init_agentdb(store, platform)
    runner._guidance_filtered = False

    # Rebuild the middleware without the option, as an older AgentDB would.
    runner._agentdb_middleware = AgentDBMiddleware(
        db=store, agent_id="agentgate", capabilities=SERVERLESS_CAPABILITIES,
    )
    plain = AgentDBMiddleware(db=store, agent_id="agentgate",
                              capabilities=SERVERLESS_CAPABILITIES)
    _, plain_result = plain.prepare_turn(
        user_query="deploy checklist verify upgrade", session_id="t1",
        working_dirs=[str(tmp_path)],
    )
    assert any(r.key == GUIDANCE_KEY for r in plain_result.records), (
        "the rebuilt middleware does not surface the managed record"
    )

    import asyncio
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)

    async def post(text):
        return None

    asyncio.run(runner.run_prompt(
        thread_id="t1", workspace_path=str(scratch),
        prompt="deploy checklist verify upgrade", resume_session_id=None,
        post_fn=post, platform=platform,
    ))

    assert scripted.requests, "the turn did not reach the provider"
    sent = scripted.text_sent()
    assert "deploy checklist verify upgrade" in sent, "the user turn did not reach the provider"
    assert "Background context from previous sessions" not in sent, (
        "AgentDB recall was injected despite unconfirmed exclusion"
    )
    assert INSTRUCTION not in sent
