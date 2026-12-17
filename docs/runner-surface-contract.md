# Runner Surface Contract

**Status:** proposed. Defines what `agentgaterunner` publishes for `agentorchestrator`.
**Decided in:** `agentorchestrator/docs/spec/06-runner-reuse/decision-log.md` (DEC-1102)
**Applies to:** the three open-model runners (`deepinfra`, `fireworks`, `local`). Claude is out
of scope — the orchestrator is open-model only.

---

## 1. Why this document exists

Once `agentgaterunner` ships `runners/`, a runner signature change breaks a **second repository**.
Without a stated surface, "we changed a runner" and "we broke the orchestrator" are the same
event, discovered late.

This document names the surface deliberately: **what the orchestrator may depend on**, and what is
internal and free to churn.

---

## 2. The supported surface

The API below is supported. Other runner internals may change.

### 2.1 `Runner` — the protocol

`runners.base.Runner`. Seven members, all of which the orchestrator may call:

| Member | Purpose |
|---|---|
| `run_prompt(thread_id, workspace_path, prompt, resume_session_id, post_fn, message_id=None, platform=None) -> (text, session_id)` | Execute one turn |
| `cancel(thread_id) -> bool` | Interrupt an in-flight turn |
| `close_client(thread_id)` | Release one session |
| `close_all()` | Release every session |
| `has_client(thread_id) -> bool` | Is a live client present |
| `current_model_id -> str` | Which model is in use |
| `init_agentdb(db, platform)` | Bind governed memory |

### 2.2 `PlatformConfig`

`runners.base.PlatformConfig`. The orchestrator's handle on **identity and storage**:

| Field | Orchestrator's use |
|---|---|
| `session_store` | Must be supplied with an **absolute** path (§4) |
| `agent_id` | Identity for AgentDB binding — one per agent |
| `allowed_user_ids` / `admin_user_ids` | Unused by the orchestrator; empty |
| `reply_hint` | Unused; auto-approval means no prompts |
| `workflow_submission` | Optional `core.handoff.WorkflowSubmissionConfig` with host workflow, milestone, attempt, role, and an absolute attempt-specific registry directory |

An explicit implementer submission config enables `milestone_submit` for that attempt. The tool accepts the base SHA, candidate SHA, and artifact references. The host supplies the remaining identity and owns the registry directory. `request_path` identifies the immutable request file the host can read. Retrying the same attempt returns the original request. Reviewer contexts suppress the submission tool. A runner client keeps the same submission context for its lifetime. Create a fresh runner or close the client before changing attempts.

