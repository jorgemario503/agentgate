"""Standalone DeepInfra runner using the OpenAI-compatible chat API. Requires openai."""
from __future__ import annotations

import asyncio
import fnmatch
import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter, time
from typing import Any, Awaitable, Callable, Optional
from openai import AsyncOpenAI

import core.approvals as approvals
from core.tool_policy import resolve_tool_approval
import core.config as _cfg
from core.config import (
    ADDITIONAL_DIRS,
    BLOCKED_PATTERNS,
    CLAUDE_SETTINGS,
    SDK_ALLOWED_TOOLS,
)
from core.agentdb import AgentDBSurface, prune_session_directories, record_tool_work_context
from core.context.cache_key import cache_key_kwargs, retry_without_cache_key
from core.context.budget import ContextBudgetExceeded
from core.context.projection import ProjectionPolicy, project, smallest_fitting_level
from core.history import JsonFileHistoryStore
from core.handoff.usage import InferenceAttempt, normalize_usage, safe_emit
from core.memory.assets import discover_parent_assets
from core.memory.observe import begin_turn_capture, flush_turn_experience, observe_tool_call
from core.prompts import (
    apply_system_prompt,
    build_summary_prompt,
    build_system_prompt,
)
from core.injection import build_turn_injections
from core.sessions import SessionState, classify_session
from core.providers import settings_for
from core.reasoning import (
    build_request_kwargs,
    classify_outcome as classify_reasoning_outcome,
    extract_reasoning_content,
    resolve as resolve_reasoning,
)
from core.tools.registry import Tool, ToolResult, build_tools
from core.tools.arguments import (
    ExecutionLog,
    ExecutionRecord,
    RepeatTracker,
    FailureSignature,
    TEXT_ONLY_STATUS,
    classify_outcome,
    error_text,
    operation_identity,
    parse_arguments,
    prepare_arguments,
)
from core.skills import (
    SkillSession, skills_context_from_config,
    is_skill_read_tool, record_activation_from_result,
    recommend, build_recommendation_nudge,
    restoration_message, resolve_invocation,
)
from runners.base import (
    PlatformConfig, TaskInterrupted, check_blocked,
    _describe_ask_user_question, _resolve_ask_user_answer, _describe_tool_call,
)
from runners.open_model_response import completion_rejection, malformed_reply_kind
from runners.deepinfra_history import request_history
from runners.deepinfra_diagnostics import (
    RequestAttempt, SendCounter, completion_usage, emit_leak_event, leak_event, request_evidence,
)

def _cfg_repo_map_enabled() -> bool:
    import core.config as _c
    return bool(getattr(_c, "REPO_MAP_ENABLED", False))


def _cfg_tool_compression_enabled() -> bool:
    """Whether native tool-result compression is enabled (read lazily)."""
    import core.config as _c
    return bool(_c.TOOL_COMPRESSION_ENABLED)


def _skills_context():
    """Build the shared skills context from config (OFF by default).

    Delegates to core.skills so the runners and the startup banner build the
    identical context from the identical settings.
    """
    import core.config as _c
    return skills_context_from_config(_c)


# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ModelSpec:
    name: str
    model_id: str
    context_window: int | None


# All provider configuration comes from core.providers (single source of truth).
_SETTINGS = settings_for("deepinfra")

TEMPERATURE = _SETTINGS.temperature
MAX_TOKENS = _SETTINGS.max_tokens
DEFAULT_CONTEXT_WINDOW = _SETTINGS.context_window


#: Substrings that identify a provider CONTEXT-LIMIT rejection specifically.
#: Deliberately narrow: an unrelated HTTP 400 (bad model, malformed payload,
#: permissions) must never be treated as a context problem and retried.
_CONTEXT_LIMIT_MARKERS = (
    "maximum context length",
    "context length",
    "context_length_exceeded",
    "reduce the length of the messages",
    "too many tokens",
    "exceeds the maximum",
)


