"""
Fireworks runner — OpenAI-compatible chat-completions endpoint.

No `claude` binary required. Bring your own FIREWORKS_API_KEY.

Rides on the `openai` package with a Fireworks base_url, so no vendor SDK is
needed — this runner works from the base requirements.
"""
from __future__ import annotations

import asyncio

from core.memory.observe import observe_tool_call
import fnmatch
import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from openai import AsyncOpenAI

import core.approvals as approvals
from core.tool_policy import decide, policy_allows
import core.config as _cfg
from core.config import (
    ADDITIONAL_DIRS,
    BLOCKED_PATTERNS,
    CLAUDE_SETTINGS,
    SDK_ALLOWED_TOOLS,
)
from core.agentdb import AgentDBSurface, prune_session_directories
from core.context.cache_key import cache_key_kwargs, retry_without_cache_key
from core.history import JsonFileHistoryStore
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
from runners.open_model_response import completion_error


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
    context_window: int


DEFAULT_MODEL_NAME = "minimax-m3"
DEFAULT_CONTEXT_WINDOW = 512_000

# All provider configuration comes from core.providers (single source of truth).
_SETTINGS = settings_for("fireworks")

TEMPERATURE = _SETTINGS.temperature if _SETTINGS.temperature is not None else 0.2
MAX_TOKENS = _SETTINGS.max_tokens if _SETTINGS.max_tokens is not None else 4096


def _parse_full_model_id(model_id: str) -> tuple[str, str] | None:
    parts = model_id.split("/")
    if len(parts) == 4 and parts[0] == "accounts" and parts[2] == "models":
        return parts[1], parts[3]
    return None


import re as _re


def _extract_files(text: str) -> list[str]:
    return _re.findall(r'(?:[\w./\-]+/[\w.\-]+\.\w{1,6}|/[\w./\-]+\.\w{1,6})', text)


def _extract_dirs(text: str, workspace_path: str = "") -> list[str]:
    """Directories the turn mentions that actually exist (see core.context)."""
    from core.context.dir_evidence import extract_existing_dirs
    return extract_existing_dirs(text, workspace_path=workspace_path)


def resolve_model(value: str | None) -> ModelSpec:
    raw = value or DEFAULT_MODEL_NAME
    parsed = _parse_full_model_id(raw)
    if parsed:
        _account_id, name = parsed
        model_id = raw
    else:
        name = raw
        model_id = f"accounts/fireworks/models/{raw}"
    return ModelSpec(name, model_id, DEFAULT_CONTEXT_WINDOW)


# ---------------------------------------------------------------------------
# History trimming / compaction
# ---------------------------------------------------------------------------

TOKEN_CHAR_RATIO = 3.5
HISTORY_RESERVE_TOKENS = 2000

SUMMARY_MODEL_ID = _SETTINGS.summary_model or "accounts/fireworks/models/llama-v3p1-8b-instruct"
SUMMARY_MAX_TOKENS = _SETTINGS.summary_max_tokens if _SETTINGS.summary_max_tokens is not None else 3072
SUMMARY_TEMPERATURE = _SETTINGS.summary_temperature if _SETTINGS.summary_temperature is not None else 0.2
SUMMARY_CHUNK_CHARS = _SETTINGS.summary_chunk_chars
COMPACT_TRIGGER_RATIO = 0.7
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

    def __init__(self, directory: str | Path = "./fw_sessions"):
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
_OUTPUT_CAP = settings_for("fireworks").tool_output_cap
_BASH_TIMEOUT_SECONDS = settings_for("fireworks").bash_timeout_seconds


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
# FireworksAgentClient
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