Managed submission requires a build containing [PR #83](https://github.com/jorgemario503/agentgate/pull/83). The first release prepared with this API is 0.3.3 ([PR #84](https://github.com/jorgemario503/agentgate/pull/84)). The published 0.3.2 package supports explicit runner storage and tool-policy vetoes.


### 2.3 `check_blocked`

`runners.base.check_blocked(text, patterns) -> str | None`. Pattern gate applied to user messages
and generated shell commands. The orchestrator passes its own pattern list; it does not depend on
agentgate's defaults.

### 2.4 `ToolPolicy` — scoped tool approval

A runner advertises veto support with `supports_tool_policy_veto = True`.
Install a policy on a fresh open-model runner with `set_tool_policy(policy)` before its
first turn. The runner binds the policy when it creates the session client. The
`ToolPolicy` protocol provides `allows(tool_name, input_data)` to grant pre-approval.
`VetoToolPolicy` adds `denies(tool_name, input_data)` to enforce restrictions on that agent.

The three open-model runners use the same order:

1. Blocked pattern or operator deny rule denies the call.
2. `denies()` returning true denies the call before any approval or user prompt.
3. An operator allow rule grants approval.
4. `allows()` returning true grants pre-approval.
5. Thread-wide auto-approval grants approval.
6. Remaining calls require human approval.

A veto must return a boolean. An exception or invalid return value denies the call.
A false result from `allows()`, or an exception in that hook, withholds pre-approval.
Passing `None` disables both policy hooks. Policies that only provide `allows()` keep
their pre-approval behavior. A permitted `AskUserQuestion` still requests a human answer.
A veto governs the requested tool call. Shell and test execution require a separate
filesystem boundary to enforce read-only or worktree-scoped access.

---

### 2.5 Per-agent storage

Construct `runners.base.RunnerStorageConfig(artifact_dir, agentdb_enabled, agentdb_dir=None)` and pass it as `PlatformConfig(storage=...)`. When memory is enabled, supply an absolute `agentdb_dir`. The artifact directory is always absolute. The caller continues to supply `PlatformConfig.session_store`.

Call `runners.base.initialize_runner_storage(runner, platform)` once on each fresh runner before its first turn. The helper uses the configured memory directory and the operator's AgentDB permissions file. Missing AgentDB dependencies or invalid configuration fail at initialization. Pass the same platform to `run_prompt` so tool artifacts use its directory. DeepInfra's raw artifact archive and all three open-model runners' compression pipelines use the explicit artifact directory when applicable.

Callers that omit `storage` and use the existing bot initialization path keep process settings. The explicit API is available from `agentgaterunner` 0.3.2.

---

## 3. Explicitly internal

These change freely and the orchestrator must not import them:

- The per-backend client classes (`DeepInfraAgentClient`, `FireworksAgentClient`, `LocalAgentClient`)
- `permission_decision`, `_make_permission_callback`, `_describe_tool_call`, `_rule_target`
- Reasoning helpers, cache-key helpers, tool-compression wiring
- Every `core.*` module except `core.handoff` and the ones below

### 3.1 Core modules the runners pull in

Shipping `runners/` requires their `core/` dependencies. Measured from the source (not assumed):

`config`, `providers`, `sessions`, `history`, `agentdb`, `prompts`, `approvals`, `commands`,
`tools`, `skills`, `reasoning`, `context`, `injection`, `tool_policy`, `memory`

Fifteen modules, plus `core.handoff` — which is a **separate** published contract (DEC-108) and may
be imported directly.

Note `context` covers what used to be four flat modules; the M1 grouping moved `artifacts`,
`cache_key`, `tool_pipeline` and `tool_compression` inside it. The orchestrator does not name
either shape — it gets them transitively.

`memory` records turn experience from structured `ToolResult` facts in DeepInfra, Fireworks,
and Local. It uses the standard library and calls AgentDB through the runner's bound client.
The shared recall policy imports the experience key prefix from this package and excludes
those records from generic model recall on all runners.

`injection` was added when turn-context assembly moved out of the three open-model runners into one
module. It declares which producer contributes which context, and at what scope (session boundary
or every turn). It is a runner dependency, not part of the handoff wire contract, and the
orchestrator does not name it.

The `core.handoff` contract layer (versioned JSON schemas in `core/handoff/schemas/`, validators,
the request-only `milestone_submit` tool, and usage capture) and the ownership boundary with the
separate `agentorchestrator` repository (which owns workspace lifecycle and the gate store) are
described in [`../ARCHITECTURE.md` → "Spec-driven workflow contracts and ownership boundary"](../ARCHITECTURE.md#spec-driven-workflow-contracts-and-ownership-boundary).

### 3.2 Third-party dependencies the orchestrator inherits

Installing `agentgaterunner` pulls these automatically — they are base dependencies, not extras:

| Package | Why it is required |
|---|---|
| `openai` | `runners/deepinfra.py:13` and `runners/fireworks.py:21` — `from openai import AsyncOpenAI`, module level |
| `httpx` | `runners/local.py:26` — module level |
| `python-dotenv` | `core/config.py:5` — `load_dotenv()` runs at import |
| `pyyaml` | `core/skills/catalog.py:36` — the skills catalog parses YAML frontmatter at module level |

**Deliberately not base dependencies:**

| Package | Why it stays an extra |
|---|---|
| `claude-agent-sdk` | `runners/claude.py` imports it at module level, so **that module cannot be imported** without it — but `runners/__init__.py` is empty and only the bots import `claude.py`, lazily. The orchestrator never touches it. Verified: absent in a clean install, all three open runners imported fine. |
| `agentdatabase>=0.11.0` | The `full` extra includes it. A host running with memory disabled can import and use the open-model runners without it. AgentGate bot startup reports a missing dependency when governed memory is enabled. |

**Consequence for the orchestrator:** `claude-agent-sdk` must **not** be listed as a requirement of
an open-model-only deployment, and `agentdatabase` is required only if governed memory is enabled.

---

## 4. Constraints the orchestrator must honour

| # | Constraint | Why |
|---|---|---|
| 1 | `PlatformConfig.session_store` uses an **absolute** path | Defaults are relative to cwd; N containers means N cwds, so sessions collide or vanish silently |
| 2 | `AGENTDB_MEMORY_DIR` is set **per agent** | SQLite is single-writer; a shared file serializes parallel agents |
| 3 | `AGENTDB_ENABLED` is set **explicitly** | It defaults to `true` |
| 4 | `AGENTGATE_TOOL_ARTIFACT_DIR` is absolute | Same reason as (1) |
| 5 | One bot per Slack thread | AgentGate's gate bot and the orchestrator's bot must never share one |

Constraints 1–4 are configuration. Constraint 5 is a rule nothing currently enforces
(recorded as an accepted limitation in the orchestrator's master spec).

For a host that enables passive capture with a custom AgentDB policy, grant
`can_write` on `memory/experience/` to the capturing agent. The bundled policy
keeps read access separately authorized. See the [AgentDB setup](../README.md#agentdb-governed-memory--enabled-by-default).

---

## 5. The one gap: `set_model`

`set_model(value)` exists on **all three open runners** and is called by every bot — but is
**not in the `Runner` protocol**. Bots rely on duck typing.

Two options, and this document does not pick one:

- **Add it to the protocol**, making it a supported surface the orchestrator can use to switch
  models per agent.
- **Leave it out**, and the orchestrator sets the model at construction only.

**Recommendation: add it.** An orchestrator running heterogeneous agents (a cheap planner, an
expensive reviewer) will want it, and a name that every implementation provides but the protocol
omits is a surface that exists without being declared — the defect shape this project keeps
finding.

**Also missing from the protocol and worth the same treatment:** nothing else. `set_model` is the
only member all three open runners implement that `Runner` does not declare.

---

## 6. Changes to this contract

Adding a name to §2 is a **feature**. Removing or changing one in §2 is a **breaking change** and
requires a version bump plus an update to the orchestrator's pin (`DEC-402`).

A change to anything in §3 is neither, by definition.

---

## 7. What this contract does not cover

- **Where** the package ships from (PyPI vs path) — that is the packaging decision.
- **Version pinning** — `agentorchestrator` pins `agentgaterunner>=0.3,<0.4`; this document does
  not change it.
- **Claude** — out of scope entirely.

## 8. Open-model recovery rollout follow-up

**Status:** offline verification complete for the DeepInfra change. Live evaluation and provider expansion remain open. The shared reply validator covers DeepInfra, Fireworks, and Local. Outgoing-history cleanup, malformed-completion retry, and per-completion audit events currently run in DeepInfra only.

### Verify DeepInfra in use

1. Record the deployed commit, endpoint, model ID, observation dates, and counts of tool-using turns. Compare the recovery build with the previous behavior on comparable workloads. Include long sessions with follow-up tool calls, since a short synthetic exchange can succeed while the original failure remains intermittent.
2. Use the [incident procedure](#trace-a-deepinfra-incident) on the next naturally occurring rejection. For each affected turn, record whether it recovered on retry or ended in a visible failure, how many extra requests it used, and whether any completed tool ran again. Keep prompts, response text, and tool arguments out of rollout records.
3. Check valid replies through the full delivery path. Include quoted protocol markers, inline code with multiple backticks, nested fences, indented samples, short or scattered punctuation, long legitimate replies, and single and parallel tool calls with paired results. Record any valid reply that was rejected, altered, or retried. Confirm that archived history is preserved and that resumed requests retain every valid tool result.

Start with the offline regression suite from the repository root. It covers delivery, history preservation, and the metadata recorded for malformed completions.

DeepInfra rejection events include the outbound request ID, tool schema fingerprints,
sent tool-result references, guard evidence, and the linked retry verdict and usage when
available. Join the event's `message_id` to Slack's `reply_delivery` event to distinguish
a posted answer from a posted error or unconfirmed delivery. Use the
[reliability assessment](open-model-harness-reliability-and-optimization.md) for the
evidence contract and rollout criteria.

DeepInfra accounts for each runner-issued SDK attempt through `UsageRecord`.
A configured usage sink receives the record. Standalone sessions use the existing
`model_request` audit entry. Reconcile a guard event with its usage by request ID.
Count usage records once and treat retry details in the rejection event as incident
metadata. Fireworks and Local retain their current response-based usage accounting.

### Trace a DeepInfra incident

Open the affected thread's `agent-sessions/slack/<thread-id>/audit.log` and
follow the events by ID. Use the configured session store path if it differs.

| Question | Evidence to check |
|---|---|
| Did DeepInfra stop at a limit or did a reply guard fire? | Start with `output_limit`, `dsml_leak`, `bare_angle_flood`, or `prose_repetition`. Inspect `finish_reason`, `guard_evidence`, and `tool_call_count`. |
| What reached the model on that request? | Inspect `request_evidence.tool_schemas` and `request_evidence.sent_tool_results`. Check each receipt's status, execution flag, and transformations. Use `evidence_turn_id` and `evidence_index` to locate available AgentDB turn evidence. |
| Which inference proposed the preceding tool? | Match the receipt's `source_request_id` to `model_request.inference.request_id`, or to that request in the configured usage sink. |
| Did a retry run, and how much did it cost? | Follow `recovery.request_id` to the corresponding usage record. Check reported token counts, provider-estimated cost when available, and whether the retry was accepted, rejected, or failed at transport. |
| What reached Slack? | Match `message_id` to `reply_delivery`. An accepted answer confirms transport delivery. Assess whether it was usable for the task separately. |

Missing receipts and usage stay unknown. A guard event with a successful
preceding tool result and zero returned structured calls narrows the
investigation to the following model interaction and the reply guard.
These diagnostics have offline coverage. Live tag-incident validation
remains open until the expanded trace captures a natural occurrence.

```sh
python -m pytest -q tests/test_open_model_replies.py tests/test_deepinfra_diagnostics.py tests/test_reply_guard_evaluation.py
```

### Decide whether to enable it elsewhere

Evaluate Fireworks and each supported Local endpoint separately. First verify the history cleanup against the endpoint's tool-call format and the valid-reply cases above. Evaluate retry independently with a clean recovery, two consecutive bad completions, and a retry transport failure. Check that one malformed completion causes at most one extra request, previous tool work executes once, valid replies use the first response, and the added latency and usage are acceptable for that endpoint.

Record a decision per endpoint with the tested build and model, observation volume, recovered and terminal failures, confirmed false positives, duplicate tool executions, and extra requests. Include observed latency and usage where available. Keep the result **inconclusive** if the observation period captures no malformed completion. Any confirmed valid reply blocked or altered by the change, or any duplicate tool execution, should be resolved before enabling recovery there. Keep history cleanup and retry as separate rollout decisions.