def _is_context_limit_error(exc: BaseException) -> bool:
    """True only for a provider rejection about context size.

    Matches the message body and, where present, the provider's structured
    error ``code``. Anything else is not a context error.
    """
    for attr in ("code", "type"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value == "context_length_exceeded":
            return True
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            if error.get("code") == "context_length_exceeded":
                return True
            text = str(error.get("message", ""))
            if any(m in text.lower() for m in _CONTEXT_LIMIT_MARKERS):
                return True
    message = str(exc).lower()
    return any(marker in message for marker in _CONTEXT_LIMIT_MARKERS)


def resolve_model(value: str | None) -> ModelSpec:
    raw = (value or settings_for("deepinfra").model or "").strip()
    if not raw:
        raise ValueError("Set DEEPINFRA_MODEL or provide --model")
    return ModelSpec(raw, raw, DEFAULT_CONTEXT_WINDOW)


# ---------------------------------------------------------------------------
# History trimming / compaction
# ---------------------------------------------------------------------------

TOKEN_CHAR_RATIO = 3.5
HISTORY_RESERVE_TOKENS = 2000
SUMMARY_MODEL_ID = _SETTINGS.summary_model or ""
SUMMARY_MAX_TOKENS = _SETTINGS.summary_max_tokens
SUMMARY_TEMPERATURE = _SETTINGS.summary_temperature
SUMMARY_CHUNK_CHARS = _SETTINGS.summary_chunk_chars
COMPACT_TRIGGER_RATIO = 0.7

#: Maximum auxiliary summarisation requests in flight at once. Bounds
#: concurrent expenditure and avoids provider rate-limit bursts.
AUX_MAX_CONCURRENCY = 3
#: How many times a provider-reported context-limit rejection may be retried
#: with a stronger reduction. Strictly bounded: each attempt is re-measured.
CLM_RECOVERY_ATTEMPTS = 2
#: Maximum chunks one oversized tool result may be split into. Beyond this the
#: remainder is archived and explicitly reported as not summarised, rather than
#: silently queued.
AUX_MAX_CHUNKS = 8
COMPACT_TARGET_RATIO = 0.5

def _estimate_tokens(obj: Any) -> int:
    return max(1, int(len(json.dumps(obj)) / TOKEN_CHAR_RATIO))

def _render_turns_for_summary(turns: list[list[dict]]) -> str:
    lines: list[str] = []
    for turn in turns:
        for m in turn:
            role = m.get("role")
            if role == "user":
                lines.append(f"User: {m.get('content', '')}")
            elif role == "assistant":
                if m.get("tool_calls"):
                    names = ", ".join(tc["function"]["name"] for tc in m["tool_calls"])
                    lines.append(f"Assistant: [called tool(s): {names}]")
                    if m.get("content"):
                        lines.append(f"Assistant: {m['content']}")
                else:
                    lines.append(f"Assistant: {m.get('content', '')}")
            elif role == "tool":
                lines.append(f"Tool result: {(m.get('content') or '')[:500]}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Session persistence
# ---------------------------------------------------------------------------

class SessionStore(ABC):
    @abstractmethod
    def load(self, session_id: str) -> list[dict]: ...
    @abstractmethod
    def save(self, session_id: str, messages: list[dict]) -> None: ...


class JsonFileSessionStore(JsonFileHistoryStore, SessionStore):
    """Persisted message history for one runner (see core.history)."""

    def __init__(self, directory: str | Path = "./di_sessions"):
        JsonFileHistoryStore.__init__(self, directory=directory)


# ---------------------------------------------------------------------------
# Message types (mimic claude_agent_sdk shapes for isinstance checks)
# ---------------------------------------------------------------------------

@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    id: str
    name: str
    input: dict


@dataclass
class AssistantMessage:
    content: list


@dataclass
class ResultMessage:
    session_id: str
    is_error: bool = False
    result: Optional[str] = None


@dataclass
class PermissionResultAllow:
    pass


@dataclass
class PermissionResultDeny:
    message: str = ""


# ---------------------------------------------------------------------------
# Tool registry — the 8 tools live in core/tools/registry.py (shared by all
# open-model runners). Only the provider caps are runner-specific:
# ---------------------------------------------------------------------------
_OUTPUT_CAP = settings_for("deepinfra").tool_output_cap
_BASH_TIMEOUT_SECONDS = settings_for("deepinfra").bash_timeout_seconds


_ALWAYS_ALLOW_TOOLS = {"lookup_directory", "remember_directory"}


# ---------------------------------------------------------------------------
# Permission engine — reimplements settings.json fast-path
# ---------------------------------------------------------------------------

_PATH_FIELD = {
    "Read": "file_path", "Write": "file_path", "Edit": "file_path",
    "MultiEdit": "file_path", "Glob": "path", "Grep": "path",
}

_RULE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\((.*)\)$")


def _rule_target(tool_name: str, input_data: dict) -> str:
    if tool_name == "Bash":
        return input_data.get("command", "") or ""
    field = _PATH_FIELD.get(tool_name)
    return (input_data.get(field, "") or "") if field else ""


def _match_rule(rule: str, tool_name: str, input_data: dict) -> bool:
    m = _RULE_RE.match(rule.strip())
    if not m:
        return rule.strip() == tool_name
    rule_tool, spec = m.group(1), m.group(2)
    if rule_tool != tool_name:
        return False
    return fnmatch.fnmatch(_rule_target(tool_name, input_data).strip(), spec.strip())


def permission_decision(tool_name: str, input_data: dict) -> str:
    """Return 'allow' | 'deny' | 'ask'. Deny wins over allow."""
    perms = CLAUDE_SETTINGS.get("permissions", {})
    if any(_match_rule(r, tool_name, input_data) for r in perms.get("deny", [])):
        return "deny"
    if tool_name in _ALWAYS_ALLOW_TOOLS:
        return "allow"
    if tool_name in SDK_ALLOWED_TOOLS:
        return "allow"
    if any(_match_rule(r, tool_name, input_data) for r in perms.get("allow", [])):
        return "allow"
    return "ask"


# ---------------------------------------------------------------------------
# DeepInfraAgentClient
# ---------------------------------------------------------------------------

CanUseTool = Callable[[str, dict], Awaitable[Any]]

def _safe_json_args(raw: Optional[str]) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


class DeepInfraAgentClient:
    def __init__(
        self,
        model: str,
        api_key: Optional[str] = None,
        tools: Optional[dict[str, Tool]] = None,
        system_prompt: Optional[str] = None,
        can_use_tool: Optional[CanUseTool] = None,
        session_id: Optional[str] = None,
        session_store: Optional[SessionStore] = None,
        max_tool_iterations: int = settings_for("deepinfra").max_tool_iterations,
        context_window: int | None = DEFAULT_CONTEXT_WINDOW,
        on_compact: Optional[Callable[[str], None]] = None,
        tool_pipeline=None,
        skills_context=None,
        skill_session=None,
        usage_sink=None,
        capture_store=None,
        diagnostic_sink: Callable[[str, str, dict], None] | None = None,
    ):
        self.model = model
        self.context_window = context_window
        self._usage_sink = usage_sink
        self._diagnostic_sink = diagnostic_sink
        # Description of the request attempt that produced the most recent
        # completion, set by ``_call_deepinfra``. ``None`` until a call returns;
        # the leak diagnostic reads it to name the attempt that actually won.
        self._last_request_attempt: RequestAttempt | None = None
        self._last_recovery: dict | None = None
        self._diagnostic_turn_id: str | None = None
        self._diagnostic_message_id: str | None = None
        self.temperature = TEMPERATURE
        self.max_tokens = MAX_TOKENS
        settings = settings_for("deepinfra")
        api_key = api_key or settings.api_key
        if not api_key:
            raise ValueError("Set DEEPINFRA_API_KEY or pass api_key=")
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=settings.base_url or "https://api.deepinfra.com/v1/openai",
        )
        self.tools = tools if tools is not None else {}
        self.system_prompt = system_prompt
        self.can_use_tool = can_use_tool
        # Reasoning: level is per-thread and set via the /reasoning command.
        self._thread_id = session_id or ""
        self._reasoning = None
        self.session_id = session_id or str(uuid.uuid4())
        self.session_store: SessionStore = session_store or JsonFileSessionStore()
        self.max_tool_iterations = max_tool_iterations
        self.messages: list[dict] = []
        self._ephemeral_context: Optional[str] = None
        self.on_compact = on_compact
        self._tool_pipeline = tool_pipeline
        # F3: consecutive-equivalent-failure tracker.
        self._repeat_tracker = RepeatTracker()
        # F4: structured execution records, separate from messages.
        self._executions = ExecutionLog()
        # SPEC-007 M02: the runner's per-session capture buffers, injected at
        # construction so observation and turn persistence share one object.
        # Shared by reference: the runner owns the store and flushes it at
        # finalize; a copy here would silently split observation from persistence.
        self._capture: dict[str, object] = (
            capture_store if capture_store is not None else {}
        )
        # Archival store for raw tool results, independent of the optional
        # compression pipeline. Set by the runner at construction; None here so
        # a directly-constructed client degrades to "no archival claim" rather
        # than a false one.
        self._artifact_store = None
        # Open-model skills (OFF by default); see runners/local.py.
        self._skills_context = skills_context
        self._skill_session = skill_session
        # CLM: the resolved per-model budget and the projection policy. Both
        # default to None/inert so an unaffected call site behaves exactly as
        # before; _get_or_create_client always supplies them in production.
        self._budget = None
        self._projection_policy = ProjectionPolicy()
        self._workspace_id = ""
        self._last_budget_report = None
        self._skill_turn = 0
        self._explicit_skill_message = None

    async def connect(self) -> None:
        self.messages = apply_system_prompt(
            self.session_store.load(self.session_id), self.system_prompt
        )

    async def query(self, prompt: str, ephemeral_context: Optional[str] = None,
                    explicit_skill_message: Optional[dict] = None,
                    *, message_id: str | int | None = None) -> None:
        # A new user turn gets a fresh retry budget. The F3 tracker is created
        # once per client and reset only by a *success*, so a turn that ended at
        # the limit left the counter sitting on it. The next turn then began
        # already exhausted: its first failure tripped the guard and the model
        # got no retry at all — for the rest of the session. The bound is meant
        # to stop one turn spiralling, not to ration attempts across a
        # conversation.
        self._repeat_tracker = RepeatTracker()
        capture = self._capture.get(self.session_id)
        self._diagnostic_turn_id = getattr(capture, "turn_id", None) or uuid.uuid4().hex
        self._diagnostic_message_id = str(message_id) if message_id is not None else None
        self.messages.append({"role": "user", "content": prompt})
        self._ephemeral_context = ephemeral_context
        # Explicit //skill body is a lower-trust user message (spec §5), added
        # after the task so normal lifecycle rules apply — never a system role.
        self._explicit_skill_message = explicit_skill_message
        if explicit_skill_message is not None:
            self.messages.append(explicit_skill_message)
        self._skill_turn += 1

    def _trim_history(self) -> None:
        if self.context_window is None:
            return
        system_msg = None
        rest = self.messages
        if rest and rest[0].get("role") == "system":
            system_msg, rest = rest[0], rest[1:]
        turns: list[list[dict]] = []
        for m in rest:
            if m.get("role") == "user" or not turns:
                turns.append([m])
            else:
                turns[-1].append(m)
        if not turns:
            return
        ephemeral_tokens = _estimate_tokens({"content": self._ephemeral_context}) if self._ephemeral_context else 0
        if self.context_window is None:
            return 100_000
        budget = max(self.context_window - (self.max_tokens or 0) - HISTORY_RESERVE_TOKENS - ephemeral_tokens, (self.max_tokens or 0))
        kept = [turns[-1]]
        used = (_estimate_tokens(system_msg) if system_msg else 0) + _estimate_tokens(turns[-1])
        dropped = 0
        for turn in reversed(turns[:-1]):
            cost = _estimate_tokens(turn)
            if used + cost > budget:
                dropped += 1
                continue
            kept.insert(0, turn)
            used += cost
        if dropped:
            print(f"[deepinfra] trimmed {dropped} oldest turn(s) from session {self.session_id}")
        self.messages = ([system_msg] if system_msg else []) + [m for turn in kept for m in turn]

    def skills_recommendation(self, user_request: str) -> str:
        """Mode B: short volatile nudge to read a likely skill (never a body)."""
        if self._skills_context is None or not self._skills_context.enabled:
            return ""
        if self._skills_context.mode != "recommend":
            return ""
        recs = recommend(self._skills_context.catalog, user_request=user_request)
        return build_recommendation_nudge(recs)

    def _skill_reactivation_messages(self) -> list[dict]:
        """At most one lower-trust restore message for a trimmed active skill.

        Only within the same task the skill was activated in. Delivered as a
        USER-role labeled message (spec §5), never as system.
        """
        if self._skill_session is None or self._skills_context is None:
            return []
        blocks = self._skill_session.reactivation_block(
            self.messages, self._skills_context.catalog, self._skill_turn
        )
        if not blocks:
            return []
        name = self._skill_session.last_reactivated_name or "skill"
        return [restoration_message(name, blocks)]

    def _build_outgoing_messages(self) -> list[dict]:
        messages = list(self.messages)
        skill_msgs = self._skill_reactivation_messages()
        if skill_msgs or self._ephemeral_context:
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") == "user":
                    for m in reversed(skill_msgs):
                        messages.insert(i, m)
                    if self._ephemeral_context:
                        messages.insert(i, {"role": "system", "content": self._ephemeral_context})
                    break
        return messages

    def _enforce_context_budget(self, outgoing: list[dict], *, snapshot=None) -> list[dict]:
        """Project + gate the outgoing request; never send an over-budget one.

        The projection is derived from ``self.messages`` (the archive) and is
        not written back: the transcript stays append-only and complete. If no
        reduction level fits, ``ContextBudgetExceeded`` propagates — a refusal
        is the correct outcome, because sending would reproduce the original
        incident.
        """


        budget = self._context_budget()
        if budget is None:
            # No budget configured (older call site or tests): behaviour is
            # unchanged. Production always has one — see _get_or_create_client.
            return outgoing

        schema_list = [t.schema for t in self.tools.values()] if self.tools else []

        # Use the caller's snapshot when provided: re-taking it here would
        # consume stateful skill restoration a second time.
        #
        # Reduction selection must measure what will actually be sent. An
        # earlier version fitted the archive-derived projection alone and only
        # added ephemeral context and skill restoration afterwards, so a
        # projection that fit on its own but not once rendered was rejected
        # outright instead of escalating to a stronger level that would have
        # fitted. Capturing here also avoids re-running the stateful skill
        # reactivation lookup once per candidate level.
        injections = snapshot if snapshot is not None else self._request_injections()

        def render(messages: list[dict]) -> list[dict]:
            """The complete outgoing request for a candidate projection."""
            return self._render_request(messages, injections)

        projection, attempted = smallest_fitting_level(
            self.messages,
            fits=lambda msgs: budget.fits(
                render(msgs), tool_schemas=schema_list
            ),
            policy=self._projection_policy,
            session_id=self.session_id,
            workspace_id=self._workspace_id,
            estimate=lambda msgs: budget.measure(
                render(msgs), tool_schemas=schema_list
            ).estimated_input,
        )

        if projection is None:
            report = budget.measure(
                render(self.messages),
                tool_schemas=schema_list,
                reduction_level=int(attempted[-1].level) if attempted else 0,
                reduction_passes=len(attempted),
            )
            self._last_budget_report = report
            self._emit_budget_event(report, event="rejected")
            raise ContextBudgetExceeded(report)

        # Render the selected projection into the complete outgoing request,
        # using the same captured injections selection was measured with.
        projected = render(projection.messages)

        # The gate measures what will ACTUALLY be sent. A projection that fits
        # the archive can still exceed the budget once ephemeral context, skill
        # reactivation messages or tool schemas are added — so this final
        # measurement is the binding one, and it is enforced.
        report = budget.measure(
            projected,
            tool_schemas=schema_list,
            reduction_level=int(projection.level),
            reduction_passes=len(attempted),
        )
        self._last_budget_report = report

        if not report.permitted:
            # A rejected final report must never become a sent request, and must
            # never emit a "permitted" event. Earlier versions recorded the
            # report and returned regardless, which logged a false allow and
            # shipped an over-budget request: the invariant this gate exists for.
            self._emit_budget_event(report, event="rejected")
            raise ContextBudgetExceeded(report)

        self._emit_budget_event(report, event="permitted")
        return projected

    def _take_injection_snapshot(self) -> dict:
        """Take the ONE injection snapshot for this logical inference.

        Must be called exactly once per request. Skill reactivation is stateful:
        the second call returns an empty block because the first recorded the
        skill as already restored. Every downstream stage therefore consumes
        this snapshot rather than re-asking.
        """
        return {
            "ephemeral": self._ephemeral_context,
            "skills": [dict(m) for m in self._skill_reactivation_messages()],
        }

    def _request_injections(self) -> dict:
        """Compatibility shim: take a snapshot if none was threaded through.

        Existing call sites that cannot pass a snapshot (tests, older paths)
        still get a coherent value. It is NOT free — it consumes restoration
        state — so production paths always pass an explicit snapshot.
        """
        snapshot = getattr(self, "_active_injection_snapshot", None)
        return snapshot if snapshot is not None else self._take_injection_snapshot()

    def _render_request(self, messages: list[dict], injections: dict) -> list[dict]:
        """Validate a candidate projection and insert the captured injections.

        Placement mirrors ``_build_outgoing_messages``: skill messages first,
        then the ephemeral block, both immediately before the newest user turn.
        Skill content keeps its lower-trust USER role and is never promoted to
        system.
        """
        rendered = request_history(messages)
        skills = injections.get("skills") or []
        ephemeral = injections.get("ephemeral")
        if not (skills or ephemeral):
            return rendered

        for i in range(len(rendered) - 1, -1, -1):
            if rendered[i].get("role") == "user":
                for message in reversed(skills):
                    rendered.insert(i, dict(message))
                if ephemeral:
                    rendered.insert(i, {"role": "system", "content": ephemeral})
                break
        else:
            # No user turn (degenerate): still deliver the mandatory injections.
            for message in reversed(skills):
                rendered.insert(0, dict(message))
            if ephemeral:
                rendered.insert(0, {"role": "system", "content": ephemeral})
        return rendered

    def _with_ephemeral_context(self, messages: list[dict]) -> list[dict]:
        """Re-attach this turn's per-request messages to a projected view.

        Two things live outside the archive and must be restored:

        * the ephemeral context block (repo map, recalled memory, guidance);
        * **skill reactivation messages**, which ``_build_outgoing_messages``
          inserts when a trimmed active skill needs its instructions restored.

        An earlier version restored only the ephemeral block, so when CLM was
        active a reactivated skill's instructions were silently dropped from the
        request even though a non-CLM request would have carried them. Skill
        instructions are mandatory content and keep their lower-trust USER role
        — they are never re-labelled as system.
        """
        projected = list(messages)
        skill_msgs = self._skill_reactivation_messages()
        if not (self._ephemeral_context or skill_msgs):
            return projected

        for i in range(len(projected) - 1, -1, -1):
            if projected[i].get("role") == "user":
                for message in reversed(skill_msgs):
                    projected.insert(i, message)
                if self._ephemeral_context:
                    projected.insert(
                        i, {"role": "system", "content": self._ephemeral_context}
                    )
                break
        return projected

    def _context_budget(self):
        """The budget for this client, or None when unresolved.

        Built once per client: resolving the limit on every call would re-read
        the catalog table and make the enforced value harder to audit.
        """
        return getattr(self, "_budget", None)

    def _emit_dsml_leak_event(self, data: dict, *, tool_call_count: int) -> None:
        self._emit_completion_diagnostic(data, "dsml_leak", tool_call_count=tool_call_count)

    def _emit_completion_diagnostic(
        self, data: dict, kind: str, *, tool_call_count: int,
        recovery: dict | None = None,
    ) -> dict | None:
        """Record the request and response metadata for one rejected completion.

        Emitted only when the guard fires. Schema fingerprints, verdicts and
        references describe what was sent without copying prompt or reply text,
        tool arguments or credentials.

        ``completion_id`` is the provider's own handle, which is what a provider
        report is keyed on. When the response omits it the field is recorded as
        ``null`` rather than dropped, so a reader can tell "not present" from
        "not captured".

        Never raises: a diagnostic must not turn a handled failure into an
        unhandled one.
        """
        event = None
        try:
            # A missing record is unknown, never "carried no tools": the whole
            # point of the tri-state is to keep missing evidence distinguishable
            # from a request that demonstrably had an empty tools array.
            attempt = self._last_request_attempt or RequestAttempt(
                attempt=0, tools_present=None, tool_count=None, route="unknown",
            )
            event = leak_event(
                attempt=attempt,
                # The client holds the resolved model id as a plain string
                # (``model=self._model.model_id`` at construction); ``_model``
                # is the runner's, not this client's, so it is not read here.
                model_id=self.model,
                completion_id=data.get("id"),
                finish_reason=(data.get("choices") or [{}])[0].get("finish_reason"),
                tool_call_count=tool_call_count,
                session_id=self.session_id,
                event_type=kind,
            )
            choice = (data.get("choices") or [{}])[0]
            rejection = completion_rejection(
                choice.get("finish_reason"), (choice.get("message") or {}).get("content"),
                has_tool_calls=bool(tool_call_count),
            )
            event.update(
                evidence_version=1, guard_version=1,
                request_id=attempt.request_id, inference_id=attempt.inference_id,
                turn_id=self._diagnostic_turn_id, message_id=self._diagnostic_message_id,
                request_evidence=attempt.evidence,
                requested_max_tokens=attempt.requested_max_tokens,
                guard_evidence=rejection.evidence if rejection else {},
                recovery=recovery if recovery is not None else self._last_recovery,
                **completion_usage(data, model=self.model, session_id=self.session_id),
            )
            emit_leak_event(event)
            if self._diagnostic_sink is not None:
                self._diagnostic_sink(self.session_id, kind, event)
        except Exception:
            pass
        return event

    def _emit_budget_event(self, report, *, event: str, auxiliary: bool = False) -> None:
        """Structured telemetry. Counts and provenance only, never content."""
        try:
            record = report.as_dict()
            record["event"] = f"context_budget_{event}"
            record["session_id"] = self.session_id
            if auxiliary:
                record["path"] = "auxiliary"
            print(f"[clm] {json.dumps(record, separators=(',', ':'))}")
        except Exception:
            pass

    async def _maybe_compact_history(self) -> None:
        # CLM: this destructive path is superseded. It *replaced*
        # ``self.messages`` with a summary plus the surviving turns, which threw
        # away the archive it was summarising — and left the persisted history
        # with no record of what had been compacted. Reduction is now a
        # projection, which bounds the request without touching the archive.
        #
        # Kept for a client built without a resolved budget (legacy call sites
        # and some tests), where it remains the only bound available.
        if self._context_budget() is not None:
            return
        if self.context_window is None or not SUMMARY_MODEL_ID:
            return
        system_msg = None
        rest = self.messages
        if rest and rest[0].get("role") == "system":
            system_msg, rest = rest[0], rest[1:]
        turns: list[list[dict]] = []
        for m in rest:
            if m.get("role") == "user" or not turns:
                turns.append([m])
            else:
                turns[-1].append(m)
        if len(turns) < 2:
            return
        ephemeral_tokens = _estimate_tokens({"content": self._ephemeral_context}) if self._ephemeral_context else 0
        budget = max(self.context_window - (self.max_tokens or 0) - HISTORY_RESERVE_TOKENS - ephemeral_tokens, (self.max_tokens or 0))
        used = (_estimate_tokens(system_msg) if system_msg else 0) + sum(
            _estimate_tokens(t) for t in turns
        )
        if used <= budget * COMPACT_TRIGGER_RATIO:
            return
        target = budget * COMPACT_TARGET_RATIO
        to_compact: list[list[dict]] = []
        remaining = used
        for turn in turns[:-1]:
            if remaining <= target:
                break
            to_compact.append(turn)
            remaining -= _estimate_tokens(turn)
        if not to_compact:
            return
        transcript = _render_turns_for_summary(to_compact)
        try:
            data = await self._request_completion(
                purpose="history_compaction", model=SUMMARY_MODEL_ID,
                **({"max_tokens": SUMMARY_MAX_TOKENS} if SUMMARY_MAX_TOKENS is not None else {}),
                **({"temperature": SUMMARY_TEMPERATURE} if SUMMARY_TEMPERATURE is not None else {}),
                messages=[
                    {"role": "system", "content": build_summary_prompt()},
                    {"role": "user", "content": transcript},
                ],
            )
            summary = data["choices"][0]["message"]["content"].strip()
        except Exception as e:
            print(f"[deepinfra] compaction failed for session {self.session_id}: {e}")
            return
        if not summary:
            return
        n_compacted = len(to_compact)
        summary_turn = [{
            "role": "user",
            "content": f"[Summary of {n_compacted} earlier turn(s), compacted to save context]\n{summary}",
        }]
        kept_turns = turns[n_compacted:]
        self.messages = (
            ([system_msg] if system_msg else [])
            + summary_turn
            + [m for t in kept_turns for m in t]
        )
        self.session_store.save(self.session_id, self.messages)
        print(f"[deepinfra] compacted {n_compacted} oldest turn(s) in session {self.session_id}")
        if self.on_compact is not None:
            try:
                self.on_compact(summary)
            except Exception as e:
                print(f"[agentdb] on_compact callback error: {e}")

    def _reasoning_state(self):
        """Per-thread reasoning state owned by core.commands (level + verification)."""
        if self._reasoning is None:
            import core.commands as _commands
            self._reasoning = _commands.reasoning_state_for(self._thread_id or "default")
        return self._reasoning

    def _reasoning_kwargs(self) -> dict:
        state = self._reasoning_state()
        if state.level == "off":
            return {}
        resolution = resolve_reasoning("deepinfra", self.model)
        return build_request_kwargs(resolution, state.level, self.model)

    async def _call_deepinfra(self) -> dict:
        self._last_recovery = None
        await self._maybe_compact_history()
        # ``_trim_history`` used to run here. It *deleted* turns from
        # ``self.messages``, so the archive was rewritten on every request. That
        # is what forced an already-compacted summary to be re-recognised on
        # resume (#51/#52). Reduction is now a projection (see
        # ``_enforce_context_budget``), which derives a smaller view and leaves
        # the archive intact.
        #
        # Retained only for a client built without a resolved budget, where it
        # is the sole remaining bound.
        if self._context_budget() is None:
            self._trim_history()

        # ONE immutable injection snapshot per logical inference.
        #
        # Skill reactivation is stateful: asking for the restore block a second
        # time returns nothing, because the first call records the skill as
        # reactivated. This path previously asked twice — once in
        # ``_build_outgoing_messages`` and again during budget enforcement —
        # so whichever ran second silently saw an empty block. Whichever
        # request lost the race went to the provider without the instructions.
        #
        # The snapshot is taken first and threaded through rendering, budget
        # enforcement and context-limit recovery, so every stage sees the same
        # bytes and the stateful lookup runs exactly once.
        # One prepared view of the archive per logical inference: grouping,
        # protection and failure classification are level-independent, so
        # deriving them per reduction trial (and again on recovery) was waste.
        from core.context.projection import reset_prepared
        reset_prepared()
        snapshot = self._take_injection_snapshot()
        outgoing = self._render_request(self.messages, snapshot)
        # CLM: the request must satisfy the model's resolved budget before it is
        # sent. This runs on every call, including the calls inside one tool
        # turn, because a single turn can generate hundreds of them.
        outgoing = self._enforce_context_budget(outgoing, snapshot=snapshot)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": outgoing,
        }
        # The default context reservation leaves room in the input budget.
        # With no configured ceiling, DeepInfra determines the output limit.
        if self.max_tokens is not None:
            kwargs["max_tokens"] = self.max_tokens
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        if self.tools:
            kwargs["tools"] = [t.schema for t in self.tools.values()]
        kwargs.update(self._reasoning_kwargs())
        cache_kwargs = cache_key_kwargs("deepinfra", self.session_id)
        # Counts provider sends for this logical inference, at the send itself.
        #
        # A completion does not always come from the request the caller built: a
        # rejected cache key re-sends, and a context-limit rejection escalates
        # and re-sends a smaller body. The diagnostic has to name the send that
        # actually won, so the count is incremented immediately before each
        # provider call. A candidate the local budget gate rejects never reaches
        # the provider, so it never consumes a number.
        sends = SendCounter(evidence=lambda body: {
            **request_evidence(body, self.messages, self._executions,
                               self._capture.get(self.session_id)),
            "context_window": self.context_window,
            "reasoning_level": self._reasoning_state().level,
            "reduction_level": getattr(self._last_budget_report, "reduction_level", None),
        })
        # No send has happened yet. Any path that returns normally reassigns
        # this at the send that produced the completion; any path that raises
        # never reaches the guard, so this placeholder is never reported.
        attempt = RequestAttempt(
            attempt=0, tools_present=None, tool_count=None, route="not_sent",
        )
        try:
            try:
                attempt = sends.next(kwargs)
                data = await self._request_completion(
                    attempt=attempt, **kwargs, **cache_kwargs
                )
            except Exception as exc:
                if _is_context_limit_error(exc):
                    raise  # handled below, with recovery
                # A server that rejects the cache key must not cost the turn.
                if not cache_kwargs or not retry_without_cache_key(exc):
                    raise
                # The retry drops the cache kwargs; everything else, including
                # the tools array, is resent unchanged.
                cache_kwargs = {}
                attempt = sends.next(kwargs, route="cache_key_retry")
                data = await self._request_completion(attempt=attempt, **kwargs)
        except Exception as exc:
            if _is_context_limit_error(exc):
                # The provider says the request is too large even though our
                # own estimate permitted it. Our estimator is approximate, and
                # the provider's tokenizer is authoritative, so trust the
                # provider and recover by escalating reduction — never by
                # raising the configured limit, which would be inventing
                # capacity we do not have.
                data, attempt, kwargs = await self._recover_from_context_limit(
                    exc, kwargs, cache_kwargs, snapshot=snapshot, sends=sends,
                )
            else:
                state = self._reasoning_state()
                if state.level != "off":
                    # Classify once; a rejection disables reasoning for this thread.
                    state.state, state.detail = classify_reasoning_outcome(
                        request_failed=True, error_message=str(exc), reasoning_text="",
                    )
                    if state.state == "rejected":
                        state.level = "off"
                raise
        self._record_reasoning(data)
        self._last_request_attempt = attempt
        choice = data["choices"][0]
        message = choice["message"]
        if choice.get("finish_reason") != "stop" or message.get("tool_calls"):
            return data
        kind = malformed_reply_kind(message.get("content"))
        if kind is None:
            return data

        # The failed completion has not entered history or reached tool dispatch.
        # Reuse the exact winning request so earlier tool results and one-time
        # injections remain available. A rejection of the retry returns the first
        # failure and cannot restart tool execution or start another retry.
        retry_attempt = sends.next(kwargs, route="malformed_reply_retry")
        recovery = {
            "strategy": "malformed_reply_retry",
            "request_id": retry_attempt.request_id,
            "additional_requests": 1,
        }
        recovery_started = perf_counter()
        try:
            retry_data = await self._request_completion(
                attempt=retry_attempt, **kwargs, **cache_kwargs,
            )
        except Exception:
            recovery.update(status="transport_failed", usage=None,
                            elapsed_ms=round((perf_counter() - recovery_started) * 1000, 3))
            self._last_recovery = recovery
            return data
        retry_choice = retry_data["choices"][0]
        retry_message = retry_choice["message"]
        retry_calls = retry_message.get("tool_calls") or []
        retry_rejection = completion_rejection(
            retry_choice.get("finish_reason"), retry_message.get("content"),
            has_tool_calls=bool(retry_calls),
        )
        recovery.update(
            completion_id=retry_data.get("id"),
            status="rejected" if retry_rejection else "accepted",
            rejection_kind=retry_rejection.kind if retry_rejection else None,
            returned_tool_calls=len(retry_calls),
            usage=completion_usage(retry_data, model=self.model, session_id=self.session_id),
            elapsed_ms=round((perf_counter() - recovery_started) * 1000, 3),
        )
        self._emit_completion_diagnostic(data, kind, tool_call_count=0, recovery=recovery)
        self._record_reasoning(retry_data)
        self._last_request_attempt = retry_attempt
        return retry_data

    async def _recover_from_context_limit(self, exc, kwargs: dict, cache_kwargs: dict,
                                          snapshot=None, *, sends: SendCounter | None = None):
        """Recover from a provider context-limit rejection, or fail explicitly.

        Recovery escalates to a *stronger* approved reduction level and
        re-sends. It never raises the configured limit: the provider rejected a
        request our estimator passed, so the honest response is to send less,
        not to claim more capacity.

        Bounded by ``CLM_RECOVERY_ATTEMPTS``. Each attempt is re-rendered from
        the archive and re-measured by the same gate before transport, so a
        recovery attempt cannot itself ship an unmeasured request.

        Returns the decoded completion, its send metadata, and the winning request body.
        ``attempt`` is taken from ``sends``, the same
        counter the caller used for the original request, so the number reflects
        real provider sends only — a candidate the budget gate rejects never
        increments it. Recovery preserves the ``tools`` array from ``kwargs``
        (only ``messages`` is re-rendered), so the recorded attempt reports the
        same tools presence as the request it derives from.
        """
        from core.context.projection import ReductionLevel

        budget = self._context_budget()
        if budget is None:
            raise exc

        # A caller that did not thread its counter still has one send behind it
        # (the request that was rejected), so recovery starts from that state.
        if sends is None:
            sends = SendCounter()

        injections = snapshot if snapshot is not None else self._request_injections()
        last_level = int(getattr(self._last_budget_report, "reduction_level", 0)) \
            if self._last_budget_report else 0

        for recovery_round in range(1, CLM_RECOVERY_ATTEMPTS + 1):
            stronger = [lvl for lvl in self._projection_policy.allowed_levels
                        if int(lvl) > last_level]
            if not stronger:
                break
            for level in stronger:
                candidate = project(
                    self.messages, level=level,
                    policy=self._projection_policy,
                    session_id=self.session_id,
                    workspace_id=self._workspace_id,
                )
                rendered = self._render_request(candidate.messages, injections)
                schema_list = [t.schema for t in self.tools.values()] if self.tools else []
                report = budget.measure(rendered, tool_schemas=schema_list,
                                        reduction_level=int(level),
                                        reduction_passes=recovery_round)
                if not report.permitted:
                    # Rejected locally: nothing is sent, so nothing is counted.
                    continue
                # Re-measured and permitted: this is safe to send.
                self._last_budget_report = report
                self._emit_budget_event(report, event="permitted", auxiliary=True)
                retry_kwargs = dict(kwargs)
                retry_kwargs["messages"] = rendered
                # Counted at the send, exactly like the original request.
                attempt = sends.next(retry_kwargs, route="context_limit_recovery")
                try:
                    data = await self._request_completion(
                        attempt=attempt, **retry_kwargs, **cache_kwargs
                    )
                    return data, attempt, retry_kwargs
                except Exception as retry_exc:
                    if not _is_context_limit_error(retry_exc):
                        raise
                    last_level = int(level)
                    break
            else:
                last_level = int(stronger[-1])

        # No stronger permitted representation exists.
        report = self._last_budget_report
        diagnostic = (
            "The provider rejected this request as too large even though the "
            "local estimate permitted it, and no stronger approved reduction "
            "could fit while preserving mandatory content. "
            f"Recovery attempts: {CLM_RECOVERY_ATTEMPTS}. "
            "Options: raise the model's context limit explicitly, lower the "
            "output reservation, or shorten the mandatory content."
        )
        if report is not None:
            self._emit_budget_event(report, event="rejected", auxiliary=True)
        raise RuntimeError(f"Context-limit recovery failed. {diagnostic}") from exc

    def _record_reasoning(self, data: dict) -> None:
        state = self._reasoning_state()
        if state.level == "off":
            return
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError):
            return
        text = extract_reasoning_content(message)
        state.state, state.detail = classify_reasoning_outcome(
            request_failed=False, error_message="", reasoning_text=text,
        )
        if text:
            state.last_reasoning = text

    async def _request_completion(
        self, *, attempt: RequestAttempt | None = None, purpose: str = "agent_step",
        **kwargs,
    ) -> dict:
        """Invoke the SDK once and meter its settlement, including failures."""
        if attempt is None:
            attempt = SendCounter().next(kwargs)
        inference = InferenceAttempt(
            request_id=attempt.request_id,
            inference_id=attempt.inference_id,
            sequence=attempt.attempt,
            purpose=purpose,
            turn_id=self._diagnostic_turn_id,
            message_id=self._diagnostic_message_id,
            dispatch_route=attempt.route or None,
            retry_of_request_id=attempt.retry_of_request_id,
        )
        ts_start = time()
        started = perf_counter()
        data = None
        provider_request_id = None
        outcome = "ok"
        error = None
        try:
            completion = await self._client.chat.completions.create(**kwargs)
            provider_request_id = getattr(completion, "_request_id", None)
            data = completion.model_dump(exclude_none=True)
            return data
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = "error"
            error = type(exc).__name__
            provider_request_id = provider_request_id or getattr(exc, "request_id", None)
            raise
        finally:
            self._emit_usage(
                data, model_id=kwargs.get("model"), inference=inference,
                outcome=outcome, error=error, provider_request_id=provider_request_id,
                ts_start=ts_start, ts_end=time(),
                elapsed_ms=round((perf_counter() - started) * 1000, 3),
            )

    def _emit_usage(self, data: dict | None, *, model_id: str | None = None, **metadata) -> None:
        """Forward to the configured usage sink, or the standalone session audit."""
        try:
            sink = self._usage_sink
            audit = getattr(self, "_diagnostic_sink", None)
            if sink is None and audit is None:
                return
            record = normalize_usage(
                data, runner="deepinfra", model_id=model_id or self.model,
                session_key=self.session_id, **metadata,
            )
            if sink is not None:
                safe_emit(sink, record)
            else:
                audit(self.session_id, "model_request", record.as_dict())
        except Exception:
            pass

    @property

    def _max_tool_result_chars(self) -> int:
        if self.context_window is None:
            return 100_000
        budget = max(self.context_window - (self.max_tokens or 0) - HISTORY_RESERVE_TOKENS, (self.max_tokens or 0))
        return max(8_000, min(100_000, int(budget * TOKEN_CHAR_RATIO * 0.25)))

    async def _run_handler(self, tool: Tool, args: dict) -> "ToolResult":
        """Run a tool once and return its text plus structured outcome.

        ``execute`` (when the tool provides it) performs the work and returns
        both; there is no second call to learn the outcome. Falls back to the
        plain handler for tools with no structured notion of success.
        """
        execute = getattr(tool, "execute", None)
        if execute is not None:
            return await asyncio.to_thread(execute, args)
        # A text-only handler supplies no structured verdict, so this wrapper
        # must not invent one. ToolResult defaults status to "ok", and a
        # consumer reading that would treat "ERROR: ..." prose as a success —
        # `tool_result_read` returns exactly such text when an artifact is
        # unavailable. The marker below says "no structured outcome was
        # produced"; see ExecutionLog.outcome_kind.
        return ToolResult(
            text=await asyncio.to_thread(tool.handler, args),
            status=TEXT_ONLY_STATUS,
        )

    def _auxiliary_budget(self):
        """Budget for the summary model, resolved through the same hierarchy.

        The auxiliary path is an inference request and is subject to the same
        invariant as the primary one. Before CLM it reserved output using
        ``TOKEN_CHAR_RATIO = 3.5`` and never consulted the summary model's own
        window, so a chunk request could exceed a small model's capacity
        silently.

        Returns None only when no summary model is configured (the path is then
        unreachable). An unresolvable summary model raises: an unknown limit on
        an auxiliary request is the same class of defect as on the primary one.

        **Operator overrides are not inherited.** ``DEEPINFRA_CONTEXT_WINDOW`` /
        ``CONTEXT_WINDOW`` are set for the *primary* model. Applying them to a
        smaller summary model would inflate its window — a 1,000,000 override
        aimed at a 1M primary would silently tell the budget that a 32,768
        summariser can take 1M units, reintroducing exactly the overflow this
        method exists to prevent. The summary model therefore resolves from
        verified catalog metadata and maintained capability definitions only,
        never from the primary's configuration.
        """
        if not SUMMARY_MODEL_ID:
            return None
        cached = getattr(self, "_aux_budget", None)
        if cached is not None:
            return cached
        from core.context.budget import ContextBudget
        from core.context.limits import resolve_context_limit

        limit = resolve_context_limit(SUMMARY_MODEL_ID, provider="deepinfra")
        self._aux_budget = ContextBudget(
            limit=limit,
            reserved_output=SUMMARY_MAX_TOKENS or 2_048,
        )
        return self._aux_budget

    def _fit_chunk_to_budget(self, prefix: str, text: str, budget) -> str:
        """Trim ``text`` until this one summarisation request fits ``budget``.

        Measures the *rendered* request — system prompt, user prefix and body —
        through the same estimator the primary gate uses, so the two cannot
        drift. The returned text is what may be sent; an empty return means even
        a minimal request cannot fit, which the caller treats as a refusal.
        """
        messages = self._summary_messages(prefix, text)
        if budget.fits(messages):
            return text
        # Binary search the largest prefix of the body that fits.
        low, high = 0, len(text)
        best = ""
        while low <= high:
            mid = (low + high) // 2
            candidate = text[:mid]
            if budget.fits(self._summary_messages(prefix, candidate)):
                best = candidate
                low = mid + 1
            else:
                high = mid - 1
        return best

    def _summary_messages(self, prefix: str, text: str) -> list[dict]:
        return [
            {"role": "system", "content": build_summary_prompt()},
            {"role": "user", "content": prefix + text},
        ]

    def _record_execution(self, tool_call_id: str, tool: str,
                          status: str, failure_kind: str,
                          executed: bool = True, *, artifact_id: str = "",
                          result_transforms: tuple[str, ...] = ()) -> None:
        """Record what this execution was, off the provider-facing message.

        Kept separate from the ``tool`` message so the request body keeps the
        exact shape the API expects — no extra keys, and therefore nothing to
        strip before sending.
        """
        self._executions.record(ExecutionRecord(
            tool_call_id=tool_call_id, tool=tool, status=status,
            failure_kind=failure_kind, executed=executed,
            artifact_id=artifact_id, result_transforms=result_transforms,
            source_request_id=getattr(self._last_request_attempt, "request_id", None),
        ))

    def _skip_remaining_calls(self, tool_calls, *, already_answered: str,
                              name: str, count: int, kind: str) -> None:
        """Answer the calls in this batch that will not run.

        The provider requires exactly one ``tool`` message per ``tool_call`` in
        the preceding assistant message. When the repeat guard ends the turn
        part-way through a batch, the calls after it would otherwise have no
        result, and the *next* request is rejected as malformed — turning a
        bounded tool loop into a dead session.

        These calls are recorded as skipped and are never executed, so a refused
        loop still cannot produce a side effect. ``executed=False`` keeps that
        distinction in the structured record even though the provider-facing
        message looks like any other failure.
        """
        skipped = [
            tc for tc in tool_calls
            if tc["id"] != already_answered
            and not any(m.get("tool_call_id") == tc["id"]
                        for m in self.messages if m.get("role") == "tool")
        ]
        if not skipped:
            return
        reason = (
            f"SKIPPED: tool loop stopped after '{name}' failed the same way "
            f"{count} times in a row ({kind}). This call was not executed."
        )
        for tc in skipped:
            self.messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": reason,
            })
            self._record_execution(
                tc["id"], tc["function"]["name"], "skipped", "loop_stopped",
                executed=False,
            )


    def _preserve_tool_result(self, text: str, tool_name: str) -> str:
        """Store the raw tool output and return its artifact id ("" on failure).

        Unconditional: archival preservation must not depend on whether the
        optional compression feature is enabled. Idempotent — the store is
        content-addressed per scope, so storing the same bytes twice is free.

        Returns an empty string when no store is available, and callers must
        then NOT claim archival preservation.
        """
        store = self._artifact_store
        if store is None or not isinstance(text, str) or not text:
            return ""
        try:
            ref = store.put(self.session_id, self._workspace_id, text.encode("utf-8"))
            return getattr(ref, "artifact_id", "") or str(ref)
        except Exception as e:
            print(f"[clm] tool result not archived ({tool_name}): {e}")
            return ""

    @staticmethod
    def _unarchived_notice(text: str, tool_name: str, cap: int) -> str:
        """Preserve an unarchived oversized result verbatim, with a banner.

        The text is returned UNCHANGED apart from a leading marker, because
        discarding any of it would destroy the only copy. The marker tells the
        model (and any later reader) that this result is oversized because
        archival was unavailable, so a budget refusal caused by it is explained.
        """
        banner = (
            f"[{tool_name} output, {len(text):,} chars, retained in full: archival "
            f"storage was unavailable, so no reduced copy could be offered "
            f"without discarding the original]\n"
        )
        return banner + text

    async def _summarize_tool_result(
        self, result: str, tool_name: str, *, archive_ref_id: str = "",
        transforms: list[str] | None = None,
    ) -> str:
        """Reduce an oversized tool result, stating exactly what was lost.

        Every branch names what happened (summarised in full, partially
        summarised, or truncated), how much of the source it covers, and where
        the untouched original lives. An earlier version filtered failed chunks
        out of the concatenation and merged only a leading slice, so the model
        received a summary that read as complete while whole segments were
        missing, and the archival claim was made even when nothing had been
        stored.
        """
        cap = self._max_tool_result_chars
        total = len(result)
        where = (
            f"original stored as artifact {archive_ref_id}; retrieve it with "
            f"tool_result_read('{archive_ref_id}')"
            if archive_ref_id
            else "the original was NOT archived (no artifact store available)"
        )

        def composed(text: str, *labels: str) -> str:
            if transforms is not None:
                transforms.extend(labels)
            return f"{text}\n...[source was {total:,} chars; {where}]"

        budget = self._auxiliary_budget()
        if budget is None:
            # No summary model: a deterministic truncation, honestly labelled.
            return composed(result[:cap], "truncated")

        chunk_size = SUMMARY_CHUNK_CHARS
        chunks = [result[i:i + chunk_size] for i in range(0, total, chunk_size)]
        n = len(chunks)

        def build_prefix(label: str) -> str:
            return (
                f"Summarize this '{tool_name}' tool output ({label}), "
                f"preserving all technical details:\n\n"
            )

        per_chunk_tokens = min(
            SUMMARY_MAX_TOKENS or 2_048,
            max(256, budget.limit.tokens // (2 * max(1, n))),
        )

        async def _do_summarize(text: str, label: str):
            """Return (summary, coverage_note). Never silently drops content."""
            prefix = build_prefix(label)
            fitted = self._fit_chunk_to_budget(prefix, text, budget)
            if not fitted:
                return "", f"{label}: nothing summarised (could not fit)"
            coverage = ""
            if len(fitted) < len(text):
                # The tail of this chunk was never sent. Say so; it is not lost
                # (the original is archived) but it is not summarised either.
                coverage = (
                    f"{label}: summarised first {len(fitted):,} of "
                    f"{len(text):,} chars; remainder archived, not summarised"
                )
            report = budget.measure(self._summary_messages(prefix, fitted))
            if not report.permitted:
                self._emit_budget_event(report, event="rejected", auxiliary=True)
                return "", f"{label}: refused (over budget)"
            self._emit_budget_event(report, event="permitted", auxiliary=True)
            try:
                data = await self._request_completion(
                    purpose="tool_result_summary", model=SUMMARY_MODEL_ID,
                    max_tokens=per_chunk_tokens,
                    **({"temperature": SUMMARY_TEMPERATURE}
                       if SUMMARY_TEMPERATURE is not None else {}),
                    messages=self._summary_messages(prefix, fitted),
                )
                return data["choices"][0]["message"]["content"].strip(), coverage
            except Exception as e:
                print(f"[deepinfra] tool result summarization failed ({label}): {e}")
                return "", f"{label}: summarisation FAILED (archived only)"

        labels = [f"part {i + 1}/{n}" if n > 1 else "full content" for i in range(n)]

        # Bounded concurrency. An unbounded gather would fire one request per
        # chunk simultaneously: unbounded in-flight expenditure, a burst that
        # trips provider rate limits, and a failure mode where cancelling one
        # chunk leaves the others' cost already spent. The semaphore caps how
        # many auxiliary requests exist at once; the per-result chunk count is
        # capped separately so a single huge result cannot queue hundreds.
        semaphore = asyncio.Semaphore(AUX_MAX_CONCURRENCY)

        async def _guarded(text: str, label: str):
            async with semaphore:
                return await _do_summarize(text, label)

        outcomes = list(await asyncio.gather(*[
            _guarded(c, l) for c, l in zip(chunks[:AUX_MAX_CHUNKS], labels)
        ]))
        for skipped in labels[AUX_MAX_CHUNKS:]:
            outcomes.append(("", f"{skipped}: not summarised (chunk limit); archived only"))

        summaries = [text for text, _ in outcomes if text]
        notes = [note for _, note in outcomes if note]

        if not summaries:
            # Nothing summarised: deterministic truncation, labelled as such.
            return composed(result[:cap], "truncated")

        combined = "\n\n".join(summaries)
        partial = len(summaries) < n or bool(notes)
        summary_label = "partial_summary" if partial else "summarized"
        header = (
            f"[summary of {len(summaries)}/{n} source segment(s)"
            + ("" if not partial else ", PARTIAL — see coverage notes") + "]"
        )
        report_lines = ""
        if notes:
            report_lines = "\n[coverage]" + "".join(f"\n- {note}" for note in notes)

        if len(combined) > cap:
            # Do NOT merge a leading slice and present it as the whole. Truncate
            # deterministically and disclose both facts.
            return composed(
                header + "\n" + combined[:cap] + report_lines
                + f"\n[summary itself exceeded {cap:,} chars; truncated]",
                summary_label, "truncated",
            )
        return composed(header + "\n" + combined + report_lines, summary_label)

    async def receive_response(self):
        capture = self._capture.get(self.session_id)
        for _ in range(self.max_tool_iterations):
            try:
                data = await self._call_deepinfra()
            except ContextBudgetExceeded:
                # A budget refusal is a deliberate, non-retryable decision, not
                # a transport failure. Surfacing it as an ordinary agent error
                # would let the caller retry a request that can never fit and
                # would hide which limit was hit.
                raise
            except Exception as e:
                yield ResultMessage(
                    session_id=self.session_id, is_error=True,
                    result=f"DeepInfra error: {e}",
                )
                return
            choice = data["choices"][0]
            msg = choice["message"]
            tool_calls = msg.get("tool_calls") or []
            content = msg.get("content")
            rejection = completion_rejection(
                choice.get("finish_reason"), content, has_tool_calls=bool(tool_calls),
            )
            if rejection:
                error = rejection.error
                # Preserve the user's turn and any tools that already completed.
                self.session_store.save(self.session_id, self.messages)
                if rejection.kind == "output_limit":
                    event = self._emit_completion_diagnostic(
                        data, "output_limit", tool_call_count=len(tool_calls),
                    ) or {}
                    reported = event.get("completion_tokens")
                    requested = event.get("requested_max_tokens")
                    if reported is not None:
                        error += f" DeepInfra reported {reported:,} completion tokens."
                    if requested is not None:
                        error += f" AgentGate requested a cap of {requested:,}."
                    error += " Ask for a shorter reply or a smaller next step."
                else:
                    if rejection.kind == "dsml_leak":
                        self._emit_dsml_leak_event(data, tool_call_count=len(tool_calls))
                    elif rejection.kind != "empty_reply":
                        self._emit_completion_diagnostic(data, rejection.kind, tool_call_count=len(tool_calls))
                yield ResultMessage(session_id=self.session_id, is_error=True, result=error)
                return

            content_blocks: list = []
            if content:
                content_blocks.append(TextBlock(text=content))
            for tc in tool_calls:
                fn = tc["function"]
                content_blocks.append(ToolUseBlock(
                    id=tc["id"], name=fn["name"],
                    input=_safe_json_args(fn.get("arguments")),
                ))
            if content_blocks:
                yield AssistantMessage(content=content_blocks)
            if not tool_calls:
                self.messages.append({"role": "assistant", "content": msg.get("content", "")})
                self.session_store.save(self.session_id, self.messages)
                yield ResultMessage(session_id=self.session_id, is_error=False)
                return
            parsed_args: dict[str, dict] = {}
            preparsed: dict[str, object] = {}
            sanitized_tool_calls = []
            for tc in tool_calls:
                prepared = prepare_arguments(
                    self.tools.get(tc["function"]["name"]),
                    tc["function"].get("arguments"),
                )
                preparsed[tc["id"]] = prepared
                parsed_args[tc["id"]] = prepared.args if prepared.ok else {}
                # Archive the raw payload when parsing failed: a synthesised {}
                # would erase what the model actually sent.
                stored = (json.dumps(prepared.args) if prepared.ok
                          else str(tc["function"].get("arguments") or ""))
                sanitized_tool_calls.append({
                    **tc,
                    "function": {**tc["function"], "arguments": stored},
                })
            self.messages.append({
                "role": "assistant",
                "content": msg.get("content"),
                "tool_calls": sanitized_tool_calls,
            })
            for tc in tool_calls:
                fn = tc["function"]
                name = fn["name"]
                args = parsed_args[tc["id"]]
                tool = self.tools.get(name)
                # F4: the execution's own result carries its status. `_res` is
                # the ToolResult returned by the single invocation that did the
                # work — not state on the shared Tool object, which went stale
                # after a refusal and was clobbered by overlapping calls.
                status = "failed"
                failure_kind = ""
                _res = None
                if tool is None:
                    result_text = f"ERROR: unknown tool '{name}'"
                    failure_kind = "unknown_tool"
                elif not preparsed[tc["id"]].ok:
                    # F1+F2: refused before the handler runs, so an invalid
                    # operation cannot produce a side effect.
                    result_text = error_text(name, preparsed[tc["id"]])
                    failure_kind = preparsed[tc["id"]].failure.value
                elif self.can_use_tool is not None:
                    decision = await self.can_use_tool(name, args)
                    if isinstance(decision, PermissionResultDeny):
                        result_text = f"DENIED: {decision.message}"
                        failure_kind = "denied"
                    else:
                        _res = await self._run_handler(tool, args)
                        result_text = _res.text
                else:
                    _res = await self._run_handler(tool, args)
                    result_text = _res.text

                # Did a handler actually run? A refusal, an unknown tool and a
                # permission denial all end the call without executing, and the
                # repeat guard must treat them differently from a real operation
                # that failed (see FailureSignature.build).
                _executed = _res is not None
                if not failure_kind and _res is not None:
                    status = _res.status
                    failure_kind = _res.failure_kind
                elif not failure_kind:
                    # No execution happened (unknown tool / refused / denied):
                    # the classification above already ended the call.
                    status = "failed"

                # Preserve the ORIGINAL result before any lossy transformation.
                #
                # Everything downstream (compression, summarisation) may reduce
                # this text and then claim "the full output is preserved in the
                # execution archive". Before CLM that claim was only true when
                # the optional compression feature happened to be enabled, which
                # made a durability guarantee depend on an unrelated flag. Here
                # the raw handler output is stored unconditionally and the
                # reference travels with every reduced form.
                archive_ref_id = self._preserve_tool_result(result_text, name)
                # Keep the untouched handler output. Compression below rewrites
                # ``result_text`` in place, so this is the only surviving copy
                # when archiving failed.
                original_text = result_text
                transforms = []

                # Skill instructions must be returned exactly: bypass lossy
                # compression and cap-based summarisation for skill_read.
                _is_skill_read = self._skill_session is not None and is_skill_read_tool(name)

                # Do not apply a LOSSY transformation while the only original
                # has not been durably preserved. The compression pipeline runs
                # before this check used to sit, so an unarchived result could be
                # rewritten and the "retained original" was already a reduced
                # copy — a false preservation claim with no recovery path.
                if not archive_ref_id and not _is_skill_read:
                    cap = self._max_tool_result_chars
                    if len(original_text) > cap:
                        print(f"[clm] tool '{name}' result NOT archived "
                              f"({len(original_text):,} chars); retaining the "
                              f"original in history rather than reducing it")
                        result_text = self._unarchived_notice(original_text, name, cap)
                        transforms.append("unarchived_notice")
                        _skip_compression = True
                    else:
                        _skip_compression = False
                else:
                    _skip_compression = False

                if not _skip_compression and self._tool_pipeline is not None \
                        and not _is_skill_read:
                    result_text = self._tool_pipeline.process(
                        result_text, tool_name=name)
                    if result_text != original_text:
                        transforms.append("tool_pipeline")
                cap = self._max_tool_result_chars
                if not _skip_compression and not _is_skill_read and len(result_text) > cap:
                    print(f"[deepinfra] tool '{name}' returned {len(result_text):,} chars "
                          f"(cap {cap:,}) — chunk-summarizing")
                    result_text = await self._summarize_tool_result(
                        result_text, name, archive_ref_id=archive_ref_id, transforms=transforms,
                    )
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result_text,
                })
                # Keep the tool call and its result together before history changes.
                if capture is not None and self._capture.get(self.session_id) is capture:
                    observe_tool_call(
                        self._capture, self.session_id,
                        tool_call_id=tc["id"], tool=name, status=status,
                        failure_kind=failure_kind, executed=_executed,
                        message_index=len(self.messages) - 1,
                        artifact_id=archive_ref_id,
                        text_bytes=len(original_text or ""),
                        outcome=(_res.outcome if _res is not None else None),
                        call=tc, result_message=self.messages[-1],
                        result_transforms=tuple(transforms),
                        source_request_id=getattr(self._last_request_attempt, "request_id", None),
                    )
                # F4: execution metadata is recorded in a SEPARATE execution
                # record, never on the provider-facing message. The message
                # keeps the exact shape the API expects, so nothing has to be
                # stripped later.
                #
                # The record's status and the repeat guard's verdict are two
                # different questions and must not share one value. The record
                # carries *provenance*: ``text_only`` says no structured outcome
                # was supplied, so a consumer falls back to the text. The guard
                # needs a plain ok/not-ok.
                #
                # Only the text-only case needs the fallback. Every other path
                # (a real ToolResult, a refusal, a denial, a skipped call) has
                # already set ``status`` from structured facts, and re-deriving
                # it from ``result_text`` would lose them — a refusal's
                # ``missing_required`` would collapse to ``handler_error``, and a
                # "SKIPPED: …" notice would read as a success.
                self._record_execution(tc["id"], name, status, failure_kind,
                                       executed=_executed, artifact_id=archive_ref_id,
                                       result_transforms=tuple(transforms))
                if status == TEXT_ONLY_STATUS:
                    _guard_status, _guard_kind = classify_outcome(None, result_text)
                else:
                    _guard_status, _guard_kind = status, failure_kind
                # F3: bound repeated equivalent failures. Success resets the
                # streak; a different failure is debugging, not a spiral.
                if _guard_status == "ok":
                    self._repeat_tracker.record_success()
                elif self._repeat_tracker.record_failure(FailureSignature.build(
                    name, failure_kind or _guard_kind or "execution", args,
                    refused=not _executed,
                    parse_failure=(preparsed[tc["id"]].failure
                                   if not preparsed[tc["id"]].ok else None),
                )):
                    # The remaining calls in this batch will never run, but the
                    # assistant message already announced all of them. Every
                    # tool_call needs a matching tool result or the next request
                    # is malformed — the provider rejects the turn, and the
                    # session is left unable to continue. Record them as skipped
                    # WITHOUT executing: no side effect, valid history.
                    self._skip_remaining_calls(
                        tool_calls, already_answered=tc["id"], name=name,
                        count=self._repeat_tracker.count,
                        kind=failure_kind or "execution",
                    )
                    # Persist before ending the turn. Every other exit path in
                    # this loop already saves (the completion-error path and the
                    # no-tool-calls path); this one did not, so the skipped
                    # results existed only in memory. A restart, or a fresh
                    # client on the same session, then reopened a transcript
                    # whose assistant message announced calls with no results —
                    # the same malformed history the skip logic exists to
                    # prevent, merely deferred to the next process.
                    self.session_store.save(self.session_id, self.messages)
                    yield ResultMessage(
                        session_id=self.session_id, is_error=True,
                        result=(
                            f"Stopped: tool '{name}' failed the same way "
                            f"{self._repeat_tracker.count} times in a row "
                            f"({failure_kind or 'execution'}). Not repeating it. "
                            f"Fix the arguments or choose another approach."
                        ),
                    )
                    return
                if _is_skill_read:
                    record_activation_from_result(
                        self._skill_session, self._skills_context.catalog,
                        name, args, result_text, self._skill_turn,
                    )
        yield ResultMessage(
            session_id=self.session_id, is_error=True,
            result=f"Hit max_tool_iterations={self.max_tool_iterations} without a final answer",
        )

    async def disconnect(self) -> None:
        self.session_store.save(self.session_id, self.messages)
        await self._client.close()