class FireworksAgentClient:
    def __init__(
        self,
        model: str,
        api_key: Optional[str] = None,
        tools: Optional[dict[str, Tool]] = None,
        system_prompt: Optional[str] = None,
        can_use_tool: Optional[CanUseTool] = None,
        session_id: Optional[str] = None,
        session_store: Optional[SessionStore] = None,
        max_tool_iterations: int = settings_for("fireworks").max_tool_iterations,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        on_compact: Optional[Callable[[str], None]] = None,
        tool_pipeline=None,
        skills_context=None,
        skill_session=None,
        usage_sink=None,
        capture_store=None,
    ):
        self.model = model
        self._usage_sink = usage_sink
        self.context_window = context_window
        api_key = api_key or settings_for("fireworks").api_key
        if not api_key:
            raise ValueError("Set FIREWORKS_API_KEY or pass api_key=")
        settings = settings_for("fireworks")
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=settings.base_url or "https://api.fireworks.ai/inference/v1",
        )
        self.tools = tools if tools is not None else {}
        self.system_prompt = system_prompt
        self.can_use_tool = can_use_tool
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
        # SPEC-007 M02: per-session capture buffers (empty = inert).
        # Shared by reference with the runner: a copy would split
        # observation from finalization.
        self._capture: dict[str, object] = (
            capture_store if capture_store is not None else {}
        )
        # Open-model skills (OFF by default); see runners/local.py.
        self._skills_context = skills_context
        self._skill_session = skill_session
        self._skill_turn = 0
        self._explicit_skill_message = None

    async def connect(self) -> None:
        self.messages = apply_system_prompt(
            self.session_store.load(self.session_id), self.system_prompt
        )

    async def query(self, prompt: str, ephemeral_context: Optional[str] = None,
                    explicit_skill_message: Optional[dict] = None) -> None:
        # A new user turn gets a fresh retry budget. The F3 tracker is created
        # once per client and reset only by a *success*, so a turn that ended at
        # the limit left the counter sitting on it. The next turn then began
        # already exhausted: its first failure tripped the guard and the model
        # got no retry at all — for the rest of the session. The bound is meant
        # to stop one turn spiralling, not to ration attempts across a
        # conversation.
        self._repeat_tracker = RepeatTracker()
        self.messages.append({"role": "user", "content": prompt})
        self._ephemeral_context = ephemeral_context
        # Explicit //skill body is a lower-trust user message (spec §5), added
        # after the task so normal lifecycle rules apply — never a system role.
        self._explicit_skill_message = explicit_skill_message
        if explicit_skill_message is not None:
            self.messages.append(explicit_skill_message)
        self._skill_turn += 1

    def _trim_history(self) -> None:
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
        budget = max(self.context_window - MAX_TOKENS - HISTORY_RESERVE_TOKENS - ephemeral_tokens, MAX_TOKENS)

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
            print(f"[fireworks] trimmed {dropped} oldest turn(s) from session {self.session_id}")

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

    async def _maybe_compact_history(self) -> None:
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
        budget = max(self.context_window - MAX_TOKENS - HISTORY_RESERVE_TOKENS - ephemeral_tokens, MAX_TOKENS)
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
            completion = await self._client.chat.completions.create(
                model=SUMMARY_MODEL_ID,
                max_tokens=SUMMARY_MAX_TOKENS,
                temperature=SUMMARY_TEMPERATURE,
                messages=[
                    {"role": "system", "content": build_summary_prompt()},
                    {"role": "user", "content": transcript},
                ],
            )
            summary = completion.to_dict()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            print(f"[fireworks] compaction failed for session {self.session_id}: {e}")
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
        print(f"[fireworks] compacted {n_compacted} oldest turn(s) in session {self.session_id}")
        if self.on_compact is not None:
            try:
                self.on_compact(summary)
            except Exception as e:
                print(f"[agentdb] on_compact callback error: {e}")

    def _reasoning_state(self):
        if self._reasoning is None:
            import core.commands as _commands
            self._reasoning = _commands.reasoning_state_for(self._thread_id or "default")
        return self._reasoning

    def _reasoning_kwargs(self) -> dict:
        state = self._reasoning_state()
        if state.level == "off":
            return {}
        resolution = resolve_reasoning("fireworks", self.model)
        return build_request_kwargs(resolution, state.level, self.model)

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

    def _emit_usage(self, data: dict) -> None:
        """Report this response's token usage to the optional sink (best-effort).

        No-ops when no sink is configured, so default behaviour is unchanged.
        """
        if self._usage_sink is None:
            return
        from core.handoff.usage import normalize_usage, safe_emit
        record = normalize_usage(
            data,
            runner="fireworks",
            model_id=self.model,
            session_key=self.session_id,
        )
        safe_emit(self._usage_sink, record)

    async def _call_fireworks(self) -> dict:
        await self._maybe_compact_history()
        self._trim_history()
        outgoing = self._build_outgoing_messages()
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            "temperature": TEMPERATURE,
            "messages": outgoing,
        }
        if self.tools:
            kwargs["tools"] = [t.schema for t in self.tools.values()]
        kwargs.update(self._reasoning_kwargs())
        cache_kwargs = cache_key_kwargs("fireworks", self.session_id)
        try:
            try:
                completion = await self._client.chat.completions.create(
                    **kwargs, **cache_kwargs
                )
            except Exception as exc:
                # A server that rejects the cache key must not cost the turn.
                if not cache_kwargs or not retry_without_cache_key(exc):
                    raise
                completion = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            state = self._reasoning_state()
            if state.level != "off":
                state.state, state.detail = classify_reasoning_outcome(
                    request_failed=True, error_message=str(exc), reasoning_text="",
                )
                if state.state == "rejected":
                    state.level = "off"
            raise
        data = completion.to_dict()
        self._record_reasoning(data)
        self._emit_usage(data)
        return data

    @property
    def _max_tool_result_chars(self) -> int:
        budget = max(self.context_window - MAX_TOKENS - HISTORY_RESERVE_TOKENS, MAX_TOKENS)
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
        return ToolResult(text=await asyncio.to_thread(tool.handler, args))

    async def _summarize_tool_result(self, result: str, tool_name: str) -> str:
        cap = self._max_tool_result_chars
        chunk_size = SUMMARY_CHUNK_CHARS
        chunks = [result[i:i + chunk_size] for i in range(0, len(result), chunk_size)]
        n = len(chunks)
        per_chunk_tokens = max(50, min(SUMMARY_MAX_TOKENS, int(cap / (n * TOKEN_CHAR_RATIO))))

        async def _do_summarize(text: str, label: str, max_tok: int) -> str:
            try:
                completion = await self._client.chat.completions.create(
                    model=SUMMARY_MODEL_ID,
                    max_tokens=max_tok,
                    temperature=SUMMARY_TEMPERATURE,
                    messages=[
                        {"role": "system", "content": build_summary_prompt()},
                        {"role": "user", "content": (
                            f"Summarize this '{tool_name}' tool output ({label}), "
                            f"preserving all technical details:\n\n{text}"
                        )},
                    ],
                )
                return completion.to_dict()["choices"][0]["message"]["content"].strip()
            except Exception as e:
                print(f"[fireworks] tool result summarization failed ({label}): {e}")
                return ""

        labels = [f"part {i + 1}/{n}" if n > 1 else "full content" for i in range(n)]
        summaries = list(await asyncio.gather(*[
            _do_summarize(c, l, per_chunk_tokens) for c, l in zip(chunks, labels)
        ]))
        valid = [s for s in summaries if s]

        if not valid:
            return (result[:cap]
                    + f"\n...[{len(result):,} chars — summarization failed, truncated at {cap:,}]")

        combined = "\n\n".join(valid)
        if len(combined) > cap:
            final = await _do_summarize(combined[:chunk_size], "final merge", SUMMARY_MAX_TOKENS)
            if final:
                return final
            return combined[:cap] + f"\n...[truncated after summarization, {len(combined):,} chars]"
        return combined


    def _record_execution(self, tool_call_id: str, tool: str,
                          status: str, failure_kind: str,
                          executed: bool = True) -> None:
        """Record what this execution was, off the provider-facing message.

        Kept separate from the ``tool`` message so the request body keeps the
        exact shape the API expects — no extra keys, and therefore nothing to
        strip before sending.
        """
        self._executions.record(ExecutionRecord(
            tool_call_id=tool_call_id, tool=tool, status=status,
            failure_kind=failure_kind, executed=executed,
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

    # --- SPEC-007 M02: passive structured observation -------------------
    async def receive_response(self):
        for _ in range(self.max_tool_iterations):
            try:
                data = await self._call_fireworks()
            except Exception as e:
                from openai import (
                    APIConnectionError,
                    APIStatusError,
                    AuthenticationError,
                    RateLimitError,
                )

                if isinstance(
                    e, (RateLimitError, AuthenticationError, APIStatusError, APIConnectionError)
                ):
                    yield ResultMessage(
                        session_id=self.session_id, is_error=True,
                        result=f"Fireworks API error: {e}",
                    )
                    return
                yield ResultMessage(
                    session_id=self.session_id, is_error=True,
                    result=f"Fireworks error: {e}",
                )
                return

            choice = data["choices"][0]
            msg = choice["message"]
            tool_calls = msg.get("tool_calls") or []
            content = msg.get("content")
            error = completion_error(
                choice.get("finish_reason"), content, has_tool_calls=bool(tool_calls),
            )
            if error:
                # Preserve the user's turn and any tools that already completed.
                self.session_store.save(self.session_id, self.messages)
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

                # Skill instructions must be returned exactly: bypass lossy
                # compression and cap-based summarisation for skill_read.
                _is_skill_read = self._skill_session is not None and is_skill_read_tool(name)
                if self._tool_pipeline is not None and not _is_skill_read:
                    result_text = self._tool_pipeline.process(
                        result_text, tool_name=name)
                cap = self._max_tool_result_chars
                if not _is_skill_read and len(result_text) > cap:
                    print(f"[fireworks] tool '{name}' returned {len(result_text):,} chars "
                          f"(cap {cap:,}) — chunk-summarizing")
                    result_text = await self._summarize_tool_result(result_text, name)

                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result_text,
                })
                # SPEC-007 M02: observe at the execution boundary; the index is
                # exact because the tool message was just appended.
                observe_tool_call(
                    self._capture, self.session_id,
                    tool_call_id=tc["id"], tool=name, status=status,
                    failure_kind=failure_kind, executed=_executed,
                    message_index=len(self.messages) - 1,
                    outcome=(_res.outcome if _res is not None else None),
                )
                # F4: execution metadata is recorded in a SEPARATE execution
                # record, never on the provider-facing message. The message
                # keeps the exact shape the API expects, so nothing has to be
                # stripped later.
                self._record_execution(tc["id"], name, status, failure_kind,
                                       executed=_executed)
                # F3: bound repeated equivalent failures. Success resets the
                # streak; a different failure is debugging, not a spiral.
                if status == "ok":
                    self._repeat_tracker.record_success()
                elif self._repeat_tracker.record_failure(FailureSignature.build(
                    name, failure_kind or "execution", args,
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
# FireworksRunner — class-based API (implements runners.base.Runner protocol)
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

            decision = permission_decision(tool_name, input_data)
            if decision == "deny":
                store.append_audit_log(thread_id, "tool_call", {
                    "tool": tool_name, "target": target[:500], "decision": "deny_rule",
                })
                return PermissionResultDeny(
                    message="Denied by security policy rule. Do not retry it; "
                            "ask the user how to proceed instead."
                )
            if decision == "allow":
                return PermissionResultAllow()

            resolution = decide(
                rule_decision=decision,
                policy=policy,
                tool_name=tool_name,
                input_data=input_data,
                auto_approved=approvals.is_auto_approved(thread_id),
            )
            if resolution == "allow":
                store.append_audit_log(thread_id, "tool_call", {
                    "tool": tool_name, "target": target[:500],
                    "decision": "policy_allow" if policy_allows(policy, tool_name, input_data)
                                else "auto_allow",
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


class FireworksRunner:
    """Class-based Fireworks runner. One instance per bot process."""

    #: Name used for the history directory and log prefixes.
    name = "fireworks"

    def __init__(self, model: str | None = None):
        # SPEC-007 M02: per-session capture buffers, shared by reference
        # with the client so observation and finalization use one object.
        self._capture: dict[str, object] = {}
        self._model: ModelSpec = resolve_model(
            model or settings_for("fireworks").model
        )
        self._clients: dict[str, FireworksAgentClient] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._current_tasks: dict[str, asyncio.Task] = {}
        self._interrupt_requested: set[str] = set()
        self._agentdb_middleware = None
        self._agentdb = None
        self._agentdb_api = AgentDBSurface()
        self._agent_id: str = "agent"
        self._turn_counters: dict[str, int] = {}
        self._session_workspace_paths: dict[str, str] = {}
        # Optional telemetry sink; None keeps default behaviour byte-identical.
        self._usage_sink = None
        # Optional per-agent tool scope; None keeps the existing approval ladder.
        self._tool_policy = None

    def set_tool_policy(self, policy) -> None:
        """Install (or clear) a scoped ToolPolicy for this runner.

        ``None`` restores the existing ladder: deny rules, allow rules, thread-wide
        auto-approve, then a human prompt. A policy only pre-authorises calls that would
        otherwise ask, and never overrides a deny rule.
        """
        self._tool_policy = policy

    def set_usage_sink(self, sink) -> None:
        """Install (or clear) a UsageRecord sink. None restores default behaviour."""
        self._usage_sink = sink

    async def set_model(self, value: str | None) -> ModelSpec:
        """Resolve model and optionally look up its context window from Fireworks."""
        spec = resolve_model(value)
        api_key = settings_for("fireworks").api_key
        if api_key:
            # Best-effort catalog lookup over the same OpenAI-compatible client,
            # so no second SDK is needed. Any failure keeps the fallback window,
            # except a definitive "not found", which is worth telling the user.
            try:
                parsed = _parse_full_model_id(spec.model_id)
                account_id, name = parsed if parsed else ("fireworks", spec.model_id)
                async with AsyncOpenAI(
                    api_key=api_key,
                    base_url=settings_for("fireworks").base_url
                    or "https://api.fireworks.ai/inference/v1",
                ) as client:
                    model = await client.models.retrieve(
                        name, extra_query={"account_id": account_id}
                    )
                context_length = getattr(model, "context_length", None)
                if context_length:
                    spec = ModelSpec(spec.name, spec.model_id, context_length)
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status == 404:
                    print(f"[fireworks] warning: '{spec.model_id}' not found in catalog")
                else:
                    print(f"[fireworks] warning: could not confirm context window for "
                          f"'{spec.model_id}' ({e}); using fallback {spec.context_window}")
        self._model = spec
        return self._model

    @property
    def current_model_id(self) -> str:
        """The model id in use. Single accessor so bots never guess an attr name."""
        return self._model.model_id

    def has_client(self, thread_id: str) -> bool:
        return thread_id in self._clients

    def init_agentdb(self, db, platform: PlatformConfig) -> None:
        import core.config as _cfg
        storage = getattr(platform, "storage", None)
        enabled = storage.agentdb_enabled if storage is not None else _cfg.AGENTDB_ENABLED
        if not enabled:
            return
        try:
            from agentdb.adapters.middleware import AgentDBMiddleware
            from agentdb.adapters.capabilities import SERVERLESS_CAPABILITIES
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
        from core.context.recall_exclusion import middleware_kwargs

        # Compaction summaries are excluded from generic recall here too: a handover
        # belongs to the session that wrote it, whichever runner reads the store.
        # Selected guidance is not delivered by this runner, so its namespace is not
        # part of this runner's exclusion (see the managed-guidance policy in #50).
        self._agentdb_middleware = AgentDBMiddleware(
            db=db, agent_id=platform.agent_id, capabilities=SERVERLESS_CAPABILITIES,
            **middleware_kwargs(AgentDBMiddleware, include_guidance=False),
        )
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
        if thread_id in getattr(self, "_capture", {}):
            self._persist_turn_experience(thread_id, "task_cancelled")
            self._capture.pop(thread_id, None)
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
                    llm_fn = build_consolidation_llm_fn("fireworks")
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
    ) -> tuple[FireworksAgentClient, SessionState]:
        if thread_id in self._clients:
            # Warm: this turn is a later turn inside an open session.
            return self._clients[thread_id], SessionState.SESSION_WARM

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
            agentdb_middleware=self._agentdb_middleware,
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
        client = FireworksAgentClient(
            capture_store=self._capture,
            model=self._model.model_id,
            context_window=self._model.context_window,
            tools=build_tools(
                workspace_path, store,
                output_cap=_OUTPUT_CAP, bash_timeout=_BASH_TIMEOUT_SECONDS,
                pipeline=_tool_pipeline,
                skills_catalog=skills_ctx.catalog if skills_ctx.enabled else None,
                workflows_enabled=_cfg.AGENTGATE_WORKFLOWS_ENABLED,
                workflow_registry_dir=_cfg.AGENTGATE_WORKFLOW_REGISTRY_DIR,
                source_role="implementer",
                requested_by=f"agent:{self.name}",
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
        )
        await client.connect()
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

    def _persist_turn_experience(self, session_id: str, task_outcome_type: str) -> None:
        """Flush this turn through the shared finalization path. Never raises.

        Order, write gate, scope and buffer cleanup live in
        ``core.memory.observe.flush_turn_experience``; only this runner's
        history-save and scope evidence are supplied here.
        """
        from core.memory.observe import (
            flush_session_history, flush_turn_experience, resolve_scope_metadata,
        )

        workspace = self._session_workspace_paths.get(session_id, "")
        store_base = getattr(getattr(self, "_platform", None), "session_store", None)
        store_base = getattr(store_base, "base", "")
        scope = resolve_scope_metadata(
            workspace_path=workspace,
            candidates=(
                self._repo_candidates(session_id, workspace, store_base)
                if workspace else None
            ),
            # No runner holds environment state; the label resolves from
            # AGENTGATE_ENV or the single-deployment default (see
            # ``core.memory.observe.environment_label``). Nothing invented here.
            environment="",
        )
        flush_turn_experience(
            self._capture, session_id,
            turn_num=self._turn_counters.get(session_id, 0),
            task_outcome_type=task_outcome_type,
            db=self._agentdb,
            agent_id=getattr(self, "_agent_id", "unknown"),
            persist_history=lambda: flush_session_history(self._clients, session_id),
            scope=scope,
        )

    async def run_prompt(
        self, thread_id: str, workspace_path: str, prompt: str,
        resume_session_id, post_fn, message_id=None, platform: PlatformConfig = None,
    ) -> tuple[str, str]:
        if platform is None:
            raise ValueError("platform is required")

        async def _record_outcome(response_text: str, outcome_type: str, outcome_value: float) -> None:
            if self._agentdb_middleware is not None:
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
            # SPEC-007 M02 (Q-10): flush after the evidence is durable; the
            # shared path clears the buffer on every terminal outcome.
            self._persist_turn_experience(thread_id, outcome_type)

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
                if self._agentdb_middleware is not None:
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
                    nudge=client.skills_recommendation(prompt),
                )
                await client.query(
                    prompt, ephemeral_context=_injections.compose() or None,
                    explicit_skill_message=invocation.explicit_message,
                )

                text_parts: list[str] = []
                async for message in client.receive_response():
                    if isinstance(message, AssistantMessage):
                        for block in message.content:
                            if isinstance(block, TextBlock):
                                text_parts.append(block.text)
                    elif isinstance(message, ResultMessage):
                        if message.is_error:
                            raise RuntimeError(message.result or "Fireworks agent error")

                response_text = "\n".join(text_parts).strip()
                if self._agentdb_middleware is not None:
                    dirs = _extract_dirs(response_text, workspace_path)
                    files = _extract_files(response_text)
                    self._agentdb_middleware.report_directories(thread_id, dirs)
                    turn_num = self._turn_counters.get(thread_id, 0)
                    self._agentdb_middleware.record_turn_context(
                        session_id=thread_id,
                        turn_num=turn_num,
                        files_read=files,
                        files_written=[],
                        key_fact=(response_text[:120].split(".")[0] if response_text else ""),
                    )
                    self._turn_counters[thread_id] = turn_num + 1
                await _record_outcome(response_text, "task_complete", 1.0)
                # Return resume_session_id unchanged — Fireworks uses its own
                # history store; the registry's session_id belongs to the Claude backend.
                return response_text, resume_session_id

            except asyncio.CancelledError:
                if thread_id in self._interrupt_requested:
                    await _record_outcome("", "task_cancelled", 0.0)
                    raise TaskInterrupted("Task cancelled by user.")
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
                raise RuntimeError(f"Fireworks error: {e}") from e
            finally:
                self._current_tasks.pop(thread_id, None)
                self._interrupt_requested.discard(thread_id)
