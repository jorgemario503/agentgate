# AgentGate

Gateway between messaging platforms (Slack, Telegram, WhatsApp) and local AI
coding agents. Send a message, get a coding agent with real tool access — and
approve anything destructive before it runs.

- **Architecture** — how the layers fit together: [ARCHITECTURE.md](ARCHITECTURE.md)
- **Contributing** — conventions and known traps: [AGENTS.md](AGENTS.md)

---

## How it works

You message a bot. The bot turns that into a prompt, a runner executes it
against a model backend, and every potentially destructive tool call is gated on
your approval. Approvals and denials are audited to disk.

Sessions are isolated per platform and per thread, stored under
`agent-sessions/` (gitignored).

---

## Supported platforms

| Platform | Transport | Bot file |
|---|---|---|
| Telegram | Long polling | `bots/telegram.py` |
| Slack | Socket Mode | `bots/slack.py` |
| WhatsApp | wppconnect-server webhook | `bots/whatsapp.py` |

## Supported backends

| Backend | Flag | Requires |
|---|---|---|
| Claude (default) | `--claude` | `claude` CLI logged in |
| Codex | `--codex` | `codex` CLI on PATH and authenticated |
| Fireworks | `--fireworks` | `FIREWORKS_API_KEY` + `FIREWORKS_MODEL` |
| DeepInfra | `--deepinfra` | `DEEPINFRA_API_KEY` + `DEEPINFRA_MODEL` |
| Ollama | `--ollama` | Ollama server running, `OLLAMA_MODEL` |
| MLX | `--mlx` | mlx-lm server running, `MLX_MODEL` |

---

## Quick start

```bash
git clone https://github.com/jorgemario503/agentgate
cd agentgate
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then fill in the token(s) for your platform
```

Minimum required vars by platform:

| Platform | Variables |
|---|---|
| Telegram | `TELEGRAM_BOT_TOKEN` |
| Slack | `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` |
| WhatsApp | `WPPCONNECT_SERVER_URL`, `WPPCONNECT_WEBHOOK_URL` |

See [`.env.example`](.env.example) for the full list including optional vars.

### Run

```bash
python run.py --telegram      # one bot
python run.py --slack
python run.py --whatsapp

python run.py --slack --telegram                        # several at once
python run.py --slack deepinfra                         # non-default backend
python run.py --slack codex                             # Codex CLI
python run.py --telegram ollama surfer qwen3:14b        # runner, bot_id, model
python run.py --list-bots                               # configured identities
```

`run.py` spawns each bot as its own subprocess. It is a launcher, not a
supervisor — no restart-on-crash.

Positional arguments differ per channel, because only Telegram has bot identities:

| Channel | Shape |
|---|---|
| `--slack` | `[runner] [model]` |
| `--whatsapp` | `[runner] [model]` |
| `--telegram` | `[runner] [bot_id] [model]` |

`runner` is one of `claude` (default), `codex`, `deepinfra`, `fireworks`, `ollama`, `mlx`.

Bots can also be started directly:

```bash
python -m bots.telegram --claude
python -m bots.telegram --ollama --model qwen3:14b --bot personal
python -m bots.slack --deepinfra
python -m bots.telegram --codex
```

### Codex CLI

Install Codex CLI 0.175.0 or later and run `codex login` as the OS user that runs AgentGate.
Select `codex` for Slack, Telegram, or WhatsApp. The usual model argument
sets the Codex model. When omitted, the CLI selects it. AgentGate records a
Codex conversation ID per bot thread so replies can resume after a restart.
Codex keeps the transcript in its local session store.

Ask Codex to run commands in a normal chat message, for example
`@bot run git status in my-repo`. Codex uses `lookup_directory` to find
configured project directories and their active Git branches.

- `SANDBOX_MODE=local` (the Codex default when unset) runs approved terminal commands on the
  AgentGate host as the bot's OS user. The initial working directory can
  be the session workspace or a directory in `ADDITIONAL_DIRS`. Commands use
  the OS user's filesystem and network permissions, including access to local
  checkouts and Git credentials. AgentGate handles approval directly in this
  mode without the managed Codex hook.
- `SANDBOX_MODE=workspace` uses a network-disabled native sandbox.
  Codex can write in the session workspace and inspect `ADDITIONAL_DIRS`.
  Set `CODEX_SHELL_READ_DIRS` for external read-only toolchain directories.
  Install the managed hook below to approve native shell commands and patches.

Set `SANDBOX_MODE=workspace` in `.env` or pass `--sandbox-mode workspace` to
`run.py` to enable workspace sandboxing for Codex, Claude, and Ollama/MLX. The
flag takes precedence over `.env`. Pass `--sandbox-mode=` to clear the selection
for that launch. `local` selects Codex's local terminal mode and is treated as
unset by other runners. An empty setting leaves every runner on its default.
Existing `CODEX_SANDBOX_MODE=workspace` configurations keep Codex sandboxed
during an upgrade when the new variable and flag are both absent. Setting
`SANDBOX_MODE=workspace` opts in all supported runners. An explicitly empty
`SANDBOX_MODE` or `--sandbox-mode=` clears the legacy selection as well.

Claude and Ollama/MLX workspace tools currently require macOS and a Codex CLI
with `codex sandbox --permission-profile` support.
They use that native launcher for shell and file tools. Claude uses AgentGate's
MCP tools in this mode, with built-in tools and project settings disabled.
Fireworks and DeepInfra keep their existing tool behavior.

Workspace tools can write to the session workspace and private scratch, read
`ADDITIONAL_DIRS` and optional toolchain paths in `CODEX_SHELL_READ_DIRS`, and
cannot make network requests. Runtime and system files required by the sandbox
launcher are readable. Model API calls and Ollama/MLX inference connections
continue outside the tool sandbox. Register checkout paths in `ADDITIONAL_DIRS`
to use them as shell working directories or read their files.