# ---------------------------------------------------------------------------
# DeepInfraRunner — class-based API (implements runners.base.Runner protocol)
# ---------------------------------------------------------------------------

def _make_permission_callback(
    thread_id: str, post_fn, platform: PlatformConfig,
    interrupt_requested: set[str],
    policy=None,
):
    store = platform.session_store
    async def callback(tool_name: str, input_data: dict):
        try:
            target = (
                input_data.get("command", "") if tool_name == "Bash"
                else json.dumps(input_data, default=str)
            )
            print(f"[permissions] {thread_id}: {tool_name} -> {target[:200]}")
            blocked = check_blocked(target, BLOCKED_PATTERNS)
            if blocked:
                print(f"[permissions] {thread_id}: BLOCKED by pattern {blocked}")
                store.append_audit_log(thread_id, "tool_call", {
                    "tool": tool_name, "target": target[:500],
                    "decision": "blocked", "pattern": blocked,
                })
                await post_fn(
                    f"🚫 Blocked a forbidden operation (pattern `{blocked}`). "
                    f"Agent was told to find another way."
                )
                return PermissionResultDeny(
                    message=f"Operation blocked by security policy (matched: {blocked}). "
                            f"Do not retry it; choose a safer approach."
                )
            resolution, reason = resolve_tool_approval(
                rule_decision=permission_decision(tool_name, input_data),
                policy=policy,
                tool_name=tool_name,
                input_data=input_data,
                auto_approved=approvals.is_auto_approved(thread_id),
            )
            if resolution == "deny":
                store.append_audit_log(thread_id, "tool_call", {
                    "tool": tool_name, "target": target[:500], "decision": reason,
                })
                return PermissionResultDeny(message="Denied by tool policy. Do not retry it.")

            if tool_name == "AskUserQuestion":
                description = _describe_ask_user_question(input_data)
                raw_answer = await approvals.request_answer(
                    thread_id, description, post_fn, session_store=store,
                )
                store.append_audit_log(thread_id, "tool_call", {
                    "tool": tool_name, "target": target[:500],
                    "decision": "answered" if raw_answer is not None else "no_answer",
                })
                if raw_answer is None:
                    return PermissionResultDeny(
                        message="The user did not answer in time. Proceed using "
                                "your best judgment, or ask again as plain text."
                    )
                answer = _resolve_ask_user_answer(input_data, raw_answer)
                return PermissionResultDeny(message=f"The user answered: {answer}")
            if resolution == "allow":
                if reason != "allow_rule":
                    store.append_audit_log(thread_id, "tool_call", {
                        "tool": tool_name, "target": target[:500], "decision": reason,
                    })
                return PermissionResultAllow()

            description = _describe_tool_call(tool_name, input_data)
            allowed = await approvals.request(
                thread_id, description, post_fn, platform.reply_hint, session_store=store,
            )
            store.append_audit_log(thread_id, "tool_call", {
                "tool": tool_name, "target": target[:500],
                "decision": "allow" if allowed else "deny",
            })
            if allowed:
                return PermissionResultAllow()
            return PermissionResultDeny(
                message="The user denied this action. Do not retry it; "
                        "ask the user how to proceed instead."
            )
        except Exception as e:
            print(f"[permissions] {thread_id}: CALLBACK ERROR: {e!r}")
            store.append_audit_log(thread_id, "tool_call", {
                "tool": tool_name, "decision": "error", "error": str(e),
            })
            try:
                await post_fn(
                    f"⚠️ Permission system error while evaluating `{tool_name}`: "
                    f"`{str(e)[:300]}` — denied as a precaution."
                )
            except Exception as post_err:
                print(f"[permissions] {thread_id}: also failed to notify: {post_err!r}")
            return PermissionResultDeny(
                message=f"Permission system error ({e}). The action was denied; "
                        f"tell the user to check the bot logs."
            )
    return callback


