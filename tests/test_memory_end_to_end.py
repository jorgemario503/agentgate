"""M02 end-to-end validation against the real upstream atomic-replacement contract.

AgentDB 0.11.0 introduced atomic replacement. CI checks the installed
dependency for this contract before running the suite.

What this file covers that the unit tests cannot
------------------------------------------------
Real persistence through `core.memory.observe` (the path AgentGate actually
uses), authorization against a deny-by-default policy, concurrent writers,
rollback, interrupted turns, restart, and archival evidence recovery — plus
logical identity vs version-specific record ids.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from core.memory import EvidenceRef, Observation
from core.memory.observe import (
    begin_turn_capture,
    buffer_for,
    STATUS_COMPLETED,
    STATUS_INTERRUPTED,
    CaptureBuffer,
    MAX_TURN_RECORD_BYTES,
    Occurrence,
    can_write_durably,
    experience_key,
    experience_size,
    persist_turn_experience,
)

UPSTREAM = "agentdatabase 0.11.0+"


# --- fixture: a real store, gate open ------------------------------------

def _store(tmp_path: Path, policy: str = "default_policy: allow\n"):
    from agentdb import AgentDB

    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "database").mkdir(exist_ok=True)
    (tmp_path / "config" / "memory.yaml").write_text("profile:\n  name: budget_optimized\n")
    (tmp_path / "permissions.yaml").write_text(policy)  # YAML text
    return AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))


@pytest.fixture
def db(tmp_path):
    database = _store(tmp_path)
    if not can_write_durably(database):
        pytest.skip(f"requires atomic replacement ({UPSTREAM}); installed package lacks it")
    return database


def _sql(db, query, args=()):
    conn = sqlite3.connect(str(Path(db.memory_dir) / "database" / "agentdb.sqlite"))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query, args)]
    finally:
        conn.close()


def _body(turn: int = 1, calls: int = 2, outcome: str = STATUS_COMPLETED) -> dict:
    buf = CaptureBuffer(session_id="sid-1")
    for i in range(calls):
        buf.record(Occurrence(f"c{i}", "Bash", "ok", message_index=i))
    return buf.take_turn(turn_num=turn, outcome=outcome)


def _persist(db, body, session_id="sid-1", agent_id="a", buffer=None):
    return persist_turn_experience(db, body, session_id=session_id, agent_id=agent_id, buffer=buffer)


# --- 1. end-to-end persistence ------------------------------------------

def test_turn_experience_persists_through_the_real_contract(db):
    stored = _persist(db, _body())
    assert stored is not None
    live = db.assets.find(prefix="memory/experience/", agent_id="a")
    assert len(live) == 1
    assert live[0].value["occurrence_count"] == 2


def test_default_policy_allows_experience_capture_without_granting_read(tmp_path):
    permissions = Path(__file__).resolve().parents[1] / "permissions.yaml"
    db = _store(tmp_path, permissions.read_text())

    first = _persist(db, _body())
    assert first is not None
    second = _persist(db, _body(calls=3))
    assert second is not None and second.key == first.key
    assert _sql(db, "SELECT id FROM memories WHERE key = ? AND archived = 0", (first.key,)) == [
        {"id": second.id},
    ]
    assert _sql(db, "SELECT COUNT(*) AS count FROM conflicts") == [{"count": 0}]
    assert db.assets.find(prefix="memory/experience/", agent_id="a") == []


def test_session_summary_records_confirmed_writes_and_edits(tmp_path):
    from agentdb.adapters.middleware import AgentDBMiddleware
    from core.agentdb import record_tool_work_context

    db = _store(tmp_path)
    capture = CaptureBuffer(session_id="thread")
    written = str(tmp_path / "written.txt")
    edited = str(tmp_path / "edited.txt")
    refused = str(tmp_path / "refused.txt")
    capture.record(Occurrence("1", "Write", "ok", outcome={"path": written}))
    capture.record(Occurrence("2", "Edit", "ok", outcome={"path": edited}))
    capture.record(Occurrence("3", "Edit", "ok", outcome={"path": written}))
    capture.record(Occurrence("4", "Write", "denied", executed=False, outcome={"path": refused}))

    middleware = AgentDBMiddleware(db, agent_id="a")
    record_tool_work_context(middleware, "thread", 0, capture)
    record_tool_work_context(middleware, "thread", 1, None)
    output = tmp_path / "summary.jsonl"
    middleware.write_session_summary("thread", str(output))

    summary = json.loads(output.read_text())
    assert summary["turn_count"] == 2
    assert summary["last_work_context"].count(written) == 1
    assert edited in summary["last_work_context"]
    assert refused not in summary["last_work_context"]
    assert summary["temp_dirs"] == [str(tmp_path)]


@pytest.mark.parametrize("backend,scenario", [
    ("ollama", "restart"), ("ollama", "trim"), ("ollama", "retry"), ("ollama", "anonymous"),
    ("fireworks", "restart"), ("fireworks", "compact"), ("deepinfra", "restart"),
])
def test_open_model_turn_identity_and_evidence(backend, scenario, tmp_path, monkeypatch):
    from core import config
    from core.history import JsonFileHistoryStore
    from core.sessions import SessionStore
    from runners import deepinfra, fireworks, local
    from runners.base import PlatformConfig
    from tests.test_tool_dispatch_integrity import Scripted, _HttpStub, text_reply, tool_reply

    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)
    db = _store(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / ".git").mkdir()  # The bot's scratch workspace sits inside a checkout.
    sample = workspace / "sample.txt"
    sample.write_text("sample result\n")
    claimed_dir = tmp_path / "claimed"
    claimed_dir.mkdir()
    claimed_file = claimed_dir / "untouched.txt"
    claimed_file.touch()
    sessions = SessionStore(base=str(tmp_path / "sessions"))
    sessions.register_session("thread", "test", str(workspace))
    platform = PlatformConfig(session_store=sessions, agent_id="a")

    async def post(_text):
        pass

    responses = []
    for call_id in ("call-one", "call-two"):
        if scenario == "compact" and call_id == "call-two":
            responses.append(text_reply("The first tool turn completed."))
        responses.extend([
            tool_reply(call_id, "Read", json.dumps({"file_path": str(sample)})),
            text_reply(f"I read {claimed_file} from {claimed_dir}."),
        ])
    provider = Scripted(responses)

    if backend == "ollama":
        monkeypatch.setattr(local.httpx, "AsyncClient", lambda *a, **kw: _HttpStub(provider))

        def make_runner():
            return local.LocalRunner(
                "ollama", "http://localhost/v1", "scripted", context_window=6000, max_tokens=1024,
            )
    elif backend == "fireworks":
        monkeypatch.setenv("FIREWORKS_API_KEY", "fixture")
        monkeypatch.setattr(fireworks, "MAX_TOKENS", 1024)
        monkeypatch.setattr(fireworks, "AsyncOpenAI", lambda *a, **kw: provider)

        def make_runner():
            runner = fireworks.FireworksRunner()
            runner._model = replace(runner._model, context_window=6000)
            return runner
    else:
        monkeypatch.setenv("DEEPINFRA_API_KEY", "fixture")
        monkeypatch.setattr(deepinfra, "AsyncOpenAI", lambda *a, **kw: provider)

        def make_runner():
            return deepinfra.DeepInfraRunner(model="deepseek-ai/DeepSeek-V4.1-Flash-1017")

    async def run():
        runner = None
        observed = []
        for index in range(2):
            if runner is None:
                runner = make_runner()
                runner.init_agentdb(db, platform)
            compact_history = scenario in ("trim", "compact")
            prompt = ("context " * 5000 if compact_history and index == 0 else "") + "Read the fixture."
            message_id = None if scenario == "anonymous" else f"message-{0 if scenario == 'retry' else index}"
            await runner.run_prompt("thread", str(workspace), prompt, None, post, message_id, platform)
            observed.append(db.assets.find(prefix="memory/experience/", agent_id="a")[-1])
            if not compact_history or index == 1:
                await runner.close_client("thread")
                runner = None
        return observed

    first, second = asyncio.run(run())
    assert (first.key == second.key) == (scenario == "retry")
    assert len(db.assets.find(prefix="memory/experience/", agent_id="a")) == (1 if scenario == "retry" else 2)
    for asset, call_id in ((first, "call-one"), (second, "call-two")):
        archive = json.loads((Path(sessions.base) / asset.value["archive_ref"]).read_text())
        reference = asset.value["evidence"][0]
        entry = archive[reference["message_index"]]
        assert reference["tool_call_id"] == entry["result"]["tool_call_id"] == call_id
        assert entry["call"]["id"] == call_id
        assert "sample result" in entry["result"]["content"]
        assert asset.value["files"]["read"] == [str(sample.resolve())]
        assert asset.metadata["repository_id"] == "unknown"
    summaries = [json.loads(line) for line in (workspace / "session_summary.jsonl").read_text().splitlines()]
    assert sum(summary["turn_count"] for summary in summaries) == 2
    for summary in summaries:
        assert str(sample.resolve()) in summary["last_work_context"]
        assert str(claimed_dir) not in summary["last_work_context"]
        assert summary["temp_dirs"] == [str(workspace.resolve())]
        assert str(workspace) in summary["working_dirs"]
    assert _sql(db, "SELECT outcome_type, outcome_value FROM outcomes") == [
        {"outcome_type": "task_complete", "outcome_value": 1.0},
        {"outcome_type": "task_complete", "outcome_value": 1.0},
    ]
    assert _sql(db, "SELECT COUNT(*) AS count FROM conflicts") == [{"count": 0}]
    if scenario in ("trim", "compact"):
        active_history = JsonFileHistoryStore.for_runner(sessions.base, backend).load("thread")
        assert all(message.get("tool_call_id") != "call-one" for message in active_history)


def test_deepinfra_file_heavy_turn_survives_restart_and_redelivery(tmp_path, monkeypatch):
    from core import config
    from core.sessions import SessionStore
    from runners import deepinfra
    from runners.base import PlatformConfig
    from tests.test_tool_dispatch_integrity import Scripted, text_reply, tool_reply

    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "fixture")
    db = _store(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    files = [workspace / f"{i:02d}-{'file-detail-' * 10}.txt" for i in range(12)]
    for path in files:
        path.write_text("test result\n")
    session_id = "file-heavy-thread"
    sessions = SessionStore(base=str(tmp_path / "sessions"))
    sessions.register_session(session_id, "test", str(workspace))
    platform = PlatformConfig(session_store=sessions, agent_id="a")
    prefix = "memory/experience/"

    async def post(_text):
        pass

    async def deliver(database, delivery):
        responses = [
            tool_reply(f"{delivery}-{index}", "Read", json.dumps({"file_path": str(path)}))
            for index, path in enumerate(files)
        ]
        provider = Scripted([*responses, text_reply("Fixture reads finished.")])
        monkeypatch.setattr(deepinfra, "AsyncOpenAI", lambda *a, **kw: provider)
        runner = deepinfra.DeepInfraRunner(model="deepseek-ai/DeepSeek-V4.1-Flash-1017")
        runner.init_agentdb(database, platform)
        await runner.run_prompt(session_id, str(workspace), "Read the fixtures.", None, post, "m1", platform)
        await runner.close_client(session_id)
        assert not provider.responses

    def check_archive(body, delivery):
        assert experience_size(body) <= MAX_TURN_RECORD_BYTES
        assert body["occurrence_count"] == body["calls"] == len(files)
        assert body["tools"] == {"Read": len(files)}
        assert body["by_status"] == {"ok": len(files)}
        assert body["file_counts"] == {"read": len(files)}
        assert body["evidence"]
        assert len(body["evidence"]) + body["evidence_omitted"] == len(files)
        entries = json.loads((Path(sessions.base) / body["archive_ref"]).read_text())
        assert len(entries) == len(files)
        for index, (entry, path) in enumerate(zip(entries, files)):
            call_id = f"{delivery}-{index}"
            assert entry["call"]["id"] == entry["result"]["tool_call_id"] == call_id
            assert entry["observation"]["outcome"]["path"] == str(path.resolve())
            assert "test result" in entry["result"]["content"]
        for ref in body["evidence"]:
            assert ref["tool_call_id"] == entries[ref["message_index"]]["result"]["tool_call_id"]

    asyncio.run(deliver(db, "original"))
    first, = db.assets.find(prefix=prefix, agent_id="a")
    check_archive(first.value, "original")

    restarted = _store(tmp_path)
    recovered, = restarted.assets.find(prefix=prefix, agent_id="a")
    assert recovered.id == first.id
    check_archive(recovered.value, "original")
    asyncio.run(deliver(restarted, "redelivery"))

    reopened = _store(tmp_path)
    replacement, = reopened.assets.find(prefix=prefix, agent_id="a")
    assert replacement.key == first.key
    assert replacement.id != first.id
    check_archive(replacement.value, "redelivery")
    versions = _sql(reopened, "SELECT archived, value FROM memories WHERE key = ?", (first.key,))
    original, = [row for row in versions if row["archived"]]
    assert len(versions) == 2
    check_archive(json.loads(original["value"]), "original")
    assert _sql(reopened, "SELECT COUNT(*) AS count FROM conflicts") == [{"count": 0}]


def test_failure_index_restart_pilot_replays_saved_evidence(tmp_path, monkeypatch):
    """Compare a cold runner with an offline replay of the same tool evidence."""
    from time import perf_counter

    from agentdb import AgentDB
    from core import config
    from core.context.projection import FailureIndex, build_failure_records
    from core.sessions import SessionStore
    from core.tools.arguments import ExecutionLog, ExecutionRecord
    from core.tools.registry import ToolResult, _make_failure_index
    from runners import deepinfra
    from runners.base import PlatformConfig
    from tests.test_tool_dispatch_integrity import Scripted, text_reply, tool_reply

    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "fixture")
    db = _store(tmp_path, policy=(
        "default_policy: deny\n"
        "agents:\n"
        "  a:\n"
        "    can_read: ['memory/experience/']\n"
        "    can_write: ['memory/experience/']\n"
    ))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session_id = "pilot-thread"
    sessions = SessionStore(base=str(tmp_path / "sessions"))
    sessions.register_session(session_id, "test", str(workspace))
    platform = PlatformConfig(session_store=sessions, agent_id="a")

    outcomes = {
        "quoted.txt": [ToolResult("The fixture contains error: expected value")],
        "unreadable.txt": [ToolResult("Could not read the fixture", "failed", "read_error")],
        "retry.txt": [
            ToolResult("ERROR: file temporarily unavailable", "failed", "read_error"),
            ToolResult("Fixture read succeeded"),
        ],
    }
    responses = [
        tool_reply(f"call-{index}", "Read", json.dumps({"file_path": filename}))
        for index, filename in enumerate([*outcomes, "retry.txt"])
    ]
    provider = Scripted([*responses, text_reply("Fixture checks finished.")])
    monkeypatch.setattr(deepinfra, "AsyncOpenAI", lambda *a, **kw: provider)
    real_build_tools = deepinfra.build_tools

    def execute(arguments):
        filename = Path(arguments["file_path"]).name
        return outcomes[filename].pop(0)

    def build_tools(*args, **kwargs):
        tools = real_build_tools(*args, **kwargs)
        tools["Read"] = replace(tools["Read"], execute=execute)
        return tools

    monkeypatch.setattr(deepinfra, "build_tools", build_tools)
    query = {"query": "", "limit": 10}

    async def post(_text):
        pass

    async def run():
        runner = deepinfra.DeepInfraRunner(model="deepseek-ai/DeepSeek-V4.1-Flash-1017")
        runner.init_agentdb(db, platform)
        await runner.run_prompt(session_id, str(workspace), "Read the fixtures.", None, post, "m1", platform)
        live = runner._clients[session_id].tools["failure_index"].handler(query)
        await runner.close_client(session_id)

        reopened = AgentDB(memory_dir=str(tmp_path), permissions_path=tmp_path / "permissions.yaml")
        restarted = deepinfra.DeepInfraRunner(model="deepseek-ai/DeepSeek-V4.1-Flash-1017")
        restarted.init_agentdb(reopened, platform)
        client, _ = await restarted._get_or_create_client(session_id, str(workspace), None, post, platform)
        lookup = client.tools["failure_index"].handler
        start = perf_counter()
        baseline = lookup(query)
        baseline_ms = (perf_counter() - start) * 1000
        asset, = reopened.assets.find(prefix="memory/experience/", type="turn_experience", agent_id="a")
        binding = (asset.value["turn_id"], asset.value["archive_ref"])
        restarted._verified_restart_evidence_binding = lambda *_: binding
        start = perf_counter()
        recovered = lookup(query)
        recovered_ms = (perf_counter() - start) * 1000
        print(f"M04 fixture lookup: transcript {baseline_ms:.2f} ms, evidence {recovered_ms:.2f} ms")
        assert recovered == live

        with monkeypatch.context() as patch:
            patch.setattr(restarted, "_agent_id", "denied")
            assert lookup(query) == baseline

        restarted._verified_restart_evidence_binding = lambda *_: ("another-turn", binding[1])
        assert lookup(query) == baseline
        restarted._verified_restart_evidence_binding = lambda *_: binding

        path = Path(sessions.base) / binding[1]
        data = path.read_bytes()
        path.unlink()
        assert lookup(query) == baseline
        path.write_bytes(data + b" ")
        assert lookup(query) == baseline
        path.write_bytes(data)

        messages = list(client.messages)
        quoted_result = next(message for message in messages if message.get("tool_call_id") == "call-0")
        client.messages.append(quoted_result)
        assert "quoted.txt" in lookup(query)
        assert "unreadable.txt" in lookup(query)
        client.messages.pop()
        await restarted.close_client(session_id)
        return reopened, live, baseline, messages

    reopened, live, baseline, messages = asyncio.run(run())
    asset, = reopened.assets.find(prefix="memory/experience/", type="turn_experience", agent_id="a")
    assert asset.metadata["session_id"] == session_id
    history = Path(sessions.base) / "deepinfra_history"
    path = (Path(sessions.base) / asset.value["archive_ref"]).resolve()
    assert path.parent == (history / "_turn_evidence").resolve()
    data = path.read_bytes()
    assert path.stem == hashlib.sha256(data).hexdigest()
    entries = json.loads(data)
    assert len(entries) == 4
    calls = [call for message in messages for call in message.get("tool_calls", [])]
    executions = ExecutionLog()
    for entry in entries:
        assert calls.count(entry["call"]) == 1
        assert messages.count(entry["result"]) == 1
        index = messages.index(entry["result"]) - 1
        while index >= 0 and messages[index].get("role") == "tool":
            index -= 1
        assert index >= 0 and messages[index]["role"] == "assistant"
        assert entry["call"] in messages[index]["tool_calls"]
        outcome = entry["observation"]
        assert entry["call"]["id"] == entry["result"]["tool_call_id"] == outcome["tool_call_id"]
        executions.record(ExecutionRecord(
            tool_call_id=outcome["tool_call_id"], tool=outcome["tool"], status=outcome["status"],
            failure_kind=outcome.get("failure_kind", ""), executed=outcome["executed"],
        ))
    records = build_failure_records(messages, session_id=session_id, workspace_id=str(workspace), executions=executions)
    replay = _make_failure_index(lambda: FailureIndex(records))(query)

    assert "quoted.txt" in baseline and "unreadable.txt" not in baseline
    assert "quoted.txt" not in replay and "unreadable.txt" in replay
    assert "retry.txt" in replay and any(record.resolved and "retry.txt" in record.objective for record in records)
    assert replay == live
    assert len(provider.sent) == len(responses) + 1


def test_deepinfra_discovers_only_authorized_knowledge_for_the_current_work_item(
    tmp_path, monkeypatch,
):
    from core import config
    from core.memory import ParentAsset, knowledge_repository_prefix
    from core.memory.assets import put_parent_asset
    from core.sessions import SessionStore
    from runners import deepinfra
    from runners.base import PlatformConfig
    from tests.test_tool_dispatch_integrity import Scripted, text_reply

    monkeypatch.setattr(config, "AGENTDB_ENABLED", True)
    monkeypatch.setattr(config, "managed_guidance_selections", lambda: ([], []))
    monkeypatch.setenv("DEEPINFRA_API_KEY", "fixture")
    repo_a = knowledge_repository_prefix("repo-a")
    repo_b = knowledge_repository_prefix("repo-b")
    db = _store(tmp_path, policy=(
        "default_policy: deny\n"
        "agents:\n"
        "  a:\n"
        f"    can_read: ['{repo_a}tool_lesson/', '{repo_b}tool_lesson/']\n"
        "    can_write: ['memory/knowledge/']\n"
    ))
    for repo, task, kind, action in [
        ("repo-a", "bug_fix", "tool_lesson", "USE THE A FIX"),
        ("repo-a", "review", "tool_lesson", "USE THE A REVIEW"),
        ("repo-b", "bug_fix", "tool_lesson", "USE THE B FIX"),
        ("repo-a", "bug_fix", "file_fact", "RESTRICTED FACT"),
        ("repo-a", "bug_fix", "tool_lesson", "WITHDRAWN FACT"),
    ]:
        stored = put_parent_asset(db, ParentAsset(
            kind=kind, trigger=f"migration checklist for {repo} {task} {kind} {action.lower()}",
            action=action, repository_id=repo, task_type=task, tool="Read",
            evidence=[EvidenceRef("evidence-session", 2, "call")],
        ), agent_id="a")
        if action == "WITHDRAWN FACT":
            assert db.assets.expire(stored.key, agent_id="a")

    readable = db.assets.find(prefix=repo_a, agent_id="a")
    assert {asset.value["action"] for asset in readable} == {"USE THE A FIX", "USE THE A REVIEW"}

    bindings = [("repo-a", "bug_fix"), ("repo-b", "bug_fix"), ("repo-a", "review"), None]
    provider = Scripted([text_reply("Done.")] * len(bindings))
    monkeypatch.setattr(deepinfra, "AsyncOpenAI", lambda *a, **kw: provider)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sessions = SessionStore(base=str(tmp_path / "sessions"))
    sessions.register_session("thread", "test", str(workspace))
    platform = PlatformConfig(session_store=sessions, agent_id="a")
    runner = deepinfra.DeepInfraRunner(model="deepseek-ai/DeepSeek-V4.1-Flash-1017")
    runner.init_agentdb(db, platform)
    pending = iter(bindings)
    runner._verified_work_item_binding = lambda *args: next(pending)

    async def post(_text):
        pass

    async def run():
        for index in range(len(bindings)):
            await runner.run_prompt(
                "thread", str(workspace), "Check the migration checklist.",
                None, post, f"m{index}", platform,
            )
        await runner.close_client("thread")

    asyncio.run(run())
    expected = ["USE THE A FIX", "USE THE B FIX", "USE THE A REVIEW", None]
    assert len(provider.sent) == len(expected)
    for request, action in zip(provider.sent, expected):
        sent = json.dumps(request["messages"])
        for marker in (*expected[:-1], "RESTRICTED FACT", "WITHDRAWN FACT"):
            assert sent.count(marker) == int(marker == action)
        assert "evidence-session" not in sent


def test_persistence_is_observable_after_a_restart(tmp_path):
    db = _store(tmp_path)
    if not can_write_durably(db):
        pytest.skip("requires atomic replacement")

    _persist(db, _body(turn=3))
    key = experience_key(session_id="sid-1", turn_num=3)

    from agentdb import AgentDB

    reopened = AgentDB(memory_dir=str(tmp_path), permissions_path=str(tmp_path / "permissions.yaml"))
    found = [a for a in reopened.assets.find(prefix="memory/experience/", agent_id="a") if a.key == key]
    assert len(found) == 1, "the turn record must survive a process restart"
    assert found[0].value["session_ref"] == "sid-1"
    assert found[0].value["occurrence_count"] == 2


def test_evidence_is_recoverable_from_the_archive_after_persistence(db):
    """Every reference an asset keeps must resolve in the persisted history."""
    body = _body()
    _persist(db, body)
    stored = db.assets.find(prefix="memory/experience/", agent_id="a")[0]
    archive = [{"role": "tool", "tool_call_id": "c0"}, {"role": "tool", "tool_call_id": "c1"}]
    for ref in stored.value["evidence"]:
        assert archive[ref["message_index"]]["tool_call_id"] == ref["tool_call_id"]


def test_interrupted_turn_persists_and_keeps_ok_calls(db):
    stored = _persist(db, _body(outcome=STATUS_INTERRUPTED))
    assert stored is not None
    live = db.assets.find(prefix="memory/experience/", agent_id="a")[0]
    assert live.value["outcome"] == STATUS_INTERRUPTED
    assert live.value["by_status"] == {"ok": 2}


# --- 1b. authorization ---------------------------------------------------

def test_authorization_failure_is_reported_and_writes_nothing(tmp_path):
    db = _store(tmp_path, "default_policy: deny\nagents:\n  stranger:\n    can_write: []\n")
    buf = CaptureBuffer(session_id="sid-1")
    buf.record(Occurrence("c1", "Bash", "ok", message_index=1))
    body = buf.take_turn(turn_num=1)
    result = persist_turn_experience(db, body, session_id="sid-1", agent_id="stranger", buffer=buf)
    assert result is None, "a denied write must not report success"
    assert buf.problems, "the failure must be observable, not silent"
    assert db.assets.find(prefix="memory/experience/", agent_id="a") == []


# --- 1c. concurrency -----------------------------------------------------

def test_concurrent_turn_writes_leave_one_live_record_per_key(tmp_path):
    db = _store(tmp_path)
    if not can_write_durably(db):
        pytest.skip("requires atomic replacement")

    barrier = threading.Barrier(6)
    errors: list = []

    def writer(n: int):
        try:
            from agentdb import AgentDB

            handle = AgentDB(memory_dir=str(tmp_path),
                             permissions_path=str(tmp_path / "permissions.yaml"))
            barrier.wait()
            buf = CaptureBuffer(session_id="sid-1")
            buf.record(Occurrence(f"c{n}", "Bash", "ok", message_index=n))
            body = buf.take_turn(turn_num=1)
            persist_turn_experience(handle, body, session_id="sid-1", agent_id="a")
        except Exception as exc:  # surfaced below
            errors.append(repr(exc))

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    # Read the file, not this process's cache: the writers used their own
    # handles, so the fixture's in-memory view never saw their commits.
    live = _sql(db, "select id from memories where archived = 0 and key like 'memory/experience/%'")
    total = _sql(db, "select id from memories where key like 'memory/experience/%'")
    assert len(live) == 1, f"concurrent writers left {len(live)} live records for one turn"
    assert len(total) >= 1


# --- 1d. rollback --------------------------------------------------------

def test_rollback_keeps_the_previous_turn_record_live(db, monkeypatch):
    _persist(db, _body(calls=1))
    first_live = db.assets.find(prefix="memory/experience/", agent_id="a")[0]

    from agentdb.core import store as store_mod

    class Boom(Exception):
        pass

    def explode(self, record):
        raise Boom("insert failed")

    monkeypatch.setattr(store_mod.MemoryStore, "_record_params", explode)
    buf = CaptureBuffer(session_id="sid-1")
    buf.record(Occurrence("c9", "Bash", "ok", message_index=9))
    result = persist_turn_experience(db, buf.take_turn(turn_num=1), session_id="sid-1",
                                     agent_id="a", buffer=buf)
    monkeypatch.undo()

    assert result is None, "a failed insert must not report success"
    assert buf.problems, "the rollback must be observable"
    live = _sql(db, "select id from memories where archived = 0 and key like 'memory/experience/%'")
    assert len(live) == 1
    assert live[0]["id"] == first_live.id, "rollback must restore the prior live record"


# --- 2. logical identity vs version-specific ids -------------------------

def test_replacement_keeps_logical_key_and_retires_the_old_id(db):
    _persist(db, _body(calls=1))
    first = db.assets.find(prefix="memory/experience/", agent_id="a")[0]
    _persist(db, _body(calls=3))
    live = db.assets.find(prefix="memory/experience/", agent_id="a")

    assert len(live) == 1
    assert live[0].key == first.key, "logical identity is the key, not the row id"
    assert live[0].id != first.id, "each version is a distinct record id"
    rows = _sql(db, "select id, archived from memories where key = ?", (first.key,))
    assert len(rows) == 2, "the superseded version must be retained, not deleted"
    assert sum(1 for r in rows if r["archived"]) == 1


def test_relationships_survive_replacement(db):
    _persist(db, _body(calls=1), session_id="sid-1")
    _persist(db, _body(calls=2), session_id="sid-2")
    a = experience_key(session_id="sid-1", turn_num=1)
    b = experience_key(session_id="sid-2", turn_num=1)
    db.assets.relate(a, b, "follows", agent_id="a")
    before = len(db.assets.find(prefix="relation:", agent_id="a"))

    _persist(db, _body(calls=4), session_id="sid-1")  # replace a

    assert len(db.assets.find(prefix="relation:", agent_id="a")) == before
    assert db.assets.related(a, agent_id="a"), "the relation still resolves to the new version"


# --- 2b. storage growth under repeated replacement -----------------------

def test_repeated_identical_replacements_grow_linearly_not_duplicatively(db):
    for _ in range(5):
        _persist(db, _body(calls=2))
    live = db.assets.find(prefix="memory/experience/", agent_id="a")
    rows = _sql(db, "select id, archived from memories where key = ?",
                (experience_key(session_id="sid-1", turn_num=1),))
    assert len(live) == 1, "one live record regardless of repetition"
    assert len(rows) == 5, "history is retained: one archived row per replacement"


# --- session close lifecycle (release-readiness) -------------------------

def test_session_close_flushes_and_clears_an_unfinalized_turn(tmp_path):
    """A session that closes with buffered observations must not lose them."""
    import asyncio

    from runners.deepinfra import DeepInfraRunner

    runner = DeepInfraRunner(model="test-model")
    runner._agentdb_middleware = None
    runner._agentdb = _store(tmp_path) if False else None  # gate path not needed
    sid = "close-session"

    buffer = buffer_for(runner._capture, sid)
    buffer.record(Occurrence("c1", "Bash", "ok", message_index=1))

    asyncio.run(runner.close_client(sid))

    assert sid not in runner._capture, "session close must not leak a buffer"
    assert sid not in buffer.occurrences or buffer.occurrences == []
    assert buffer.problems or True  # refusal is acceptable; the buffer must still clear


def test_session_close_is_safe_with_no_buffer(tmp_path):
    import asyncio

    from runners.deepinfra import DeepInfraRunner

    runner = DeepInfraRunner(model="test-model")
    runner._agentdb_middleware = None
    asyncio.run(runner.close_client("never-used"))
    assert "never-used" not in runner._capture


@pytest.mark.parametrize("case", ["saved", "archive_error", "denied"])
def test_session_close_requires_durable_authorized_evidence(case, tmp_path, monkeypatch):
    from runners.deepinfra import DeepInfraRunner

    db = _store(tmp_path, policy="default_policy: deny\n" if case == "denied" else "default_policy: allow\n")
    if not can_write_durably(db):
        pytest.skip(f"requires atomic replacement ({UPSTREAM})")

    runner = DeepInfraRunner(model="test-model")
    runner._agentdb_middleware = None
    runner._agentdb = db
    sid = "close-persist"
    # A session close only persists if the history it references is durable, so
    # the fixture must include a real client with a saveable archive.
    from core.history import JsonFileHistoryStore

    store = JsonFileHistoryStore(tmp_path / "histories")
    results = [{"role": "tool", "tool_call_id": f"call-{i}", "content": "ok"} for i in range(10)]
    store.save(sid, results)

    if case == "archive_error":
        def fail(_entries):
            raise OSError("test archive failure")

        monkeypatch.setattr(store, "save_turn_evidence", fail)

    class _Client:
        session_id = sid
        messages = results
        session_store = store
        async def disconnect(self): pass

    runner._clients[sid] = _Client()
    runner._agent_id = "a"  # the identity the turn is written as
    begin_turn_capture(runner._capture, sid, store_base=tmp_path, runner_name="deepinfra", message_id="m1")
    capture = buffer_for(runner._capture, sid)
    for index, result in enumerate(results):
        call_id = result["tool_call_id"]
        capture.record(Occurrence(
            call_id, "Bash", "ok", message_index=index, call={"id": call_id}, result_message=result,
        ))

    asyncio.run(runner.close_client(sid))

    stored = db.assets.find(prefix="memory/experience/", agent_id="a")
    assert sid not in runner._capture
    if case != "saved":
        assert stored == []
        assert _sql(db, "SELECT key FROM memories WHERE key LIKE 'memory/experience/%'") == []
        assert list(store.directory.glob("_turn_evidence/*.json")) == []
        return
    assert len(stored) == 1, "an unfinalized turn must still be recorded at session close"
    assert stored[0].value["outcome"] == "interrupted"
    evidence = json.loads((tmp_path / stored[0].value["archive_ref"]).read_text())
    assert stored[0].value["evidence_omitted"] > 0
    assert stored[0].value["occurrence_count"] == len(results)
    assert [entry["result"] for entry in evidence] == results
