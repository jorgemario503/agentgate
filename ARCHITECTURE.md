# Architecture

How AgentGate is put together, and why. For setup and usage see
[README.md](README.md). For conventions when changing the code see
[AGENTS.md](AGENTS.md).

---

## The idea in one paragraph

AgentGate is a **transport adapter**, not an agent framework. A messaging
platform delivers a message; a bot converts it into a prompt; a runner executes
that prompt against a model backend with real tool access; every potentially
destructive tool call is gated on human approval. Everything platform-specific
lives in `bots/`, everything model-specific lives in `runners/`, and the pieces
that must not drift between them live in `core/`.

```
  Slack ──┐
Telegram ─┼─→  bots/*.py  ─→  core/  ─→  runners/*.py  ─→  model backend
 WhatsApp ─┘   (transport)   (shared)     (execution)        (Claude / local)
                                  │
                                  └─→  agent-sessions/<platform>/<thread>/   (disk)
```

---

## Layers

### `bots/` — transport

One module per platform. Each owns its transport (Slack Socket Mode, Telegram
long polling, WhatsApp webhook), its argument parsing, and its runner
selection. A bot has four jobs:

1. Authenticate the sender against an allowlist.
2. Convert the platform event into a `thread_id` plus text.
3. Try the command registry; if unmatched, relay to the runner.
4. Deliver the reply, chunked to the platform size limit.

Bots must not contain command logic or model logic. Anything a second platform
would also need belongs in `core/`.

**Command forms differ by platform, deliberately:**

| Platform | Form | Mechanism |
|---|---|---|
| Telegram | `/autoapprove on` | PTB matches on the slash-stripped text but leaves `message.text` intact, so the registry strips the slash |
| Slack | `@bot autoapprove on` | `bots/slack.py` strips the `<@U…>` mention before dispatch |
| WhatsApp | *(none)* | Relays every message to the agent; does not dispatch commands |

### `core/` — shared, platform-agnostic

| Module | Responsibility |
|---|---|
| `config.py` | Loads dotenv first (every entrypoint imports it before anything else) and exposes module-level constants. |
| `providers.py` | Declarative provider specs plus the four-layer precedence resolution used by open-model runners. |
| `sessions.py` | Per-platform session registry on disk, workspace creation, directory tool, audit log, idle reaper, and `SessionState`/`classify_session`. |
| `prompts.py` | Every prompt surface: base instructions, hard rules, resume block, AgentDB memory, and the compaction summariser. Owns section ordering and file loading. |
| `history.py` | `JsonFileHistoryStore` — one `<name>_history/<thread_id>.json` rule for all open-model runners. |
| `cache_key.py` | Provider allowlist for session-scoped prompt cache keys. |
| `approvals.py` | The async approval/answer gate and the in-memory auto-approve set. |
| `commands.py` | `CommandSpec` registry, `parse_command`, `dispatch`, and every command implementation. |
| `agentdb.py` | Governed-memory startup, enabled by default, and shared runner delegation. |
| `memory/` | Structured tool observation, durable turn records, and parent-asset contracts. |
| `handoff/usage.py` | Provider usage normalization and inference-attempt identity for the existing usage sink. |
| `reasoning/` | Static registry of per-model reasoning parameter shapes plus resolution. |

Nothing in `core/` may import from `bots/`. Runners are reached through the
`Runner` protocol, and `core/commands.py` holds exactly one runner reference per
process, bound at startup via `use_runner()`.

### `runners/` — execution

`runners/base.py` defines the structural `Runner` protocol
(`run_prompt`, `cancel`, `close_client`, `close_all`, `has_client`, plus the
AgentDB methods). Every backend implements it:

| Runner | Backend | Permission gate |
|---|---|---|
| `claude.py` | Claude Agent SDK (spawns the local `claude` CLI) | SDK `can_use_tool` callback |
| `codex.py` | Local Codex CLI (`codex exec --json`) | Managed native shell and patch hook |
| `deepinfra.py` | DeepInfra (`AsyncOpenAI` + `base_url`) | tool-call loop, before execution |
| `fireworks.py` | Fireworks (`AsyncOpenAI` + `base_url`) | tool-call loop, before execution |
| `local.py` | Ollama / MLX / llama.cpp (raw `httpx`) | tool-call loop, before execution |