class DeepInfraRunner:
    """Class-based DeepInfra runner. One instance per bot process."""

    @classmethod
    def from_env(cls, model: str | None = None) -> "DeepInfraRunner":
        settings_for("deepinfra").require_api_key()
        return cls(model=model)

    #: Name used for the history directory and log prefixes.
    name = "deepinfra"

    def __init__(self, model: str | None = None):
        self._model: ModelSpec = resolve_model(model)
        self._clients: dict[str, DeepInfraAgentClient] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._current_tasks: dict[str, asyncio.Task] = {}
        self._interrupt_requested: set[str] = set()
        self._agentdb_middleware = None
        self._agentdb = None
        self._agentdb_api = AgentDBSurface()
        self._agent_id: str = "agent"
        # SPEC-007 M02: passive structured observation. The buffer store lives on
        # the runner so observation (in the client) and persistence (at finalize,
        # on the runner) share one object. Empty = feature inert.
        self._capture: dict[str, object] = {}
        self._turn_counters: dict[str, int] = {}
        self._session_workspace_paths: dict[str, str] = {}
        # Optional telemetry sink; None keeps default behaviour byte-identical.
        self._usage_sink = None
        # Optional per-agent tool scope; None keeps the existing approval ladder.
        self._tool_policy = None
        # Whether this AgentDB can exclude managed-guidance records from injection
        # by key. Set when the middleware is first used; guidance is omitted when
        # the exclusion is unavailable, because it could otherwise reach the model
        # through recall as well as through its configured selection.
        self._guidance_filtered: bool | None = None

    supports_tool_policy_veto = True

    def set_tool_policy(self, policy) -> None:
        """Install (or clear) a scoped ToolPolicy for this runner.

        A policy can veto a call with ``denies()`` before any approval path and
        pre-authorise a call with ``allows()``. Operator denials always take precedence.
        Pass ``None`` to clear the policy.
        """
        self._tool_policy = policy

    def set_usage_sink(self, sink) -> None:
        """Install (or clear) a callable receiving one UsageRecord per SDK attempt.

        Passing ``None`` restores session audit metering. Existing clients keep the sink
        they were built with; new clients pick up the current value.
        """
        self._usage_sink = sink

    async def set_model(self, value: str | None) -> ModelSpec:
        self._model = resolve_model(value)
        return self._model

    @property
    def current_model_id(self) -> str:
        """The model id in use. Single accessor so bots never guess an attr name."""
        return self._model.model_id

    def has_client(self, thread_id: str) -> bool:
        return thread_id in self._clients

    def _build_context_budget(self, model_id: str):
        """Resolve the model's context limit and build its budget.

        Raises ``ContextLimitUnresolved`` when no trustworthy limit exists. The
        message names the model and the exact variable to set; refusing here is
        deliberate, because the alternative is an unbounded window that only
        fails once the provider rejects a request.
        """
        from core.context.budget import ContextBudget

        return ContextBudget.for_model(
            model_id,
            provider="deepinfra",
            reserved_output=MAX_TOKENS,
        )

    def init_agentdb(self, db, platform: PlatformConfig) -> None:
        import core.config as _cfg
        storage = getattr(platform, "storage", None)
        enabled = storage.agentdb_enabled if storage is not None else _cfg.AGENTDB_ENABLED
        if not enabled:
            return
        try:
            from agentdb.adapters.middleware import AgentDBMiddleware
            # Provider-hosted OpenAI-compatible runtime: use the shared serverless
            # capability tier rather than borrowing another vendor's profile.
            from agentdb.adapters.capabilities import SERVERLESS_CAPABILITIES as CAPABILITIES
        except ImportError as e:
            # The package was present (core.agentdb.init_agentdb_for imports
            # it before calling here), so a failed adapter import is a real
            # installation problem — surface it instead of silently no-op'ing.
            raise RuntimeError(
                f"AgentDB is enabled but its adapters could not be imported: {e}. "
                "Reinstall 'agentdatabase' or set AGENTDB_ENABLED=false."
            ) from e
        self._agent_id = platform.agent_id
        self._agentdb = db
        # The exclusion is passed at construction, not applied afterwards: it has to
        # be in place when prepare_turn_async renders the memory block, not after a
        # turn has already rendered one.
        #
        # The option is only passed when this agentdb supports it, so an older
        # install constructs the middleware exactly as before rather than raising.
        from core.context.recall_exclusion import exclusion_is_active, middleware_kwargs

        # Configure the shared namespace exclusions before recall renders any records.
        self._agentdb_middleware = AgentDBMiddleware(
            db=db, agent_id=platform.agent_id, capabilities=CAPABILITIES,
            **middleware_kwargs(AgentDBMiddleware),
        )
        # Recorded so the runner declines to deliver guidance, and skips AgentDB
        # recall, when the exclusion did not take effect — either asset could
        # otherwise arrive by the generic path.
        self._guidance_filtered = exclusion_is_active(self._agentdb_middleware)
        self._agentdb_api.bind(self._agentdb_middleware)

    # --- AgentDB shared surfaces (see core/agentdb.py) -------------------
    def list_pending_conflicts(self) -> list:
        return self._agentdb_api.list_pending_conflicts()

    async def cancel(self, thread_id: str) -> bool:
        task = self._current_tasks.get(thread_id)
        if task is None or task.done():
            return False
        self._interrupt_requested.add(thread_id)
        task.cancel()
        return True

    async def close_client(self, thread_id: str) -> None:
        # SPEC-007 M02: flush any buffered turn BEFORE the client is dropped —
        # the write is refused without a durable archive, and the archive can
        # only be saved through the client still registered here.
        if thread_id in self._capture:
            flush_turn_experience(
                self._capture, thread_id, task_outcome_type="task_cancelled",
                db=self._agentdb, agent_id=self._agent_id, clients=self._clients,
            )
        client = self._clients.pop(thread_id, None)
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass
        if self._agentdb_middleware is not None:
            ws_path = self._session_workspace_paths.pop(thread_id, None)
            if ws_path:
                jsonl_path = str(Path(ws_path) / "session_summary.jsonl")
                try:
                    from core.agentdb import build_consolidation_llm_fn
                    llm_fn = build_consolidation_llm_fn("deepinfra")
                    await self._agentdb_middleware.end_session(
                        thread_id, jsonl_path,
                        run_consolidation=llm_fn is not None, llm_fn=llm_fn,
                    )
                except Exception as e:
                    print(f"[agentdb] end_session error: {e}")
        self._turn_counters.pop(thread_id, None)
        self._locks.pop(thread_id, None)

    async def close_all(self) -> None:
        for thread_id in list(self._clients.keys()):
            await self.close_client(thread_id)

    def _lock_for(self, thread_id: str) -> asyncio.Lock:
        if thread_id not in self._locks:
            self._locks[thread_id] = asyncio.Lock()
        return self._locks[thread_id]

    async def _get_or_create_client(
        self, thread_id: str, workspace_path: str,
        resume_session_id, post_fn, platform: PlatformConfig,
    ) -> tuple[DeepInfraAgentClient, SessionState]:
        submission = getattr(platform, "workflow_submission", None)
        if thread_id in self._clients:
            client = self._clients[thread_id]
            if getattr(client, "_workflow_submission", None) != submission:
                raise ValueError("workflow submission changed for an open runner client")
            return client, SessionState.SESSION_WARM
        store = platform.session_store
        storage = getattr(platform, "storage", None)
        artifact_dir = storage.artifact_dir if storage is not None else None
        history_store = JsonFileSessionStore.for_runner(store.base, self.name)
        state = classify_session(
            platform.session_store.get_session_meta(thread_id),
            self.has_client(thread_id),
        )
        skills_ctx = _skills_context()
        system_prompt = build_system_prompt(
            state=state,
            history_path=str(history_store.directory / f"{thread_id}.json"),
            workspace_path=workspace_path,
            # The system prompt also injects AgentDB memory (build_agentdb_block).
            # Same rule as the per-turn path: if the managed-guidance exclusion is
            # not confirmed active, AgentDB recall is not injected at all, so an
            # instruction cannot reach the model by a route nobody configured.
            agentdb_middleware=(
                self._agentdb_middleware if self._guidance_filtered is True else None
            ),
            session_id=thread_id,
            skills_manifest=skills_ctx.manifest,
        )
        skill_session = SkillSession(skills_ctx.catalog) if skills_ctx.enabled else None
        on_compact = None
        if self._agentdb is not None:
            db = self._agentdb
            agent_id = self._agent_id
            def on_compact(summary: str) -> None:
                # Persist the handover text. ``checkpoint()`` used to be called
                # first, as a tombstone marking that a session had compacted; it was
                # removed in agentdb 0.8.0 because nothing read it and it rendered as
                # content-free noise. It is gone from this call site too.
                #
                # Deliberately one operation, not two: the previous version shared a
                # single ``try`` with the removed call, so its AttributeError meant
                # the summary was never written — a missing method silently disabled
                # persistence instead of reporting it.
                try:
                    db.write_compaction_summary(
                        agent_id=agent_id, session_id=thread_id, summary=summary
                    )
                except Exception as e:
                    print(f"[agentdb] compaction persist error: {e}")
        _tool_pipeline = None
        if _cfg_tool_compression_enabled():
            from core.context.tool_pipeline import ToolResultPipeline
            _tool_pipeline = ToolResultPipeline(
                store.base, session_id=thread_id, workspace_id=workspace_path,
                artifact_dir=artifact_dir,
            )
        _index_holder: dict[str, Any] = {}

        def _failure_index_source():
            """Built lazily from the live archive on each call.

            Resolved at call time, not registry-construction time, so failures
            recorded since the registry was built are discoverable. The client
            is looked up through the holder because it is assigned immediately
            below and captured by reference.
            """
            from core.context.projection import FailureIndex, build_failure_records

            holder_client = _index_holder.get("client")
            if holder_client is None:
                return FailureIndex()
            executions = holder_client._executions
            if self._agentdb is not None:
                try:
                    binding = self._verified_restart_evidence_binding(thread_id, workspace_path, store.base)
                    if binding is not None:
                        from core.memory.restart_evidence import read_restart_receipts

                        recovered = read_restart_receipts(
                            self._agentdb, agent_id=self._agent_id, session_id=thread_id,
                            binding=binding, history_dir=history_store.directory,
                            messages=holder_client.messages,
                        )
                        live = executions.snapshot()
                        live_ids = {record.tool_call_id for record in live}
                        executions = ExecutionLog()
                        for record in recovered:
                            if record.tool_call_id not in live_ids:
                                executions.record(record)
                        for record in live:
                            executions.record(record)
                except Exception:
                    # Optional evidence must not prevent transcript fallback.
                    executions = holder_client._executions
            records = build_failure_records(
                holder_client.messages,
                session_id=thread_id,
                workspace_id=workspace_path,
                executions=executions,
            )
            return FailureIndex(records)

        client = DeepInfraAgentClient(
            capture_store=self._capture,
            model=self._model.model_id,
            context_window=self._model.context_window,
            tools=build_tools(
                workspace_path, store,
                output_cap=_OUTPUT_CAP, bash_timeout=_BASH_TIMEOUT_SECONDS,
                pipeline=_tool_pipeline,
                skills_catalog=skills_ctx.catalog if skills_ctx.enabled else None,
                failure_index_source=_failure_index_source,
                workflows_enabled=_cfg.AGENTGATE_WORKFLOWS_ENABLED,
                workflow_registry_dir=_cfg.AGENTGATE_WORKFLOW_REGISTRY_DIR,
                source_role="implementer",
                requested_by=f"agent:{platform.agent_id if submission is not None else self.name}",
                workflow_submission=submission,
            ),
            system_prompt=system_prompt,
            can_use_tool=_make_permission_callback(
                thread_id, post_fn, platform, self._interrupt_requested,
                policy=self._tool_policy,
            ),
            session_id=thread_id,
            session_store=history_store,
            on_compact=on_compact,
            tool_pipeline=_tool_pipeline,
            skills_context=skills_ctx if skills_ctx.enabled else None,
            skill_session=skill_session,
            usage_sink=self._usage_sink,
            diagnostic_sink=getattr(store, "append_audit_log", None),
        )
        # CLM: resolve the model's context limit and attach the hard gate. A
        # failure to resolve propagates immediately — that is the fix for the
        # class of defect where a blank window silently disabled every guard.
        client._budget = self._build_context_budget(self._model.model_id)
        client._workspace_id = workspace_path
        # The raw-result archive must exist whether or not optional compression
        # is enabled. Built here unconditionally so "preserved in the archive"
        # is a guarantee, not a side effect of a feature flag.
        from core.context.artifacts import ArtifactStore
        _artifact_root = _cfg.TOOL_ARTIFACT_DIR.strip()
        client._artifact_store = ArtifactStore(
            artifact_dir if artifact_dir is not None else (
                Path(_artifact_root) if _artifact_root else Path(store.base) / "_artifacts"
            )
        )
        # Resolve the failure-index handler against the live client, so it reads
        # the archive as it stands at call time rather than a stale snapshot.
        _index_holder["client"] = client
        await client.connect()
        client._workflow_submission = submission
        self._clients[thread_id] = client
        self._session_workspace_paths[thread_id] = workspace_path
        # The state is only observable HERE: once the client is stored,
        # has_client() is True and every later turn looks warm. Callers need
        # it to decide whether this turn is a session boundary.
        return client, state

    def _repo_candidates(
        self, thread_id: str, workspace_path: str, store_base: str,
    ) -> list[str] | None:
        """Paths this *session* has evidence for, for root resolution.

        Returns ``None`` when the session has not established where it is
        working, which means no repo map is injected at all.

        This deliberately does **not** consult ``ADDITIONAL_DIRS`` wholesale.
        That list is the operator's registry of everything the agent may reach;
        passing all of it made ``find_repo_root`` return the first entry that
        happened to be a repository, so every session received a map of
        whichever project the operator listed first — regardless of the task. A
        wrong map is worse than no map, because a model cannot tell one from the
        other.

        Evidence comes from the session's own turns: paths they name that
        actually exist on disk, read from the persisted history. The workspace is
        included last — it is authoritative only when it is itself a repository,
        and ``find_repo_root`` already refuses to map an enclosing checkout it
        merely sits inside.
        """
        candidates: list[str] = []

        try:
            candidates.extend(self._paths_named_in_history(thread_id, store_base))
        except Exception:
            pass

        candidates.append(workspace_path)
        return candidates or None

    def _managed_guidance_text(
        self, binding: tuple[str, str] | None,
    ) -> str:
        """Resolve the one maintainer instruction for this turn, or ``""``.

        The binding identifies the current work item's repository and task.

        This runs on **every** request, not once per session, so a withdrawal or a
        scope switch takes effect immediately and a resumed session cannot replay a
        stale instruction. The resolved text is returned for this request only; it
        is not written into history.
        """
        try:
            import core.config as _c
            from core.context.managed_guidance import ResolvedScope, resolve_managed_guidance

            selections, _problems = _c.managed_guidance_selections()
            if not selections or self._agentdb is None or binding is None:
                return ""

            # Managed guidance needs an agentdb that can answer "is this key
            # exactly one readable record?" (select_unique, 0.9.0+). An older
            # install omits the feature rather than guessing with read(), which
            # returns an arbitrary sibling when a repeat write left several.
            select_unique = getattr(self._agentdb, "select_unique", None)
            if select_unique is None:
                return ""
            # Without the key-based exclusion, an instruction could reach the model
            # through recall as well as through this selection, so the feature is
            # omitted rather than delivered twice.
            if self._guidance_filtered is not True:
                return ""

            work_repo, work_task = binding

            scope = ResolvedScope(
                repository_id=work_repo,
                task_type=work_task,
                agent_id=getattr(_c, "AGENTGATE_MANAGED_GUIDANCE_AGENT_ID", "agentgate"),
            )
            resolved = resolve_managed_guidance(
                selections=selections,
                scope=scope,
                # A repeat write leaves live siblings under one key, and read()
                # returns an arbitrary one. The configured key is only meaningful
                # if it resolves to exactly one readable record, so the lookup
                # resolves uniqueness and the record together (agentdb>=0.9.0).
                select_unique=select_unique,
            )
            return resolved.text if resolved is not None else ""
        except Exception:
            # Guidance is optional: never cost a turn.
            return ""

    def _verified_restart_evidence_binding(
        self, thread_id: str, workspace_path: str, store_base: str,
    ) -> tuple[str, str] | None:
        """Host-attested (turn ID, archive reference) for this logical session.

        The standard bot path has no durable logical-session attestation. Leave
        recovery off unless a trusted host supplies the exact immutable evidence.
        """
        return None

    def _verified_work_item_binding(
        self, thread_id: str, workspace_path: str, store_base: str,
    ) -> tuple[str, str] | None:
        """The verified (repository, task_type) for this thread, or ``None``.

        **Returns None on this runtime, and that is the intended behaviour.**

        Managing guidance needs the host to establish which repository and task the
        *current work item* is for. Nothing in the open-model runtime path does:

        * ``workspace_path`` is a scratch directory
          (``agent-sessions/<platform>/<thread>/workspace``), which every tool is
          bound to but which names no repository;
        * ``ADDITIONAL_DIRS`` is the operator's registry of everything the agent may
          reach, not what this thread is working on;
        * a path mentioned in conversation history is not a binding — the model or
          the user can name any path;
        * a process-wide configured value is not a binding either, because a shared
          bot serves several threads.

        Overriding this in a runtime that *does* have a per-session binding is the
        intended extension point: return the verified pair and selected guidance
        and parent asset discovery become active within that scope and the caller's
        AgentDB permissions.

        ``managed_guidance_unavailable_reason(filtered=..., bound=False)`` reports
        this state.
        """
        return None

    def _paths_named_in_history(
        self, thread_id: str, store_base: str, limit: int = 40,
    ) -> list[str]:
        """Absolute paths the session's own turns mention, longest-standing first.

        Reads the persisted history only — never the provider's transcript — so
        this works the same for every open-model runner and costs one file read.
        """
        from core.history import JsonFileHistoryStore
        from core.context.dir_evidence import extract_existing_dirs

        directory = JsonFileHistoryStore.for_runner(store_base, self.name)
        try:
            messages = directory.load(thread_id)
        except Exception:
            return []

        seen: list[str] = []
        for message in messages or []:
            if message.get("role") != "user":
                continue
            for path in extract_existing_dirs(
                str(message.get("content") or ""),
                workspace_path=self._session_workspace_paths.get(thread_id, ""),
            ):
                if path not in seen:
                    seen.append(path)
        return seen[:limit]

    async def run_prompt(
        self, thread_id: str, workspace_path: str, prompt: str,
        resume_session_id, post_fn, message_id=None, platform: PlatformConfig = None,
    ) -> tuple[str, str]:
        if platform is None:
            raise ValueError("platform is required")
        capture = None

        def flush_capture(outcome_type: str) -> None:
            if capture is not None and self._capture.get(thread_id) is capture:
                flush_turn_experience(
                    self._capture, thread_id, task_outcome_type=outcome_type,
                    db=self._agentdb, agent_id=self._agent_id, clients=self._clients,
                )

        async def _record_outcome(response_text: str, outcome_type: str, outcome_value: float) -> None:
            if self._agentdb_middleware is None:
                return
            try:
                await self._agentdb_middleware.finalize_turn_async(
                    session_id=thread_id,
                    model_response=response_text,
                    message_id=message_id or thread_id,
                    outcome_type=outcome_type,
                    outcome_value=outcome_value,
                )
            except Exception as e:
                print(f"[agentdb] finalize_turn_async error: {e}")
            finally:
                # SPEC-007 M02 (Q-10): flush this turn's observation after the
                # evidence it references is durable. Finalization is not success
                # — the turn's own outcome is recorded on the experience, and an
                # interrupted turn is labelled as such.
                flush_capture(outcome_type)
        async with self._lock_for(thread_id):
            self._current_tasks[thread_id] = asyncio.current_task()
            try:
                client, _state = await self._get_or_create_client(
                    thread_id, workspace_path, resume_session_id, post_fn, platform,
                )
                # Mode C: //skill-name invocation (shared parsing/activation).
                invocation = resolve_invocation(
                    prompt, client._skills_context, client._skill_session,
                    client._skill_turn + 1,
                )
                if invocation.error_reply is not None:
                    return invocation.error_reply, client.session_id
                prompt = invocation.task
                # Every contribution to this turn's context goes through
                # core.injection, which keeps AgentGate's environment knowledge
                # and AgentDB's memory as separate, declared assets. They used to
                # share one variable, so whichever ran last silently won: with
                # AgentDB enabled the repo map was discarded, with it disabled the
                # map was re-sent on every turn. Scope is explicit now, and a
                # boundary-only asset is injected on the turn that opens the
                # session, not on every turn inside it.
                _memory_parts = None
                # AgentDB recall is skipped entirely when the managed-guidance
                # exclusion is not confirmed active. Without it a recalled block
                # could carry an instruction that must only arrive through its
                # selection, and could carry it on a turn whose scope does not
                # apply. Skipping the whole recall path is honest: the turn
                # completes with no recalled memory rather than with memory that
                # may contain guidance by the wrong route.
                if self._agentdb_middleware is not None and self._guidance_filtered is True:
                    # Entries whose directory is gone would otherwise be
                    # re-injected as "session directories" every turn.
                    prune_session_directories(self._agentdb_middleware, thread_id)
                    _messages, _ = await self._agentdb_middleware.prepare_turn_async(
                        user_query=prompt,
                        session_id=thread_id,
                        working_dirs=[workspace_path] + list(ADDITIONAL_DIRS),
                    )
                    _memory_parts = [
                        m["content"] for m in _messages
                        if m.get("role") in ("system", "user") and m["content"] != prompt
                    ]
                binding = None
                scoped_memory_parts = []
                if self._agentdb is not None and self._guidance_filtered is True:
                    try:
                        binding = self._verified_work_item_binding(
                            thread_id, workspace_path, platform.session_store.base,
                        )
                        if binding is not None:
                            scoped_memory_parts = await asyncio.to_thread(
                                discover_parent_assets, self._agentdb,
                                agent_id=self._agent_id, binding=binding,
                            )
                    except Exception:
                        # Scoped memory is optional. A failed lookup contributes no records.
                        pass
                _managed_text = self._managed_guidance_text(binding)

                _injections = build_turn_injections(
                    _state,
                    workspace_path=workspace_path,
                    additional_dirs=ADDITIONAL_DIRS,
                    # Only computed at a boundary: it reads history, and a warm
                    # turn has no use for it.
                    repo_candidates=(
                        self._repo_candidates(
                            thread_id, workspace_path, platform.session_store.base,
                        )
                        if _state is not SessionState.SESSION_WARM else None
                    ),
                    agentdb_memory_parts=_memory_parts,
                    scoped_memory_parts=scoped_memory_parts,
                    # Resolved on every request, not at the session boundary: a
                    # withdrawal or scope switch must take effect on the next
                    # turn, and a resume must not replay a stale instruction.
                    managed_guidance_text=_managed_text,
                    nudge=client.skills_recommendation(prompt),
                )
                if self._agentdb is not None:
                    capture = begin_turn_capture(
                        self._capture, thread_id, store_base=platform.session_store.base,
                        runner_name=self.name, message_id=message_id,
                        workspace_path=self._session_workspace_paths.get(thread_id, workspace_path),
                    )
                await client.query(
                    prompt, ephemeral_context=_injections.compose() or None,
                    explicit_skill_message=invocation.explicit_message,
                    message_id=message_id,
                )
                text_parts: list[str] = []
                async for message in client.receive_response():
                    if isinstance(message, AssistantMessage):
                        for block in message.content:
                            if isinstance(block, TextBlock):
                                text_parts.append(block.text)
                    elif isinstance(message, ResultMessage):
                        if message.is_error:
                            raise RuntimeError(message.result or "DeepInfra agent error")
                response_text = "\n".join(text_parts).strip()
                if self._agentdb_middleware is not None:
                    turn_num = self._turn_counters.get(thread_id, 0)
                    record_tool_work_context(self._agentdb_middleware, thread_id, turn_num, capture)
                    self._turn_counters[thread_id] = turn_num + 1
                await _record_outcome(response_text, "task_complete", 1.0)
                # Return resume_session_id unchanged — DeepInfra uses its own
                # history store; the registry's session_id belongs to the Claude backend.
                return response_text, resume_session_id
            except asyncio.CancelledError:
                if thread_id in self._interrupt_requested:
                    await _record_outcome("", "task_cancelled", 0.0)
                    raise TaskInterrupted("Task cancelled by user.")
                flush_capture("task_cancelled")
                raise
            except TaskInterrupted:
                await _record_outcome("", "task_cancelled", 0.0)
                raise
            except RuntimeError:
                await _record_outcome("", "task_failed", 0.0)
                raise
            except Exception as e:
                await _record_outcome("", "task_failed", 0.0)
                await self.close_client(thread_id)
                raise RuntimeError(f"DeepInfra error: {e}") from e
            finally:
                self._current_tasks.pop(thread_id, None)
                self._interrupt_requested.discard(thread_id)
