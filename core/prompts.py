"""System prompt assembly for the non-Claude runners, in one place.

Before this module the non-Claude runners each concatenated their own base
prompt with `core.config.SYSTEM_PROMPT` inline (triplicated), and there was no
prompt surface that told a model it was *resuming* a conversation.

Sections are emitted most-stable first, because providers cache a prompt by
matching from the start and invalidate it on the first differing character:

    1. base rules      - stable across every turn of every session
    2. resume block    - stable for the life of one session (cold resume only)
    3. AgentDB memory  - may vary per session

Per-turn memory is *not* handled here; the runners inject it as an ephemeral
system message immediately before the latest user turn, so it never disturbs
the cached prefix.

Every optional section degrades independently. A missing or unreadable history
file, an uninitialized AgentDB, or a failure inside AgentDB removes only that
section -- never the whole prompt.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from core.config import SYSTEM_PROMPT as _CONFIG_SYSTEM_PROMPT
from core.sessions import SessionState

#: Where the prompt files live, and the variable that can relocate them.
#: Read at call time so an operator can edit a file without touching source,
#: and so tests can point it elsewhere.
PROMPT_DIR = Path("prompts")
PROMPT_ENV = "AGENTGATE_PROMPTS_DIR"

#: Override file names, one per surface.
BASE_FILE = "base.md"
CODEX_FILE = "codex.md"
HARD_RULES_FILE = "hard_rules.md"
RESUME_FILE = "resume.md"
SUMMARY_FILE = "summary.md"

#: Fixed section headings. These are structural, not content: they delimit
#: each injected section so the model can tell them apart, and code (and the
#: tests) rely on them. Operators override the *text* of a section, never its
#: heading.
SECTION_HEADINGS = {
    "base": "## Base instructions",
    "hard_rules": "## Hard rules",
    "resume": "## Resuming an existing session",
    "memory": "## Memory from previous sessions",
    "summary": "## Summarisation instructions",
}

#: Minimal fallbacks, used only when the corresponding file is absent, empty
#: or unreadable. The shipped files under `prompts/` are the real definitions;
#: these exist so a deleted file degrades to working defaults rather than to
#: an empty prompt. Keep them short and in sync with the files' intent, not
#: with their exact wording.
FALLBACK_BASE = (
    "You are a coding assistant operating in a local workspace via tools. "
    "Available tools: Bash (shell), Read, Write, Edit, Glob, Grep, and "
    "lookup_directory / remember_directory. Prefer Read/Glob/Grep for inspection "
    "and Edit for surgical changes; use Bash for everything else. When you refer to "
    "a directory by name, call lookup_directory first before searching."
)

FALLBACK_CODEX = (
    "You are a coding assistant responding through AgentGate. Work from the "
    "conversation and supplied context. Use lookup_directory for named folders "
    "and checkouts. Use run_terminal for commands and edits when available. "
    "Pass the verified checkout as the working directory for project tasks. "
    "Before editing in local mode, use the approved terminal tool to read the "
    "project's applicable AGENTS.md instructions. In workspace sandbox mode, "
    "use the native shell and patch tools. Use ask_user for clarification "
    "when available and wait for the user's reply."
)

#: Fallback hard rules. The authoritative copy is prompts/hard_rules.md; this
#: is `core.config.SYSTEM_PROMPT`, kept only so a deleted file still yields
#: working rules. Claude and the stateless runners both read the file, so they
#: cannot drift apart.
FALLBACK_HARD_RULES = _CONFIG_SYSTEM_PROMPT

#: Fallback opening lines for the resume block.
FALLBACK_RESUME = (
    "You are continuing a conversation that started earlier. Do not greet the\n"
    "user or re-introduce yourself."
)

FALLBACK_SUMMARY = (
    "You are condensing an earlier portion of an ongoing coding-agent "
    "conversation so it can be removed from the live context. Preserve user "
    "goals, decisions and their reasoning, concrete technical facts, code "
    "changes, remaining tasks and open questions. Omit chatter and repeated "
    "information. Write plain prose with no headings or preamble."
)

#: How many trailing turns the resume block replays inline.
RESUME_TAIL_TURNS = 2

#: Cap on the rendered turn digest, in characters, so a huge turn cannot
#: blow the context budget.
RESUME_MAX_CHARS = 4000

#: Rendered when the history file cannot be read (exists but is corrupt or
#: unreadable). Naming the path still helps: the model can try to read it.
_HISTORY_UNAVAILABLE = "(could not be read; read it directly if you need detail)"

#: Rendered when there is simply no earlier history yet — a brand-new session,
#: or a file holding nothing but the system message. This is the common case on
#: a first turn, and it must not be reported as a read failure: telling the
#: model "could not be read" sends it chasing a file that has nothing in it.
_HISTORY_NONE = "(no earlier messages yet — this is the start of the conversation)"


def _strip_comments(text: str) -> str:
    """Drop a leading `#` comment block so file headers stay out of the prompt.

    Prompt files carry operator notes at the top (including the prefix-cache
    rule). Sending those to the model would waste tokens and add noise, so the
    leading comment lines are removed, along with surrounding blank lines.
    """
    lines = text.splitlines()
    i = 0
    while i < len(lines) and (lines[i].lstrip().startswith("#") or not lines[i].strip()):
        i += 1
    return "\n".join(lines[i:]).strip()


def _prompt_dir() -> Path:
    override = os.environ.get(PROMPT_ENV)
    return Path(override) if override else PROMPT_DIR


def _override(filename: str) -> str:
    """Read a prompt override, or "" when absent, empty, or unreadable.

    Returning "" makes the caller fall back to the built-in text. An empty
    override must never win: that would silently erase the hard rules.
    """
    try:
        text = _strip_comments((_prompt_dir() / filename).read_text())
    except OSError:
        return ""
    except Exception as e:  # unexpected read failure must not take startup down
        print(f"[prompts] could not read {filename}: {e}")
        return ""
    return text


def _section(filename: str, builtin: str) -> str:
    """The override for `filename`, falling back to `builtin`."""
    return _override(filename) or builtin


def _heading(key: str) -> str:
    return SECTION_HEADINGS[key]


def build_base_prompt() -> str:
    """The base instructions and hard rules, each under a fixed heading.

    The heading is added by this function, not stored in the override file, so
    a customised file cannot break the section structure. The *content* of each
    section can be overridden via `PROMPT_DIR`; a missing, empty, or unreadable
    file falls back to the built-in text.
    """
    base = _section(BASE_FILE, FALLBACK_BASE)
    rules = build_hard_rules()
    return f"{_heading('base')}\n{base}\n\n{_heading('hard_rules')}\n{rules}"


def build_hard_rules() -> str:
    """The hard rules, from prompts/hard_rules.md.

    Shared by every runner: the Claude runner appends these to its preset
    prompt, and the stateless runners include them in the base prompt. One
    file means one edit reaches all of them.
    """
    return _section(HARD_RULES_FILE, FALLBACK_HARD_RULES)


def build_codex_instructions() -> str:
    """Instructions for the Codex CLI integration."""
    base = _section(CODEX_FILE, FALLBACK_CODEX)
    return f"{_heading('base')}\n{base}\n\n{_heading('hard_rules')}\n{build_hard_rules()}"


def build_summary_prompt() -> str:
    """Instructions for the compaction summariser.

    Centralised here with the other prompt surfaces; the three runners used to
    keep drifting copies. Overridable like the rest.
    """
    return _section(SUMMARY_FILE, FALLBACK_SUMMARY)


def _load_messages(history_path: str) -> tuple[list[dict], bool]:
    """Read the runner's history file.

    Returns ``(messages, unreadable)``. ``unreadable`` is True only when the
    file exists but could not be turned into a message list (permission error,
    invalid JSON, wrong top-level type) — a genuine fault worth telling the
    model about. An absent file, or one that parses to an empty list, is not an
    error: it just means there is no earlier history yet, and ``unreadable`` is
    False. This distinction is what keeps a first turn from being reported as a
    read failure.
    """
    path = Path(history_path)
    if not path.exists():
        return [], False
    try:
        raw = path.read_text()
    except OSError:
        return [], True
    if not raw.strip():
        # A zero-length or whitespace-only file is an unwritten history, not a
        # corrupt one: a session that has been created but not yet saved.
        return [], False
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return [], True
    if not isinstance(data, list):
        return [], True
    return [m for m in data if isinstance(m, dict)], False


#: How a compaction handoff begins in a retained transcript. Written by the
#: runners when they compact history, so it is a structural marker rather than a
#: guess at wording.
#: The headers the runners emit for a compaction handoff, verbatim.
#:
#: A prefix such as ``"[Summary of"`` is not enough: a user can paste
#: ``[Summary of yesterday's meeting]`` into the conversation, and treating that as a
#: handoff would suppress a resume digest that never repeated it. These are the exact
#: strings the runners write, so recognition is a shape check rather than a guess at
#: wording.
#: The fixed text each header continues with, after the turn count.
#:
#: ``[Summary of <n> earlier turn(s), compacted to save context]`` — deepinfra, fireworks
#: ``[Summary of <n> earlier turn(s>]``                      — local
#: Each header continues with ``<n> earlier turn(s)`` and then a closing bracket,
#: which must be the end of the header's line — ``\n`` or end of content.
#: ``re.MULTILINE`` is not used: the header has to be at the start of the message.
#: A complete header, then a line break, then summary text.
#:
#: The newline is required, not merely tolerated. A runner writes the header as its
#: own line and puts the summary underneath, so text on the *same* line as the
#: bracket is not the shape a runner produced — and accepting it would let a message
#: that merely starts with a header-shaped phrase be treated as session state.
_COMPACTION_HEADER_PATTERNS: tuple["re.Pattern[str]", ...] = (
    re.compile(r"\A\[Summary of \d+ earlier turn\(s\), compacted to save context\]\n"),
    re.compile(r"\A\[Summary of \d+ earlier turn\(s\)\]\n"),
)


def handoff_candidate(messages: list[dict]) -> tuple[int, str] | None:
    """The one message that may be a runner-written compaction handoff, or None.

    **Exactly one candidate is considered**: the first message after any leading
    system messages. A runner writes the handoff there, at the head of the compacted
    transcript, and nowhere else. Looking further down the transcript would let a
    later message that merely resembles a handoff — a user pasting a header, an
    assistant quoting one — be treated as session state.

    Two header forms are accepted, one per runner family::

        [Summary of <n> earlier turn(s), compacted to save context]   deepinfra, fireworks
        [Summary of <n> earlier turn(s)]                              local

    The header must occupy its own line — a newline follows the closing bracket — and
    nonblank summary text must follow that newline. A bare header, or one with text
    on the same line, is not a handoff.

    Returns ``(index, content)`` or ``None``.
    """
    index = 0
    while index < len(messages) and isinstance(messages[index], dict) \
            and messages[index].get("role") == "system":
        index += 1
    if index >= len(messages):
        return None

    message = messages[index]
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None

    for pattern in _COMPACTION_HEADER_PATTERNS:
        match = pattern.match(content)
        if not match:
            continue
        # The pattern consumes the header *and its newline*; summary text must follow.
        body = content[match.end():]
        return (index, content.strip()) if body.strip() else None
    return None


def is_compaction_handoff(message: dict) -> bool:
    """True for the message shape a runner writes for a compaction handoff.

    Position is not considered here — :func:`handoff_candidate` decides *which*
    message is eligible. This answers only "does this text look like a handoff a
    runner wrote", and is used to skip that one message when replaying a digest.
    """
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if not isinstance(content, str):
        return False
    for pattern in _COMPACTION_HEADER_PATTERNS:
        match = pattern.match(content)
        if match and content[match.end():].strip():
            return True
    return False


def retained_handoff(messages: list[dict]) -> str:
    """The handoff already present in the transcript, or "".

    Only the single candidate position is consulted; a handoff anywhere else is not
    session state, it is conversation.
    """
    candidate = handoff_candidate(messages)
    return candidate[1] if candidate else ""


def _turn_groups(messages: list[dict]) -> list[list[dict]]:
    """Group into turns, each starting at a user message.

    Tool results and assistant messages belong to the turn whose user message
    preceded them, matching the runners' own trimming logic.
    """
    turns: list[list[dict]] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            continue
        if role == "user" or not turns:
            turns.append([message])
        else:
            turns[-1].append(message)
    return turns


def _render_turn(turn: list[dict]) -> str:
    """Render one turn as text, skipping tool output.

    Tool results are deliberately not replayed: they dominate the token count
    and the model can read the file when it actually needs them.
    """
    parts: list[str] = []
    for message in turn:
        role = message.get("role")
        if role == "tool":
            continue
        content = message.get("content")
        if isinstance(content, list):  # Anthropic-style content blocks
            content = " ".join(
                block.get("text", "")
                for block in content
                if isinstance(block, dict)
            )
        if not content:
            continue
        text = str(content).strip()
        if not text:
            continue
        label = "User" if role == "user" else "Assistant"
        parts.append(f"{label}: {text}")
    return "\n".join(parts)


def build_resume_block(
    history_path: str,
    workspace_path: str,
    last_turns: int = RESUME_TAIL_TURNS,
    max_chars: int = RESUME_MAX_CHARS,
) -> str:
    """Describe the resumed session and replay its final turns.

    Never raises. If the history cannot be read, the path is still named so the
    model can fetch it.
    """
    intro_body = _section(RESUME_FILE, FALLBACK_RESUME)
    header = [
        f"{_heading('resume')}\n{intro_body}",
        "",
        f"- Workspace: {workspace_path}",
        f"- Full conversation history: {history_path}",
        "  Format: a JSON array of message objects, each "
        '`{"role": ..., "content": ...}`.',
        '  `role` is one of "system", "user", "assistant", or "tool".',
        '  Entries with `role: "tool"` hold tool output from earlier turns.',
        "  Read that file if you need detail beyond the summary below.",
        "",
    ]

    messages, unreadable = _load_messages(history_path)
    turns = _turn_groups(messages)
    if not turns:
        # No usable turns. Report a genuine read failure differently from a
        # brand-new conversation, so the model is not sent to a file that has
        # nothing to read.
        note = _HISTORY_UNAVAILABLE if unreadable else _HISTORY_NONE
        header.append(f"(The history file {note})")
        return "\n".join(header)

    # The digest replays the last turns. If one of those *would* have repeated a
    # handoff the transcript already carries, drop just that message — the turn it
    # belongs to keeps its ordinary user and assistant messages.
    #
    # When the handoff falls outside the replay window, the digest never repeated it,
    # so it is left exactly as it was. Rewriting a block to remove something that was
    # not there costs tokens without removing a duplicate.
    # The candidate is identified by *index*, so exactly that message is omitted —
    # not any message that resembles one. A later user message that pastes a header,
    # and the assistant's reply to it, are conversation and must survive.
    candidate = handoff_candidate(messages)
    handoff = candidate[1] if candidate else ""
    candidate_id = id(messages[candidate[0]]) if candidate else None

    window = turns[-last_turns:]
    in_window = bool(candidate) and any(
        id(m) == candidate_id for t in window for m in t
    )

    if in_window:
        replay_turns = [
            [m for m in t if id(m) != candidate_id] for t in window
        ]
        replay_turns = [t for t in replay_turns if t]
        header.append(
            "### Session state\n"
            "A compaction handoff is already in the retained turns; not repeated here."
        )
    else:
        # Either there is no handoff, or it sits outside the replay window and the
        # digest never repeated it. Leave the block exactly as it was.
        replay_turns = window
        handoff = "" if not candidate else handoff

    digest = [_render_turn(t) for t in replay_turns]
    rendered = "\n\n".join(d for d in digest if d)
    if not rendered:
        if in_window:
            # The handoff was the state; nothing else in the window to replay.
            return "\n".join(header)
        # Turns exist but none carried visible text (e.g. only tool output).
        header.append(f"(The history file {_HISTORY_NONE})")
        return "\n".join(header)

    if len(rendered) > max_chars:
        rendered = rendered[:max_chars].rstrip() + "\n[...truncated]"

    header.append("### Most recent turns")
    header.append(rendered)
    return "\n".join(header)


def build_agentdb_block(
    middleware: Any,
    session_id: str,
    workspace_path: str,
) -> str:
    """Memory records recalled by AgentDB, as a prompt section.

    Returns "" when AgentDB is unavailable, returns nothing, or raises. A
    failure here must never affect the rest of the prompt.
    """
    if middleware is None:
        return ""
    try:
        result = middleware.prepare_turn(
            user_query="",
            session_id=session_id,
            working_dirs=[workspace_path],
        )
    except Exception:
        return ""

    try:
        messages = result[0] if isinstance(result, tuple) else result
    except (IndexError, TypeError):
        return ""
    if not isinstance(messages, list):
        return ""

    parts = [
        str(m.get("content", "")).strip()
        for m in messages
        if isinstance(m, dict) and m.get("role") in ("system", "user")
    ]
    parts = [p for p in parts if p]
    if not parts:
        return ""
    return f"{_heading('memory')}\n" + "\n\n".join(parts)


def apply_system_prompt(messages: list[dict], system_prompt: Optional[str]) -> list[dict]:
    """Place `system_prompt` at the head of a reloaded message list.

    The saved history always begins with the system message from the process
    that wrote it, so inserting only when absent meant a freshly assembled
    prompt -- including the resume block and AgentDB memory -- was silently
    discarded on every resume. The system prompt is authoritative: slot 0 is
    replaced.

    An empty or absent prompt leaves the saved messages untouched, so a client
    built without a prompt cannot destroy the one already on disk.
    """
    if not system_prompt:
        return list(messages)
    if messages and messages[0].get("role") == "system":
        return [{"role": "system", "content": system_prompt}] + list(messages[1:])
    return [{"role": "system", "content": system_prompt}] + list(messages)


def build_system_prompt(
    state: SessionState,
    history_path: Optional[str] = None,
    workspace_path: str = "",
    agentdb_middleware: Any = None,
    session_id: Optional[str] = None,
    skills_manifest: str = "",
) -> str:
    """Assemble the prompt in stable-to-volatile order.

    The skills manifest (when skills are enabled) is placed right after the
    stable base/hard-rules section so it stays inside the cached prefix and is
    byte-identical across warm turns. The resume block is included only for
    states that resume; AgentDB memory is included only when it yields
    something. Each section is dropped on failure without affecting the others.

    ``skills_manifest`` defaults to "" so disabled mode is byte-for-byte
    identical to the pre-skills prompt.
    """
    sections = [build_base_prompt()]

    if skills_manifest:
        sections.append(skills_manifest)

    # The resume block is for a session that already has history: it re-supplies
    # what a fresh process has not seen. A warm turn has it in the transcript
    # already, and a start has no history to re-supply.
    if state is SessionState.SESSION_RESUME and history_path:
        try:
            resume = build_resume_block(history_path, workspace_path)
        except Exception:
            resume = ""
        if resume:
            sections.append(resume)

    if agentdb_middleware is not None:
        block = build_agentdb_block(
            agentdb_middleware,
            session_id=session_id or "",
            workspace_path=workspace_path,
        )
        if block:
            sections.append(block)

    return "\n\n".join(s for s in sections if s.strip())