The two hosted runners both ride on the `openai` package with only a `base_url`
override, so neither needs a vendor SDK. `local.py` deliberately keeps raw
`httpx`: it targets arbitrary OpenAI-compatible servers of varying strictness,
and the reasoning payload already passes `extra_body` as a plain body key,
which would collide with the SDK's own `extra_body` parameter.

Codex reads the prompt from stdin and returns the final agent message and
conversation ID as JSON events. AgentGate tags the ID in its session registry
and passes it back to Codex on resume. Codex stores the transcript and handles
its own conversation history. The directory MCP server exposes
`lookup_directory`. In explicit local mode it also relays terminal
requests to AgentGate over an authenticated turn-scoped socket. AgentGate
validates each command, applies the chat approval flow in `core/approvals.py`,
and runs approved commands with the bot's OS permissions. With workspace mode
or an unset mode, a managed `PreToolUse` hook relays native shell and patch
approvals. Workspace mode adds a custom network-disabled sandbox. An unset
mode uses Codex’s default native permissions.

### DeepInfra execution evidence

The request ID joins the SDK attempt in `UsageRecord` to any protocol
rejection and to tool receipts produced in response. A later rejected request
also identifies the tool results it actually sent, their transformations,
and the tool schema fingerprints. Slack records delivery separately, keyed
by the incoming message ID. Tool execution, protocol acceptance, and
delivery each have their own outcome.