AgentGate posts proposed actions in the originating chat and waits for
`yes` or `no` when auto-approval is off. Set the mode in `.env` and restart
AgentGate to change it.

Telegram's `/autoapprove on` and Slack's `@bot autoapprove on` skip the chat
prompt for upcoming Codex actions in that conversation, including during an
active turn. Path and blocked-pattern checks still apply. When a long command
requires chat approval, AgentGate posts the working directory and full command
in numbered parts before asking for a reply. `autoapprove off` restores prompts.
A restart starts the bot with prompts enabled.

When Codex needs clarification, its `ask_user` tool posts the question in the
same chat and waits for an answer in either mode. In Slack, reply
`@bot <your answer>` in the same thread. Telegram accepts a plain reply in
the same chat. Questions still wait for a human while shell auto-approval is
enabled.

Standalone Codex uses its own `/permissions` menu. Its **Approve for me**
option uses Codex automatic review when allowed by the host's Codex policy.
[Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

#### Managed hook for workspace mode

Set `SANDBOX_MODE=workspace` to opt in to this setup. The default local
mode handles chat approvals through AgentGate without a managed hook.

Install [the hook helper](scripts/codex_permission_hook.py) on the bot host
from the same AgentGate checkout you run. For the configuration below:

```bash
sudo install -d -m 0755 /etc/codex/hooks
sudo install -m 0644 scripts/codex_permission_hook.py /etc/codex/hooks/codex_permission_hook.py
sudo -e /etc/codex/requirements.toml
```

Merge these settings, replacing the earlier AgentGate `PermissionRequest`
hook and shell feature setting if present. Set the hook timeout above
`APPROVAL_TIMEOUT_SECONDS` (14,400 seconds by default).

```toml
allow_managed_hooks_only = true

[features]
hooks = true
shell_tool = true
unified_exec = false

[hooks]
managed_dir = "/etc/codex/hooks"

[[hooks.PreToolUse]]
matcher = "^(Bash|apply_patch)$"

[[hooks.PreToolUse.hooks]]
type = "command"
command = "/usr/bin/python3 -I /etc/codex/hooks/codex_permission_hook.py"
timeout = 14430
onFailure = "block"
```

The managed hook applies host-wide. It requires an AgentGate approval bridge
for Bash and patches, including when a standalone Codex session requests them.
Use a dedicated bot host for workspace mode if you also run standalone Codex
with its own approvals. Restart AgentGate after installing the hook. The
runner checks the policy and helper before starting a workspace-mode turn.

AgentGate sets the reviewer to `user` on its own Codex subprocesses. The hook
setup has no dependency on a host-wide `allowed_approvals_reviewers` setting.
If an earlier AgentGate setup added `allowed_approvals_reviewers = ["user"]`,
that setting restricts the standalone TUI too. The host administrator can
remove the AgentGate-specific entry to restore the default reviewer choices.
[Codex managed hook setup](https://learn.chatgpt.com/docs/hooks#managed-hooks-from-requirementstoml)

Use `/reasoning low|medium|high` in Telegram or `@bot reasoning low|medium|high`
in Slack to request the same reasoning effort that Codex exposes under
`/model`. The setting applies to subsequent turns, including resumed sessions.
`reasoning off` requests the CLI's `none` effort. The selected model determines
which levels it supports. `reasoning status` reports the requested level.
[Codex model and reasoning controls](https://learn.chatgpt.com/docs/developer-commands?surface=cli#switch-models-with-model)

---

## Platform setup

### Slack

Create the app from [`docs/slack-manifest.yaml`](docs/slack-manifest.yaml)
(*Create New App → From an app manifest*). Scopes are grouped into tiers — core,
read-context, outbound, broader/riskier — so you can delete the tiers you don't
want before creating the app.

Worth knowing:

- **Scopes grant capability, not silent action.** Outbound pings still pass
  through the approval gate, so the agent asks before messaging someone.
- The bot ships no Slack-specific search or upload tools. With the scopes in
  place the agent writes scripts using its Bash access, which keeps AgentGate
  from duplicating Slack's API surface.
- `org_deploy_enabled` defaults to `false`. Enabling it without
  `ALLOWED_SLACK_USER_IDS` lets anyone in the workspace drive the agent.

Slack commands take the form `@bot <command>` — see [Commands](#commands).

AgentGate marks the original Slack message with ⏳ while it processes the turn and
posts the reply. ✅ means Slack accepted the whole reply. ❌ marks a failed turn
with an error notice, 🛑 marks cancellation, and ⚠️ means AgentGate could not
confirm delivery. On ⚠️, part of the reply may already be visible in the thread.

DeepInfra, Fireworks, and OpenAI-compatible local backends report a failed turn
when the model hits its output limit, returns no final text, or gets stuck
in a sustained prose loop — a stretch of the reply drawn from the same few
phrases over and over, in any order. A report that repeats one verdict under
distinct headings is not a loop; the headings break the stretch. A failed turn
posts one notice and keeps the work that already completed in the session
history.

On DeepInfra, AgentGate sends an output cap only when one is configured through
`DEEPINFRA_MAX_TOKENS` or `MAX_TOKENS`. Otherwise DeepInfra chooses the output
limit. An output-limit notice shows any cap AgentGate sent and the
completion-token count when DeepInfra supplies it. The bot log records both
in an `output_limit` diagnostic, separately from malformed-reply events.
For protocol tags or repeated replies, the
[DeepInfra incident procedure](docs/runner-surface-contract.md#trace-a-deepinfra-incident)
shows how to follow the model request, tool outcome, retry, and Slack delivery.

### Telegram

Create a bot with [@BotFather](https://t.me/BotFather) and set
`TELEGRAM_BOT_TOKEN`. Telegram uses **slash commands with no mention** — see
[Commands](#commands).

**Multiple identities.** Each bot identity needs its own token and its own
session namespace:

```
TELEGRAM_BOT_TOKEN_PERSONAL=<token>
TELEGRAM_BOT_TOKEN_WORK=<different token>
ALLOWED_TELEGRAM_USER_IDS_PERSONAL=123456789
ALLOWED_TELEGRAM_USER_IDS_WORK=987654321
```

```bash
python run.py --telegram claude personal --telegram claude work
```

Sessions land under `agent-sessions/telegram/<name>/`.

> **Important:** Two bots sharing a token share the same Telegram identity (same
> chat IDs, same polling session). Always use distinct tokens.

### WhatsApp

1. Start [wppconnect-server](https://github.com/wppconnect-team/wppconnect-server):
   ```bash
   git clone https://github.com/wppconnect-team/wppconnect-server
   cd wppconnect-server && npm install && npm start
   ```
2. Scan the QR code to link your device.
3. Expose the webhook: `ngrok http 8081`
4. Set `WPPCONNECT_WEBHOOK_URL=https://<ngrok-url>/webhook`.

WhatsApp does not dispatch commands — every message is relayed to the agent.

---

## Commands

Declared once in `core/commands.py`; `/help` is generated from the registry.

| Command | Description |
|---|---|
| `/stop` | End the current session |
| `/status` | Show session status |
| `/cancel` | Interrupt the in-flight agent turn |
| `/conflicts` | List pending AgentDB memory conflicts |
| `/autoapprove on\|off` | Toggle auto-approval for this chat (admins only) |
| `/idle start\|stop` | `stop` skips the idle reaper; `start` restores normal expiry |
| `/reasoning off\|low\|medium\|high` | Set reasoning effort for this chat |
| `/reasoning show` | Show the last captured reasoning trace |
| `/reasoning` | Show current level, backend, model and verification state |
| `/help` | List every command |

**The two platforms use different forms — this is intentional:**

| Platform | Form |
|---|---|
| Telegram | `/autoapprove on` — slash, **no mention** |
| Slack | `@bot autoapprove on` — mention, **no slash** |
| WhatsApp | *(no commands)* |

Slack strips the mention before dispatch, so both reach the same registry.

---

## Approvals

When the agent wants to run a command or write a file, it asks first:

```
Run command:
`git push origin main`
```

Reply `yes` to allow once or `no` to deny. Unanswered prompts auto-deny after
`APPROVAL_TIMEOUT_SECONDS` (default 4h).

`/autoapprove on` skips the question for that chat — blocked patterns and
`settings.json` deny rules still apply. The flag is **in memory only** and resets
on bot restart.

---

## Configuration

Runner settings resolve through four layers, lowest to highest:

1. built-in default
2. **global** — `MAX_TOOL_ITERATIONS=60`
3. **per-provider** — `DEEPINFRA_MAX_TOOL_ITERATIONS=80`
4. **CLI** — `--set MAX_TOOL_ITERATIONS=99` (this run only)

Globally overridable: `MAX_TOOL_ITERATIONS`, `TOOL_OUTPUT_CAP`,
`BASH_TIMEOUT_SECONDS`, `TEMPERATURE`, `MAX_TOKENS`, `CONTEXT_WINDOW`,
`SUMMARY_MODEL`, `SUMMARY_MAX_TOKENS`, `SUMMARY_TEMPERATURE`,
`SUMMARY_CHUNK_CHARS`.

Always per-provider: `API_KEY`, `BASE_URL`, `MODEL`.

```bash
python run.py --telegram ollama surfer qwen3:14b \
  --set MAX_TOOL_ITERATIONS=99 --set TEMPERATURE=0.9
```

`--set KEY=VALUE` may be repeated and applies to every bot in that run. See
[ARCHITECTURE.md](ARCHITECTURE.md#configuration-precedence) for how precedence
and origin tracking work.

### Custom system prompts

Prompt text can be overridden without editing source. Drop a file in
`prompts/` — or point `AGENTGATE_PROMPTS_DIR` at your own directory:

| File | Replaces |
|---|---|
| `base.md` | the workflow prompt (tool list, inspection preferences) |
| `hard_rules.md` | the security instructions |
| `resume.md` | the opening lines of the resume block |
| `summary.md` | the compaction summariser's instructions |

All four files ship and are active, so the usual route is to edit them in
place. Use `AGENTGATE_PROMPTS_DIR` only to keep your copies outside the repo:

```bash
export AGENTGATE_PROMPTS_DIR=/path/to/my-prompts
```

A missing, empty, or unreadable file falls back to the built-in text — an
override can never blank the prompt. All four files ship and are active.

**Every runner reads these files**, including Claude: `hard_rules.md` is
appended to Claude's preset prompt as well as to the non-Claude base prompt,
so one edit reaches all backends.

Each file documents its own conventions at the top. The short version: leading
`#` comments are stripped and never reach the model; the section heading is
added by AgentGate, so do not repeat it in the file; and anything from the
first non-comment line onward *is* sent.

### Section headings

Sections are delimited by fixed markdown headings, defined once in
`core/prompts.py` (`SECTION_HEADINGS`) and injected in stable-to-volatile
order:

| Section | Heading |
|---|---|
| base instructions | `## Base instructions` |
| hard rules | `## Hard rules` |
| resume block | `## Resuming an existing session` |
| AgentDB memory | `## Memory from previous sessions` |

The headings are structural, not content: a customised prompt file replaces a
section's body, never its heading, so the structure cannot be broken by an
edit. Injection lives in one module — the runners only pass their state in.

### A note on `hard_rules.md`

Shipping it changes the rule text the model sees, so edit it deliberately. It
is a *prompt*, not an enforcement layer: the real controls are
`core/approvals.py`, `permissions.yaml` and the blocked-pattern list, which
stop calls regardless of what the prompt says. The file states this itself so
nobody mistakes editing it for configuring the guardrails.

### Prompt cache keys

The deepinfra and fireworks runners pin each conversation to its own provider
cache lineage, so concurrent sessions on the same model and API key do not
share a cache entry:

| Runner | Mechanism |
|---|---|
| deepinfra | `prompt_cache_key` in the request body |
| fireworks | `x-session-affinity` header |
| ollama / mlx | **opt-in** via `AGENTGATE_PROMPT_CACHE_KEY=1` |

The key is the thread id. Claude is excluded: its SDK manages session state
itself. The local runners are opt-in because they POST to arbitrary
OpenAI-compatible servers and a strict one may reject an unknown field; if a
request is rejected for that reason it is retried without the key, so a cache
optimisation never costs you a turn.

**Keep the prompt prefix stable.** Providers cache a prompt by matching from
the first character and discard the cached prefix on the first difference, so
keep the most stable text at the top and never put timestamps, turn counters,
thread ids or workspace paths in the prefix. The shipped files carry a header
explaining this; leading `#` comment lines are stripped and never reach the
model.

---

## Allowlists

By default anyone who can reach the bot can use it. To restrict access:

```
# .env
ALLOWED_TELEGRAM_USER_IDS=123456789,987654321
ADMIN_TELEGRAM_USER_IDS=123456789

ALLOWED_SLACK_USER_IDS=U001,U002
ADMIN_SLACK_USER_IDS=U001

ALLOWED_WHATSAPP_USER_IDS=5511999999999
ADMIN_WHATSAPP_USER_IDS=5511999999999
```

Telegram identities can also use per-bot suffixes
(`ALLOWED_TELEGRAM_USER_IDS_WORK`), which fall back to the unsuffixed vars when
absent.

Admins can toggle auto-approval.
Allowlists fail **open** when empty; admin lists fail **closed**.

---

## Idle timeout

Sessions expire after `IDLE_TIMEOUT_SECONDS` (default 8h) of inactivity.

```
/idle start   # restore normal expiry
/idle stop    # the reaper will skip this chat
/idle         # show current state
```

Like `/autoapprove`, this is in-memory only. The conversation itself survives:
the Claude SDK resumes from its own session id, and open-model runners reload
history from disk by thread id.

---

## AgentDB (governed memory — enabled by default)

AgentGate requires `agentdatabase>=0.11.0` and enables governed memory by default.
AgentDB applies the policy in [`permissions.yaml`](permissions.yaml).

Configuration via `.env` (defaults shown):

```
AGENTDB_ENABLED=true
AGENTDB_MEMORY_DIR=./agentdb-workspace
AGENTDB_PERMISSIONS_PATH=./permissions.yaml
# Optional turn-record label, defaults to local
AGENTGATE_ENV=
# Optional session-close synthesis
AGENTDB_CONSOLIDATION_ENABLED=false
```

AgentDB creates the workspace and its `config/memory.yaml` as needed. Startup
reports a missing dependency, a missing permissions file, or an initialization
error. Set `AGENTDB_ENABLED=false` to disable governed memory and `/conflicts`.

DeepInfra, Fireworks, and Local record structured tool outcomes under
`memory/experience/`. Redelivery of the same platform message updates the same
live experience record. Hosts without a message ID get a new identity for each
turn. Tool evidence is saved under `<runner>_history/_turn_evidence/` before
AgentDB receives a reference, so trimming or compacting the conversation
history leaves that evidence available. With a custom policy, grant
`can_write` on `memory/experience/` to the agent scopes that capture turns.
The bundled policy grants writes and leaves reads to separately authorized
operators. All runners exclude these records from generic model recall. The
open-model session work log reports files and directories from successful
Read, Write, and Edit results.

`AGENTDB_CONSOLIDATION_ENABLED` controls session-close synthesis and requires a
configured consolidation model. AgentDB's automatic consolidation is configured
separately under `profile.consolidation` in `config/memory.yaml`. To disable that
automatic job, set `profile.consolidation.enabled: false` in the workspace config
and retain the other profile settings.

For semantic retrieval, set `embeddings: {enabled: true}` in
`<AGENTDB_MEMORY_DIR>/config/memory.yaml` and install
`pip install "agentdatabase[local-embed]"`.

---

## Skills (open-model, opt-in — OFF by default)

Open-model runners (`local`, `fireworks`, `deepinfra`) can load **Agent Skills**:
portable `SKILL.md` files that give the agent task-specific procedures on demand.
The agent sees a compact manifest of available skills and reads a skill's full
instructions only when relevant. **Claude and AgentDB are not involved** — this is
a separate, opt-in capability.

Skills are **off by default**. When disabled, requests are byte-for-byte
unchanged.

### Quick start

1. Enable the feature in `.env`:

   ```env
   AGENTGATE_SKILLS_ENABLED=true
   ```

2. Put one folder per skill under the configured catalog (`AGENTGATE_SKILLS_DIR`,
   default `skills/`), each with a `SKILL.md`:

   ```
   skills/
     create-ticket/
       SKILL.md
   ```

   ```markdown
   ---
   name: create-ticket
   description: Create internal tickets using our required format.
   ---

   # Ticket format
   - Title prefix: [PAY] for payments, [OPS] for ops.
   - Sections: Summary, Impact, Steps to Reproduce, Owner.
   - If the owner is unknown, write "Owner: UNASSIGNED" — do not invent a name.
   ```

   The `name` must be lowercase, hyphen-separated, and match the folder name.

### Recommended configuration (Mode A — model-selected)

When enabling skills, use the default model-selected mode:

```env
AGENTGATE_SKILLS_ENABLED=true
AGENTGATE_SKILLS_DIR=skills
AGENTGATE_SKILLS_MANIFEST_TOKENS=600
AGENTGATE_SKILLS_SELECTION_MODE=model
```

The model decides when a skill is relevant and calls `skill_read`; "no skill" is a
valid choice. In controlled evaluation this roughly doubled task success on
specialized workflows while cutting cost per successful task. (Results are
workload- and model-specific.)

### Explicit invocation (Mode C — `//skill-name`)

Users can force a skill for one message by prefixing it with `//<skill-name>`
(works automatically whenever skills are enabled — no extra flag):

```text
//create-ticket Create a ticket for the payment retry issue.
//review-pr Review the authentication changes in PR 124.
```

The skill's instructions are loaded before the task runs. Explicit invocation
**does not bypass tool approvals** — normal permission checks still apply.
Unknown skill names produce a clear error (no silent substitution).

### Experimental: keyword recommendations (Mode B)

An optional mode can nudge the model toward a skill when the request matches
skill-declared trigger phrases:

```env
AGENTGATE_SKILLS_SELECTION_MODE=recommend
```

Triggers live in the `SKILL.md` frontmatter:

```yaml
metadata:
  agentgate:
    triggers:
      - create a ticket
      - usual ticket format
```

Mode B is **experimental and not recommended by default**: evaluation showed no
material benefit over Mode A, and it adds a false-positive surface (it may suggest
a skill that isn't needed). Recommendations are lower-priority hints only — they
never force activation or include the skill body.

### Security model

- Skills are **operator-controlled files** you place in the catalog.
- Skill instructions are **lower-trust reference content**, delivered as clearly
  labeled user-role messages — never system instructions. They cannot override the
  hard rules or grant additional tool permissions (`allowed-tools` in a skill is
  informational only).
- Loads are **path-contained**: `SKILL.md` must resolve inside the catalog (no
  symlink/traversal escapes), and a skill body whose fingerprint changed since it
  was read is not silently restored.
- These safeguards reduce risk but **do not establish immunity to all prompt
  injection** — only add skills you trust as you would any code.

### Multi-turn behavior

- Skill instructions are not repeated while they remain in context.
- If a skill's body is trimmed/compacted **within the active task turn**, it is
  restored once.
- A **subsequent user turn does not automatically restore** an earlier skill body;
  the model can `skill_read` again if still relevant. This keeps context lean.

### Caching

The skills manifest sits in the **stable prompt prefix**, which providers cache
across turns — the same mechanism as the rest of the system prompt. That provider
prefix cache is **not** agent memory: it does not make the model "remember" a
skill across sessions. Skill state is session-local and reset per session.

Configuration (defaults shown):

```
AGENTGATE_SKILLS_ENABLED=false
AGENTGATE_SKILLS_DIR=skills
AGENTGATE_SKILLS_MANIFEST_TOKENS=600
AGENTGATE_SKILLS_SELECTION_MODE=model
```

Authoring, activation modes, security model, multi-turn behavior, testing and
the evaluation harness: [docs/skills.md](docs/skills.md).

---

## Context efficiency (tool-result compression — opt-in, OFF by default)

Open-model runners (`local`, `fireworks`, `deepinfra`) re-send the full
conversation each turn, so bulky tool output (long logs, large JSON, minified
assets) costs tokens every turn. AgentGate can **compress a tool result before
the model sees it**, keep the exact original on disk, and let the model retrieve
it on demand through the `tool_result_read` tool.

Compression is **targeted and conservative**: repetitive log lines are collapsed
(keeping every error/fatal/traceback/exit line and its context), large JSON
becomes an annotated summary, and dense minified/base64 lines keep head+tail.
Source code, diffs and tracebacks are treated conservatively, and **system,
user and assistant messages are never touched**. It is **not redaction** —
secrets are not scrubbed.

```env
AGENTGATE_TOOL_COMPRESSION_ENABLED=true    # master switch (default false)
AGENTGATE_TOOL_COMPRESSION_MIN_CHARS=4000  # only results >= this are considered
AGENTGATE_TOOL_ARTIFACT_DIR=               # blank -> <session-base>/_artifacts
```

Two related opt-in features sit alongside it: **cross-turn deduplication**
(`AGENTGATE_CROSS_TURN_DEDUP_ENABLED=true` — replace a verbatim repeat of an
earlier tool result with a pointer) and a **repo map**
(`AGENTGATE_REPO_MAP_ENABLED=true` — inject a small deterministic overview of the
workspace at session start).

With all flags off (the default), outbound requests are byte-for-byte unchanged.

Safety properties: fail-open (a compression error returns the original), the
original is always retrievable, retrieval is authorized per session **and**
workspace, and a tool message is transformed once so the provider cache prefix
stays stable.

Full guide — transforms, worked example, retrieval, dedup, repo map, tests and
measurement: [docs/context-efficiency.md](docs/context-efficiency.md). For the
opt-in live model probes and how to run them safely, see
[docs/live-tests.md](docs/live-tests.md).

---

> **What gets injected, and when:** [`docs/injection-ground-truth.md`](docs/injection-ground-truth.md)
> is the single source of truth — every context asset, which backend receives it, and
> which session event triggers it. The sections below expand it.

## Maintainer-managed guidance (opt-in, OFF by default)

**One short instruction for a specific decision.** A maintainer publishes it as an
ordinary AgentDB record and points the host at its key:

> When fixing a SQLite migration, verify an upgrade from a database created by the
> previous release.

That is the whole asset: one instruction, applied to one kind of decision. It is not a
knowledge base, not distilled guidance, and not a search index.

```env
# The record a maintainer published, with repository_id and task_type set on it.
AGENTGATE_MANAGED_GUIDANCE=komper:bug_fix:memory/guidance/komper/bug-fix

# The work item this worker serves. Both must be set, or no guidance is sent.
AGENTGATE_MANAGED_GUIDANCE_REPOSITORY=komper
AGENTGATE_MANAGED_GUIDANCE_TASK_TYPE=bug_fix

# The identity AgentDB authorizes the read as (default: agentgate).
AGENTGATE_MANAGED_GUIDANCE_AGENT_ID=agentgate
```

### Selected guidance is inactive

> **Governing specification:**
> [`handoff/master-spec-tool-first-memory.md`](handoff/master-spec-tool-first-memory.md)
> — what shipped, what is deferred, and every reopening condition.
> [`handoff/continuity-slice-spec.md`](handoff/continuity-slice-spec.md) carries the
> session-continuity detail. This section is the operator summary; those files win.

Delivery requires the **current logical work item's** verified repository and task,
supplied from trusted host state before each request. The open-model runtime cannot
supply it: the workspace path is a scratch directory, `ADDITIONAL_DIRS` is a registry
of what the agent may reach, neither says what this thread is working on, conversation
history is user- or model-controlled, and a process-wide setting cannot serve a shared
bot. The configuration above is accepted but **not delivered**;
`managed_guidance_unavailable_reason(...)` reports `"no verified work item binding"`.

Activation needs a real workflow that provides that binding. The seam is
`DeepInfraRunner._verified_work_item_binding()`, and a binding only counts as verified
if it:

1. comes from trusted runtime state, not the prompt or conversation history;
2. identifies **this thread's** work item, not a process-wide default;
3. is available before the turn's context is assembled, so it can gate delivery;
4. is re-derived on every request, so a repository switch takes effect next turn.

Until such a workflow exists, leave the seam returning `None`.

### Withdrawal is a consequence of the per-request lookup

There is no separate withdrawal mechanism. Each request resolves the configured key
through `AgentDB.select_unique()`, which returns the sole live,
readable record for that key or nothing. So a maintainer withdrawing guidance by
deleting or re-scoping the record is observed on the **next request** — no cache to
invalidate, no notification to send. The same lookup reports a missing record, an
ambiguous key (a repeated `write()` leaves live siblings), and a record the caller may
not read, all as "no guidance".

### Recall exclusion is separate, and DeepInfra-specific

Independently of selected guidance, records under `memory/guidance/` are excluded from
**generic recall** so an instruction cannot reach the model by a route nobody
configured. This is active today and does not depend on the activation seam above.

Two caveats worth stating plainly:

* **DeepInfra only.** DeepInfra configures the `memory/guidance/` prefix
  exclusion when it builds its middleware. Guidance records can still appear
  in generic recall on Local, Fireworks, and Claude.
* If the installed agentdatabase cannot exclude records by key, the DeepInfra runner
  skips AgentDB recall entirely rather than risk a second delivery path, and lets the
  turn complete.

The exclusion is an exact prefix: `memory/team/guidance/migration` is an ordinary key
and is unaffected.

### Shared recall exclusions

DeepInfra, Local, Fireworks, and Claude exclude these prefixes from generic recall.

| Prefix | Why |
|---|---|
| `memory/compaction/summary/` | A session handover belongs to the session that wrote it. Matching one by wording is the cross-session leak a resume must not have. |
| `memory/experience/` | Passive turn records are available for authorized inspection. Scoped model discovery is deferred. |

On resume, a handoff already in the compacted transcript remains available. Recovery of a
missing handoff is deferred.

## Repo map and `ADDITIONAL_DIRS`

### What the repo map is

When `AGENTGATE_REPO_MAP_ENABLED=true`, AgentGate builds a **compact overview of
a repository** — language breakdown, top-level directories, and Python
classes/functions as `file:line kind name(signature)` — and injects it at the
**start of a session and on resume**, not on every turn (see *When it is
injected* below).

It is an **orientation aid, not a file index**. Its job is to stop a model from
spending its first several tool calls rediscovering where things live: which
directories exist, which module holds a class, how large each area is. Exact
source is still read with `Read`/`Grep`/`Bash`, and the map itself says so.
Nothing in it is authoritative — it is a sketch, and the files are the truth.

```env
AGENTGATE_REPO_MAP_ENABLED=true    # master switch (default false)
AGENTGATE_REPO_MAP_MAX_TOKENS=1500 # size cap for the rendered map
```

### When it is injected

Once per session: when the session starts, and again when it is resumed after
being closed or timing out. The same applies to the orientation block below.

The map describes things that do not change mid-session — the directory
structure, where modules live — so re-sending it every turn would cost tokens
for identical text, and re-*building* it every turn would re-scan the repository
on every message. Scope is therefore declared per asset in `core/injection.py`
and enforced there, not inferred from where the code happens to sit. A **warm**
turn inside an open session does not build or send the map at all; a boundary
turn (start or resume) builds it once and sends it once.

Per-turn context still carries what genuinely varies: retrieved memory and the
skills nudge. Those are separate assets with their own declared scope, so adding
one can no longer silently replace another.

### Which repository it maps

The map describes the repository the **session** is working in — not whichever
project you happened to list first in `ADDITIONAL_DIRS`.

Resolution uses evidence from the session itself: paths its own turns named that
exist on disk, plus the workspace when that is itself a repository. `ADDITIONAL_DIRS`
is deliberately **not** used as evidence, because it is the operator's registry
of everything the agent may reach; using it made the first entry win, so a
session working in `komper` received a ~1,500-token map of `agentgate` — presented
with full confidence, and impossible for a model to recognise as wrong.

If the session has not established where it is working, the map is **omitted**.
A short omission beats a large, wrong map. It appears as soon as a turn names a
real directory.

### What the agent is told at the start of every session

Independently of the repo map, the open-model runners (`local`, `fireworks`,
`deepinfra`) inject a short **orientation block** telling the agent where it is:

```
## Your starting directory
- Path: agent-sessions/slack/<thread-id>/workspace
- This is where you start, and where relative paths and `Bash` land.
- It is a scratch directory for this session. It is normally empty, and it is
  normally NOT the project the user is asking about.
- Do not assume the user's code is here. If the task names a location, work
  there instead; if you cannot tell where the work belongs, ask.
```

When `ADDITIONAL_DIRS` is set, a **second, separately-titled block** follows it:

```
## Additional directories available to you
These are separate from your starting directory. They exist because the user has
made them available — they are real projects, not scratch space.
- /Users/me/dev/komper
- /Users/me/dev/api
Use one only when the task points at it. A path being listed here does not mean
you should switch to it: the user's instruction for this task decides where you
work. Changes here affect a real project.
```

The two blocks are kept apart on purpose. Collapsing them into one list is what
causes the failure this section exists to prevent: an agent that cannot tell
"where I am" from "what I may touch" starts the task in a listed repository
instead of the one the user named — better-informed than a guess, but still the
wrong directory.

The second block appears only when at least one **usable** `ADDITIONAL_DIRS`
entry exists — accepted, or a dangling path that will be used once it appears —
so a single-directory setup does not pay for an empty section. Entries that fail
validation (relative, a filesystem root, your home directory, shell fragments)
are refused before they reach this block, with the reason printed at startup;
see *Do `ADDITIONAL_DIRS` entries have to be full paths?* below. Both blocks are
per-session and therefore travel in the ephemeral context, never in the cached
system prefix. Both are built once per session (start and resume) and are
independent of `AGENTDB_ENABLED`, so orientation survives with governed memory
switched off.

### Why `ADDITIONAL_DIRS` matters for it

Here is the thing that surprises people: **the session workspace is not your
repository.**

Each session gets its own scratch directory,
`agent-sessions/<platform>/<thread-id>/workspace`. That directory is empty and
created for the session; it is where relative paths and `Bash` land by default.
It is almost never the directory you actually want worked on.

So the agent starts in an empty scratch folder and has to be told — or has to
work out — which real project you mean. Two mechanisms bridge that gap:

- **`ADDITIONAL_DIRS`** — the projects the agent may read and write. This is how
  you tell it, once, where your code lives.
- **`remember_directory` / `lookup_directory`** — the agent remembers a
  name→path mapping it learns during a session, so it can find it again later.

If neither is set, the agent is still told that its starting directory is a
scratch directory (see the orientation block above) — so it will not silently
guess — but it has nowhere else to look, so it spends turns searching or has to
ask. Filling `ADDITIONAL_DIRS` is the single highest-value configuration step
for multi-repository use.

```env
# .env — always use ABSOLUTE paths (see below)
# macOS / Linux:
ADDITIONAL_DIRS=/Users/me/dev/komper,/Users/me/dev/api-service
# Windows:
# ADDITIONAL_DIRS=C:\Users\me\dev\komper,C:\Users\me\dev\api-service
```

Prefer **narrow, per-project** entries. Point `ADDITIONAL_DIRS` at each
repository you want available, not at a parent folder such as
`/Users/me/dev` or `C:\Users\me\dev` or `/`: a parent turns every sibling
project into something the agent can wander into, and the workspace snapshot
that AgentDB injects will enumerate the whole tree two levels deep on every
turn.

### Do `ADDITIONAL_DIRS` entries have to be full paths?

**Yes — use absolute paths.** Write the complete path from the filesystem root
(`/Users/me/dev/komper` on macOS/Linux, `C:\Users\me\dev\komper` on Windows),
not a path relative to wherever you happen to be.

The reason is that a relative path has no reliable meaning here. The process
current directory is not the session workspace, so a relative entry would
resolve against an unrelated location and quietly point at the wrong tree (or at
nothing). Absolute paths mean the same thing from every runner and every
session.

**Both path styles are understood, on any host.** The validator decides how to
read a value from how it is *written*, not from the operating system it happens
to be running on — a Windows path in a shared config is judged by Windows rules
even when validated on macOS or Linux, and vice versa.

What AgentGate accepts, and what it refuses:

| You write | Result |
|---|---|
| `/Users/me/dev/komper` | Accepted. **Recommended.** |
| `C:\Users\me\dev\komper` | Accepted. Drive letters, `D:\…`, forward slashes (`C:/Users/…`) and UNC paths (`\\server\share\repo`) all work. |
| `/Users/me/dev/a, /Users/me/dev/b` | Comma-separated; surrounding spaces are trimmed. |
| `~/dev/komper` | Accepted; `~` is expanded to your home directory. |
| `dev/komper` | **Refused** — not absolute. Reported at startup. |
| `/`, `C:\`, or `\\server\share` | **Refused** — filesystem root. Reported at startup. |
| `/Users/me` or `C:\Users\me` | **Refused** — a home directory, too broad. Reported at startup. |
| `/Users/me/dev/*` | **Refused** — shell/glob characters. Reported at startup. |
| a path that does not exist | **Warning** — kept, so it works once created. |

Two details worth knowing, because they differ between platforms:

- **Case.** Windows paths are compared case-insensitively, so
  `C:\Users\Me\Dev` and `c:\users\me\dev` are the same entry (the second is
  reported as a duplicate). POSIX paths are case-sensitive, so `/Users/me/Dev`
  and `/Users/me/dev` are two different directories and both are kept.
- **Separators.** A backslash is a path separator, not an escape character, so
  Windows paths are never mistaken for shell fragments. Other shell characters
  (`*`, `?`, `$`, `` ` ``, `|`, `&`, `;`, `<`, `>`) are still refused in both
  styles.

Refused entries are dropped from `ADDITIONAL_DIRS` for every consumer, so the
Claude allow-list, the AgentDB workspace snapshot and the orientation block
always agree about what is configured. A directory you expected to be visible
but is not should never fail silently: both bots print the reason at startup.

```
[startup] Additional dirs: ['/Users/me/dev/komper']
[startup] ADDITIONAL_DIRS [ignored] 'dev/api': not an absolute path; it would
  resolve against the process working directory, not the session workspace
[startup] ADDITIONAL_DIRS [ignored] '/Users/me': your home directory exposes
  every project and personal file; list individual repositories instead
```

Two entries are worth calling out because they are the most common mistake:

- **Your home directory** (`/Users/me`) is refused. It is the obvious shortcut
  when you want "all my repos", but it exposes every project *and* every
  personal file, and it makes the per-turn workspace snapshot walk the whole
  tree two levels deep. List each repository instead.
- **A directory that does not exist** is a warning, not a refusal. Paths are
  checked once at startup, and a directory may legitimately be created later;
  refusing it would mean a bot that cannot be pointed at a repo before that repo
  is cloned.

The two runners use the value differently, which is worth knowing when
debugging:

- **Claude runner** — entries are passed to the SDK as allowed directories, so
  they genuinely widen where the agent may operate.
- **Open-model runners** (`local`, `fireworks`, `deepinfra`) — entries do not
  restrict anything by themselves. The filesystem tools accept absolute paths
  anywhere; `ADDITIONAL_DIRS` is what *tells the agent where to look* and what
  the workspace snapshot reports.

Either way, an absolute path to a real project directory is what you want.

### What the map is built from

The map is built from a **repository root** — a directory containing `.git`. The
session workspace is a scratch directory that usually sits *inside* some other
checkout, so its enclosing repository (typically AgentGate's own) is **not** a
valid answer, however tempting it is to walk up and find one.

Resolution, most authoritative first:

1. **A validated `ADDITIONAL_DIRS` entry that is inside a repository.** This is
   the strongest signal available about where the user's code lives.
2. **The workspace itself**, when it is not nested inside any repository.
3. **Nothing.** No map is injected.

The third case is the important one. When nothing indicates a repository, a
short omission is better than a sizeable, confidently wrong map: a model cannot
tell a wrong map from a right one, so a wrong map is worse than no map. This is
also why the map is worth having at all — `ADDITIONAL_DIRS` turns "guess the
project" into "here is the project".

Scanning is deliberately conservative, because the map is sent to a model:

- **Root-confined** — only files under the repository root are read.
- **Ignore-aware** — honours `.gitignore` plus a built-in deny list (VCS dirs,
  `.env`/key/credential files, vendored deps, build output, caches, binaries).
- **Never executed** — Python is parsed with `ast`, not imported.
- **Bounded** — per-file size cap, total file cap, and the rendered token
  budget; oversize and binary files are skipped rather than guessed at.
- **Status** — a syntax error is reported and the scan continues; a failure
  leaves the rest of the context untouched.

### When to turn it on

Worth it when the agent repeatedly works inside a real repository and spends its
first turns orienting. Not worth it for one-off tasks in a scratch directory, or
when the map cannot be anchored to the repo being worked on — in that case leave
it off rather than pay for a map of the wrong tree.

To check what it would inject before enabling it:

```bash
python -c "from core.context.repo_map import build_repo_map_segment as b; \
           print((b('/path/to/repo') or '(no map)')[:2000])"
```

---

## Security

- **Blocked patterns** — `BLOCKED_PATTERNS` in `core/config.py` (settable via
  `.env`) are applied to every incoming message and every Bash command the agent
  generates. Matches are refused without asking.
- **settings.json** — the Claude CLI's own allow/deny rules are enforced by the
  Claude runner's permission callback.
- **Audit log** — every approval and denial is written to
  `<session_dir>/audit_log.jsonl`.
- **PII** — never log, commit, or hard-code secrets or user PII. Session data
  lives only under `agent-sessions/`.

---

## Directory structure

```
agentgate/
├── run.py                    # launch one or more bots as subprocesses
├── .env.example              # all env vars documented
├── permissions.yaml          # AgentDB read and write permissions
├── docs/slack-manifest.yaml  # Slack app manifest (tiered scopes)
│
├── prompts/                  # editable prompt text: base.md, hard_rules.md,
│                             #   resume.md, summary.md (all runners read these)
├── bots/                     # transport: slack.py, telegram.py, whatsapp.py
├── runners/                  # execution: base.py, claude.py, deepinfra.py,
│                             #            fireworks.py, local.py
├── core/                     # shared: config, providers, sessions, prompts,
│                             #   history, cache_key, approvals, commands,
│                             #   agentdb, skills/, reasoning/
├── skills/                   # open-model Agent Skills catalog (opt-in; examples)
└── tests/
```

Full breakdown: [ARCHITECTURE.md](ARCHITECTURE.md#layers).

---

## MLX server as a launchd service (macOS)

To run `mlx_lm.server` automatically at login, save the following to
`~/Library/LaunchAgents/com.agentgate.mlx-server.plist`, then:

```bash
launchctl load ~/Library/LaunchAgents/com.agentgate.mlx-server.plist
```

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.agentgate.mlx-server</string>
    <key>ProgramArguments</key>
    <array>
        <!-- absolute path to python in the venv where mlx-lm is installed -->
        <string>/path/to/venv/bin/python</string>
        <string>-m</string>
        <string>mlx_lm.server</string>
        <!-- same machine: 127.0.0.1 | cross-machine: 0.0.0.0 -->
        <string>--host</string>
        <string>127.0.0.1</string>
        <string>--port</string>
        <string>8082</string>
        <string>--model</string>
        <string>mlx-community/Qwen3-14B-4bit</string>
        <!-- omit --api-key for local-only use; required for cross-machine -->
        <string>--api-key</string>
        <string>YOUR_SECRET_KEY</string>
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>/tmp/mlx-server.log</string>
    <key>StandardErrorPath</key><string>/tmp/mlx-server.log</string>
</dict>
</plist>
```

Generate a key with `openssl rand -hex 32`. For cross-machine access, change
`--host 127.0.0.1` to `--host 0.0.0.0` and use [Tailscale](https://tailscale.com/)
so only your devices can reach the port.

---

## License

AGPL-3.0. Any modification — including running this as a hosted network
service — must be released under the same terms. See [LICENSE](LICENSE).