The usage sink handles accounting for managed runners. Standalone DeepInfra
sessions use the session audit. The tool evidence archive holds detailed
receipts, and the incident audit carries references, verdicts, and counts.
See the [operator procedure](docs/runner-surface-contract.md#trace-a-deepinfra-incident)
and [harness backlog](docs/open-model-harness-reliability-and-optimization.md#phased-backlog-and-acceptance).

### Prompt assembly

Every prompt surface lives in `core/prompts.py`; the runners only pass state in.
Sections are emitted **most-stable first**, because providers cache a prompt by
matching from the first character and discard the cached prefix on the first
difference:

```
## Base instructions      stable across every turn of every session
## Hard rules             stable; the security instructions
## Resuming an existing session   stable for one session (cold resume only)
## Memory from previous sessions  may vary per session
```

Section headings are fixed constants (`SECTION_HEADINGS`) injected by the
builder, never read from a prompt file, so editing a file cannot break or
duplicate the structure. Per-turn memory is *not* part of this prefix: the
runners inject it as an ephemeral system message immediately before the latest
user turn, so it never disturbs the cached prefix.

The text itself comes from `prompts/*.md` (`base.md`, `hard_rules.md`,
`resume.md`, `summary.md`), relocatable via `AGENTGATE_PROMPTS_DIR`. Leading
`#` comment lines are stripped and never reach the model. A missing, empty, or
unreadable file falls back to a named `FALLBACK_*` constant — never to an empty
prompt, which would silently drop the hard rules. Every backend reads
`hard_rules.md`. Claude appends it to its preset prompt, the open-model runners
fold it into their base prompt, and Codex applies it through developer
instructions alongside `prompts/codex.md`.

### Session state and resume

`core/sessions.py::classify_session(meta, has_client)` decides whether a turn
stands at a session boundary or inside one. The inputs are the registry entry and
whether *this process* still holds a live client — never the session id, because
the open-model runners always pass `thread_id` as the session id and so cannot
distinguish a resume from a fresh start.

| State | Condition | Prompt |
|---|---|---|
| `SESSION_START` | no registry entry (first ever, or after `/stop`) | base + hard rules |
| `SESSION_WARM` | entry, client alive | none — history is in RAM |
| `SESSION_RESUME` | entry, client gone (process restart, or a failed turn) | base + hard rules + resume |

`SESSION_START` and `SESSION_RESUME` are the two boundary states
(`state.is_boundary`); per-session context such as the orientation and repo-map
blocks is injected there and nowhere else.

There is deliberately **no idle-expiry state**. The reaper's lifecycle effect is
closing the client, which `has_client=False` already reports; a row it flagged
classifies as `SESSION_RESUME` like any other. Whether the user was *told* about
the idleness is presentation, recorded separately in `idle_notified_at`, and it
only selects the opener text (`⏰ Session went idle — resuming`). No state or
injection decision reads it.

The resume block names the full history file, its format and its `role` values
(including `tool`), then replays only the last two turns — tool output stays on
disk rather than in the prompt.

On resume the system prompt is **authoritative**: `apply_system_prompt()`
replaces slot 0 of the reloaded history rather than skipping it. The saved
history always begins with the previous process's system message, so inserting
only when absent silently discarded every freshly built prompt.

### Turn context injection

> **Source of truth:** [`docs/injection-ground-truth.md`](docs/injection-ground-truth.md) holds
> the complete asset table, how AgentGate routes AgentDB context,
> the open-model/Claude and Slack/Telegram/WhatsApp splits, and the compression
> matrix. This section expands it; where they differ, the ground truth wins.

`core/injection.py` decides what extra context a turn carries. Producers emit
`Injection` values declaring a `source` (ownership), an `asset`, and a scope;
`TurnInjections` filters by the turn's session state and composes each block
under its own heading. Nothing is merged into one string, so no producer can
silently replace another.

| Source | Asset | Scope |
|---|---|---|
| agentgate | `orientation` | session boundary |
| agentgate | `repo_map` | session boundary |
| agentgate | `skills_nudge` | every turn |
| agentdb | `memory_records` | every turn |
| agentdb | `compaction_summary` | excluded from generic recall |
| agentdb | `compaction_checkpoint` | never |
| agentgate via agentdb | `turn_experience` | excluded from generic recall |
| agentdb | `workspace` | session boundary |
| agentdb | `work_context` | every turn |

A **boundary** turn is a session start or resume. Scope is consulted *before* a
producer runs, not after, because building the repo map walks the repository —
running it and discarding the result would keep the per-message scan the scope
exists to prevent.

The output is composed into the *ephemeral* context, which the open-model runners
insert immediately before the last user message. It never touches
`messages[0]`, so the cached system prefix stays byte-identical across a session.
That matters most for Telegram and WhatsApp: their address — and therefore the
provider cache key — is permanent, so per-session text in the system prompt would
mutate a long-lived cache lineage at every session start.

AgentGate uses key prefixes to route or exclude recalled records. AgentDB also
stores a record kind, including `derived_canonical` and `turn_experience`.

| Key prefix | Family | Why that scope |
|---|---|---|
| `memory/episodic/` | episodic | written about this session's own work; answers a question |
| `memory/canonical/` | canonical | derived memory, query-relevant by construction |
| `memory/compaction/summary/<sid>` | handover note | excluded from generic recall. A resume uses its retained transcript handoff when available. |
| `memory/compaction/checkpoint/<sid>` | tombstone | carries no content — verified against a real store, where all 16 rows were pure `{"type": "checkpoint"}` stubs |
| `memory/experience/<session-slug>/turn-<turn-id>` | passive tool-outcome record | written after tool evidence is saved on DeepInfra, Fireworks, and Local. Excluded from generic recall on all four runners. |
| `memory/knowledge/<repository>/<kind>/<slug>` | reusable knowledge with evidence references | excluded from generic recall. The DeepInfra pilot delivers authorized records to the per-turn memory block when the host verifies the repository and task. |

The platform session base, runner, thread, and transport message ID identify
an incoming turn. Hosts without a message ID get a generated turn ID. Each
experience record points to a content-addressed evidence file independent of
prompt history. Its message indexes refer to captured tool call and result
pairs in that file. Prompt trimming and compaction continue to affect the
conversation history only.

Checkpoints are declared `NEVER`. `core/injection.py` retains a `SESSION_RESUME`
scope for a compaction summary supplied by a caller. The runners' shared recall
policy filters stored summaries before they reach that assembly path. Recovery
of a missing transcript handoff is deferred.

### Session-scoped cache keys

`core/cache_key.py` pins each conversation to its own provider cache lineage,
keyed by **provider** rather than runner class so Claude and any future SDK
backend are excluded by construction:

| Provider | Mechanism |
|---|---|
| deepinfra | `extra_body={"prompt_cache_key": thread_id}` |
| fireworks | `extra_headers={"x-session-affinity": thread_id}` |
| ollama / mlx | opt-in via `AGENTGATE_PROMPT_CACHE_KEY` |

Both are **request-level**: the key is a sibling of `messages` in the body, or
an HTTP header. It is never placed inside message content — that would spend
tokens, put volatile data in the cache prefix, and still land after the system
prompt. The model never sees a session id; continuity comes from the replayed
`messages` array. If a server rejects the key the request is retried without it,
so a cache optimisation never costs a turn.

### Conversation history on disk

All open-model runners use one rule: `<session_base>/<name>_history/<thread_id>.json`,
via `core/history.py`. Only one runner class serves `local`, so its name is the
provider (`ollama_history`, `mlx_history`), keeping two local providers from
sharing a conversation. Migrating from the old `fw_history` / `di_history`
directories is a manual step; there is no fallback, so an unmigrated directory
reads as empty rather than silently mixing two locations.

---

## The approval gate

This is the core security property: **the agent never silently does something
destructive.**

```
agent wants a tool call
        |
        +- blocked pattern or operator deny? -> refuse
        |
        +- per-agent policy veto? ------------> refuse, write audit log
        |
        +- operator allow, policy pre-approval,
        |  or thread-wide auto-approval? -----> allow
        |
        +- post prompt to chat
               |
               +- "yes" / "no" ----> allow / deny, write audit log
               +- no reply within APPROVAL_TIMEOUT_SECONDS (4h) -> deny
```

Implementation notes that matter:

- **State is in memory only.** `_auto_approve` is a `set[str]` and `_pending` is
  a `dict[str, list[dict]]` in `core/approvals.py`. Both reset on bot restart,
  by design — a restart is a natural "revoke everything".
- **One queue per thread.** Concurrent tool calls for the same thread are
  serialized through `_advance_queue`, so the user is never asked two questions
  at once and answers cannot be applied to the wrong request.
- **Blocked patterns still apply under auto-approval.** `/autoapprove` skips the
  question, not the policy.
- **Everything is audited** to `<session_dir>/audit_log.jsonl`.

---

## Spec-driven workflow contracts and ownership boundary

AgentGate ships the **contract layer** for the spec-driven / orchestrated workflow, but
**not** the workflow engine itself. This boundary is deliberate (DEC-404: `core/orchestration`
was renamed to `core.handoff` because "orchestration" now names the separate
`agentorchestrator` repository; see `core/handoff/__init__.py`).

**In AgentGate (`core/handoff/`, the live contract layer):**
- **Versioned JSON schemas** (`core/handoff/schemas/`): `handoff.schema.json`,
  `review-findings.schema.json`, `gate-decision.schema.json`, `gate-record.schema.json`,
  `decision-digest.schema.json`. Each carries a `schema_version` const.
- **Validators** (`core/handoff/validate.py`): reject malformed/missing-field/wrong-version
  payloads, enforce path containment on `artifact_references` (no traversal/absolute/symlink
  escape), require full-hex commit SHAs, and restrict `source_role`/`target_role` to an allowlist.
  Pure and standalone (no network, no runner import).
- **`milestone_submit` tool** (`core/tools/registry.py` → `core/handoff/submit.py`):
  **request-only** — it writes/validates a handoff request and returns a status; it never
  spawns a process or approves anything. A human authorizes the handoff. It is gated by
  `AGENTGATE_WORKFLOWS_ENABLED` (default **false**; inert when off, byte-identical behavior).
- **Usage capture** (`core/handoff/usage.py`): normalized `UsageRecord`
  (`prompt_tokens`/`completion_tokens`/`total_tokens`, cached-token fields, identity fields);
  absent provider usage is recorded as `null`, never `0`; capture is opt-in and never breaks a turn.

**Moved to `agentorchestrator` (out of this repo):**
- **Workspace lifecycle** (SPEC-02): durable SQLite workspace registry, per-workflow Git
  worktrees, read-only review snapshots, two-phase cleanup — removed from here in `70508a8`
  ("remove workspace lifecycle (moved to agentorchestrator)").
- **Gate store and authz** (SPEC-03): the gate-decision store and approval/authz execution —
  removed here in `a4d3078`. The **schema contracts remain in `core/handoff/schemas/`** so
  AgentGate can still produce/validate gate records; the store that persists them lives in
  `agentorchestrator`.
- Config anchors remain (`AGENTGATE_WORKSPACE_ROOT`, `AGENTGATE_ORCHESTRATION_DB`, DEC-201/202)
  because agentorchestrator reads the same managed root/db.

**Ownership boundary (durable decision):** AgentGate = runner + contract layer (schemas,
validators, `milestone_submit`, usage). AgentOrchestrator = workflow engine, workspace
lifecycle, and gate store. Do not re-add workflow-engine logic to `core/` here; the
`core.orchestration` shim is deprecated and slated for removal in 0.4.0.

## Session model

State is **isolated per platform and per thread**, on disk:

```
agent-sessions/
├── slack/<thread_ts>/workspace/
├── telegram/<chat_id>/workspace/
├── telegram/<bot_name>/<chat_id>/workspace/
└── whatsapp-linked/<phone>/workspace/
```

Each bot instantiates its own `SessionStore`, so two platforms can never collide
on the same thread id. Only the Claude runner writes `settings.json` into a
workspace (`write_claude_settings`), which is where the CLI's own allow/deny
rules live; the bots pass `claude_settings=wants_claude_settings(runner)` so an
open-model session does not leave a Claude settings file behind.

`thread_id` is the platform's native identifier rendered as a string — a Slack
thread timestamp, a Telegram chat id, or a WhatsApp phone number. The runner,
the approval gate, and the audit log all key off that single string.

**Lifecycle:** the first message creates the session and workspace; subsequent
messages reuse it; the idle reaper expires it after `IDLE_TIMEOUT_SECONDS`
(default 8h). A `/stop` (or `stop session`) tears down the client and removes
the registry row but keeps the history file, so a reopened thread continues its
transcript — history is keyed by `thread_id`, so nothing leaks between threads.

---

## Configuration precedence

Open-model runners resolve settings through four layers, lowest to highest:

1. Built-in default from the `ProviderSpec`.
2. **Global** — `MAX_TOOL_ITERATIONS`
3. **Per-provider** — `DEEPINFRA_MAX_TOOL_ITERATIONS`
4. **CLI** — `--set MAX_TOOL_ITERATIONS=99`, for this process only

Every resolved value records its origin (`default` / `global` / `provider` /
`cli`), so a value can always explain itself. `API_KEY`, `BASE_URL` and `MODEL`
are always per-provider and never participate in the global layer — a global
default for an API key would be meaningless.

`run.py --set` forwards overrides to child processes through the
`AGENTGATE_SET` environment variable, which is how a single CLI flag reaches a
bot running in its own subprocess.

---

## Process model

`run.py` is a **launcher, not a supervisor**. It parses the CLI into `BotSpec`
objects and spawns one child per bot (`python -u -m bots.<channel>`), prefixing
each child's output with `[label]` and forwarding `SIGINT`/`SIGTERM`. It does
**not** restart crashed children or daemonize. The `-u` flag is deliberate:
unbuffered child stdout so live lines appear immediately.

Each child is a fully independent process with its own runner instance, its own
`SessionStore`, and its own in-memory approval state.

---

## Reasoning mode

There is no endpoint that reports which reasoning parameter shape a model
accepts, so `core/reasoning/registry.py` carries a small static table and treats
anything absent as **unknown**. The state machine is honest rather than
optimistic:

| State | Meaning |
|---|---|
| `verified` | The model actually returned reasoning content. |
| `unverified` | The request succeeded but no reasoning came back. |
| `rejected` | The provider rejected the parameter (HTTP 400). |

Claude uses `thinking: adaptive` plus `effort`; open-model providers use
`reasoning_effort` (via `extra_body` when needed).

---

## Extension points

| Goal | How |
|---|---|
| Add a command | One `CommandSpec` entry in `core/commands.py`. Both dispatching bots pick it up automatically; `/help` is generated from the registry. |
| Add a platform | New module in `bots/`, own `SessionStore` base dir, call `use_runner()` at startup. |
| Add a model backend | Implement the `Runner` protocol in `runners/`, add a `ProviderSpec` if it is OpenAI-compatible. |
| Add a setting | Declare it in `core/providers.py` so it inherits the precedence cascade and origin tracking. |

---

## Security boundaries

- **Allowlists** (`ALLOWED_*`) fail **open** when empty — the bot is usable by
  anyone who can reach it. Set them for any non-private deployment.
- **Admin lists** (`ADMIN_*`) fail **closed** — no admins means admin commands
  are refused for everyone.
- **Blocked patterns** (`BLOCKED_PATTERNS`) apply to inbound messages and to
  every Bash command the agent generates, before the approval prompt.
- **Session data is gitignored** and lives only under `agent-sessions/`.
