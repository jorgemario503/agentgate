# AgentGate — Context Lifecycle Management (CLM)

## Phase 1 technical design report

**Status:** design report, returned for maintainer review. No source was modified.
**Governing spec:** `context-lifecycle-spec.md` (Phase 1).
**Repository:** AgentGate at `9c97c77`.
**Reference incident:** Slack thread `1795282796.617009`.

Claim markers: **[verified]** means read from source or measured on the reference
transcript; **[assumed]** means reasoning that has not been executed.

## 0. Headline conclusion

The incident is not an injection problem and not primarily a window-configuration
problem. It is an architecture problem with one root cause and three amplifiers.

**Root cause.** The runners conflate execution history with active context: one mutable
list, persisted verbatim, re-sent whole on every provider call. Everything that ever
happened is therefore submitted every time. Growing the transcript is the only way the
system can grow.

**Amplifier A.** The only guard against that growth is gated on a configuration value
whose default disables it: a silent off switch. The failure mode is "no error, no log, no
trim", which is why it ran for 137 turns without anyone noticing.

**Amplifier B.** The concrete budget mechanism that already exists in this repo
(`core/live_task_check.TokenBudget`) guards a probe, not production requests.

**Amplifier C.** `_safe_json_args()` cannot fail. A malformed tool call becomes an empty
call, executes, returns an error line as a normal result, and the model retries,
consuming context and iterations without progress.

The design moves AgentGate to an explicit projection architecture: the archive is
append-only and complete; what the provider sees is a derived, bounded, deterministic
projection of it, recomputed before every request, with a hard gate that can refuse to
send.

Measured payoff on the reference transcript: 1.264 M to 0.520 M estimated tokens
(41% of original) with zero messages dropped. See section 3.3.
## 1. Current architecture (verified)

### 1.1 Request path

`DeepInfraRunner.run_prompt` calls `client.query(prompt, ephemeral_context=...)`, then
`client.receive_response()`, which loops `self.max_tool_iterations` times:

```
DeepInfraAgentClient.receive_response()            runners/deepinfra.py:618
+-- self._call_deepinfra()                         runners/deepinfra.py:492
    |- await self._maybe_compact_history()         :493  -> :410  (GATED)
    |- self._trim_history()                        :494  -> :339  (GATED)
    |- outgoing = self._build_outgoing_messages()  :495  -> :397
    +- self._client.chat.completions.create(...)   :510  <- NO GATE
```

`kwargs["messages"] = outgoing` is `self.messages`, the entire accumulated transcript,
plus an ephemeral system message spliced immediately before the last user message
(`_build_outgoing_messages`, :397-408).

Identical structure in `runners/fireworks.py:552-554` and `runners/local.py:551-553`.
**[verified]**

### 1.2 The two existing guards

| Guard | Location | Condition to run | Behaviour |
|---|---|---|---|
| `_maybe_compact_history` | `deepinfra.py:410` | `context_window is not None and SUMMARY_MODEL_ID` | Summarise oldest turns once `used > 0.7 * budget`; target `0.5 * budget` |
| `_trim_history` | `deepinfra.py:339` | `context_window is not None` | Drop whole turns back-to-front until under `budget` |

Both compute `used` from `_estimate_tokens(turn)` = `len(json.dumps(turn)) / 3.5`, summed
per turn, i.e. counting `tool_calls` once (`:124`, `:360-368`). **[verified]**

### 1.3 Where the off switch comes from

`runners/deepinfra.py:80-90` sets `ModelSpec.context_window = DEFAULT_CONTEXT_WINDOW =
settings_for("deepinfra").context_window`, which is `core/providers.py:128`
`context_window_default=None`. `core/providers.py:214` returns `None` when
`DEEPINFRA_CONTEXT_WINDOW` is blank (the shipped defaults in `.env.example`).
`runners/deepinfra.py:284` accepts `int | None`. **[verified]**

`git log -S "context_window_default=None"` shows `ca49ec9` ("single declarative provider
spec") converted the previous unconditional `512_000` default into a blank-means-None
setting. There is no error, no warning and no log line on the `None` path. **[verified]**

### 1.4 Turn context injection (the innocent party)

`core/injection.py::build_turn_injections(state, ...)` assembles declared assets honouring
`ASSET_SCOPES`. Boundary assets (orientation, repo_map, workspace) apply only when
`state is not SESSION_WARM` (`injection.py:71-84`). Measured on the reference session with
`AGENTGATE_SKILLS_ENABLED=true`: RESUME = 7,095 chars (orientation 972 + repo_map 6,091 +
skills_nudge 28); WARM = 28 chars. Injections are ~0.16% of the transcript and are
already correctly scoped. **[verified]**

### 1.5 Execution of tools

The model emits `tool_calls`; `receive_response` (:640) executes each via `_run_handler`
calling `asyncio.to_thread(tool.handler, args)` (:573) against
`core/tools/registry.py::build_tools` (:161). Turn-final is decided structurally by
`if not tool_calls:` (:650). Handlers are `Callable[[dict], str]`: the runner discards the
tool name before the handler runs, so a handler cannot tell a genuine empty call from a
malformed one. **[verified]**

### 1.6 Episodic archival

Nothing writes an execution archive today. `JsonFileHistoryStore.save`
(`core/history.py:63`) rewrites the single JSON file in place after every assistant turn
and every compaction (`deepinfra.py:469`). A grep for an archive or raw-transcript writer
in `core/` and `runners/` returns nothing. **[verified]**

### 1.7 Tool-result compression vs tool-call arguments

`core/context/tool_pipeline.py::ToolResultPipeline.process` is wired at the tool boundary
and can store originals and emit retrievable pointers. It applies to tool results only.
Assistant-generated `tool_calls` arguments flow into `self.messages` unmodified
(`deepinfra.py:661-668`). **[verified]**
## 2. Confirmed defects

| ID | Defect | Evidence | Severity |
|---|---|---|---|
| **D-1** | Unbounded transcript growth: full history re-sent every call; no gate at the request boundary | 1.1; 1.264 M est tokens for a 1,048,576 limit | critical |
| **D-2** | Missing context window silently disables all context management | 1.3; blank config gives `None`, both guards return immediately | critical |
| **D-3** | No enforcement inside a turn; only whole-turn drop exists, applied at call time | :619 loop; `_trim_history` drops turns, never reduces one | major |
| **D-4** | Malformed tool arguments become `{}` and execute | `_safe_json_args` (:268) returns `{}` on decode/type errors; `_make_bash` returns "ERROR: no command provided"; 15 calls / 16 results in the reference transcript | major |
| **D-5** | No verification that the request fits; no refusal path | only `except Exception` producing error text (`:624-627`) | critical |
| **D-6** | Estimator under-counts vs the provider | `_estimate_tokens(turn)` counts `tool_calls` once; per-message summation adds serialization overhead | major |
| **D-7** | `except Exception` at the request boundary also swallows budget and config errors | `:519` converts any non-cache-key error into a reasoning-rejected classification, then re-raises into the generic handler at `:621` | minor |
| **D-8** | Compaction silently no-ops without a summary model | `:411` `or not SUMMARY_MODEL_ID` means trim-only; no diagnostic | minor |

**D-6 measurement [verified].** Summing `_estimate_tokens(m)` per message over the
reference transcript yields 1,265,236; `_estimate_tokens(whole_list)` yields 1,266,436.
The guards use the former, the true payload is the latter: a systematic ~0.1% under-count,
on top of the latent trap that `_estimate_tokens(m)` would double-count if it were ever
applied to a message carrying its own `tool_calls` (it is not, at the two live call sites).

## 3. Proposed architecture

### 3.1 Four lifecycles, one direction of derivation

```
  user turn --> REQUEST ASSEMBLY --> BUDGET GATE --> provider
                     ^                   |
                     |  projection       +--(over)--> REDUCE --+ (N attempts)
                     |                                          +--(still over)--> error
                     |
  transcript ----+---+--> ACTIVE CONTEXT PROJECTION  (in memory, derived, never saved)
  (archive)      |
  append-only ---+--> EXECUTION ARCHIVE (complete) --> compaction summary --> TASK STATE
                                                                                  |
                                                                                  +--> AgentDB (unchanged)
```

1. **Execution archive**: the complete transcript, append-only. Current JSON format is
   retained and remains the source of truth for the projection.
2. **Active context**: a derived projection, computed per request. Never persisted as the
   transcript; reduction must not mutate `self.messages`.
3. **Task state**: the compaction summary (objective, decisions, modified files, pending
   actions, verification), produced by the existing summariser, persisted through the
   existing `on_compact` to `write_compaction_summary` path.
4. **Governed memory**: AgentDB, untouched by this phase.

**Invariant (the core of the design):** the transcript is append-only; only the projection
is bounded. The current `_trim_history` behaviour, deleting turns from `self.messages`,
violates this and is the reason #51/#52 exist (a compacted transcript had to be
re-recognised on resume). The projection makes that class of defect disappear: nothing is
ever removed, so nothing has to be re-found.
### 3.2 Resolution hierarchy (spec section 3) - concrete

```
context_window(model) =
  1. DEEPINFRA_CONTEXT_WINDOW                    (explicit, per-provider)     [exists]
  2. CONTEXT_WINDOW                              (explicit, global)           [exists]
  3. registry_generated.py: ModelLimit(<id>)     (provider catalog metadata)  [new]
  4. failure                                      (no silent unlimited)       [new]
```

- Layer 3 follows the established `scripts/refresh_reasoning_registry.py` pattern
  **[verified: it already reads the DeepInfra models catalog and writes a generated
  fragment layered under hand-written entries]**: extend the same fetch to emit
  `DEEPINFRA_LIMITS` alongside `DEEPINFRA_GENERATED`. Regeneration stays a reviewed
  commit, never a hot-path network call.
- If the catalog does not publish a limit for a model, the entry is absent, not guessed.
  The spec's "do not invent context-window values" is honoured literally.
- No layer resolves means an explicit startup or request error naming the model, the
  variables tried, and the exact remediation. This is the D-2 fix and it is deliberately
  loud.
- Input/output accounting: the budget reserves `max_tokens` (output) inside the window and
  subtracts a separate safety margin; the spec's "providers define input and output limits
  differently" is handled by treating the resolved number as the total window and
  requiring `input + max_tokens + margin <= window`.

### 3.3 Bounded projection (spec sections 4, 5, 6) - the mechanism

A projection is a deterministic, pure function of `(transcript, policy, budget)`.
Determinism matters: the same transcript must project identically across restarts and
across the pre/post-request recompute, or the prefix cache (already a first-class concern
in `core/context/cache_key.py`) is destroyed.

Reduction levers, applied in cost order, all non-destructive:

| # | Lever | Applies to | Reversible by |
|---|---|---|---|
| L1 | Boundary compaction: summarise the oldest portion into one task-state turn | turn groups | summary retained in archive and AgentDB |
| L2 | Argument stubbing: replace an executed old `tool_calls` arguments value with an empty string plus a short preview | assistant messages (55.6% of volume) | full arguments remain in the archive |
| L3 | Result compaction: replace an old tool result body with head plus an elision notice | tool messages (26.8%) | existing `ArtifactStore` plus `tool_result_read` |
| L4 | Turn windowing: drop oldest whole turn groups | last resort | archive; re-derivable |

L2 is the lever the spec explicitly asks about and the one this codebase has never had.
**Measured on the reference transcript [verified]:** argument stubbing takes the
tool-call-argument pool from 711,377 to 165,585 est tokens (23.3%); combining L2 and L3
with a 2-turn "keep recent verbatim" window on a 4,269-message transcript:

```
full transcript     : 1,263,924 est
bounded projection  :   519,972 est   (49.6% of a 1M cap, 26.0% of 2M)
messages preserved  : 4,269 of 4,269   (0 dropped)
```

That is the incident thread fitting a safe window without losing a single message,
versus today, where it is 4 tokens over a hard 1M limit and the only remedy is dropping
118 turns (measured: 1,265,236 to 129,047 est, 19 turns kept).

**Why not simply keep 512K like Fireworks does? [verified]** The reference transcript's
largest single turn is 32,314 est tokens (2.6% of total; median turn 8,505), so a
whole-turn trim to a 1.01 M budget keeps 115 of 137 turns. Windowing alone is therefore
weak on volume: it only bites when turns are individually large. The mixture of L2, L3 and
L4 is what bounds a long session; L4 alone cannot.

**Session-scoped compaction, not per-call.** L1 runs at a boundary trigger (for example
projection above `COMPACT_TRIGGER_RATIO` of budget) and writes the summary once. Per-call
summarisation would be non-deterministic and would fight the prefix cache.
### 3.4 The gate (spec section 4)

Immediately before `chat.completions.create`, and after the projection is rendered:

```
rendered  = render(projection)                    # actual outgoing messages
estimated = estimate(rendered) + tool_schemas + injection + reserve
if estimated > budget:
    projection = reduce(projection, level += 1)   # bounded escalation
    recompute the COMPLETE request                # back to the top
if still over: raise ContextBudgetExceeded(diagnostic)   # explicit, actionable
```

Required properties: the gate counts the rendered request (not the abstract transcript);
it measures every category listed in spec section 4 (system prompt, history, ephemeral
injection, tool schemas, assistant tool-call arguments, tool results, reserved output,
formatting overhead, safety margin); and it never discards mandatory instructions. The
system prompt and hard rules are a floor the projection may not go below: if they alone
exceed budget, that is a configuration error, reported as such.

`ContextBudgetExceeded` must be distinguishable from a provider error and must not be
retried as if it were transient (D-7).

### 3.5 Tool-call validation (spec section 7)

Replace the infallible `_safe_json_args` with a total function returning a tagged result:

| Case | Today | Proposed |
|---|---|---|
| Empty args, tool has no required params | executes | execute (valid empty) |
| Empty args, tool has required params | executes and returns an error line | do not execute; return structured `missing_required` to the model |
| Unparseable JSON | executes with `{}` | do not execute; `invalid_json` plus the parser message |
| Schema mismatch | executes (handlers are duck-typed) | do not execute; `schema_invalid` plus the violated key |
| Unknown tool name | returns an error line to model | unchanged (already correct) |

Structured feedback must name the tool, the missing or invalid argument and the expected
shape, so the model can correct in one step. Bounded recovery: N consecutive malformed
calls (default 3) for the same tool stops the turn with an explicit error rather than
looping to `max_tool_iterations`.

Preferred enabling refactor: validation happens centrally from `Tool.schema` before
dispatch, so no handler signature changes. `required` is already declared per tool in
`build_tools` and is the schema source of truth. **[verified]** The alternative, passing
`tool_name` into handlers, is rejected in section 9.

## 4. Data lifecycle

| Store | Owns | Mutability | Survives restart |
|---|---|---|---|
| `<runner>_history/<thread>.json` | execution archive | append-only | yes (unchanged format) |
| projection | nothing | pure, recomputed | n/a, must be reproducible from the archive |
| compaction summary | task state | replaced on each compaction | yes (AgentDB and existing callback) |
| `_artifacts/<sess>/<ws>/` | originals for L3 | append-only | yes (existing `ArtifactStore`) |
| AgentDB | governed memory | unchanged | yes |

Key consequence: recovery of an oversized session (spec section 8) becomes a read-side
operation. Pointing the projection at an existing 1.26 M transcript yields a valid bounded
request; no rewrite, no migration, no re-execution of side-effecting tools. The production
history file at `agent-sessions/slack/deepinfra_history/1795282796.617009.json` is not
modified by this design; it is a read-only fixture for the measurement in section 3.3.

Open point: argument stubbing (L2) needs the full arguments to remain recoverable. The
archive holds them, but the archive is a whole-file JSON, not addressed by key. Options:
(a) accept archive-only recovery (cheap, weaker ergonomics); (b) store stubbed arguments
in `ArtifactStore` and reuse `tool_result_read` (uniform, needs a tool-shape artifact
kind); (c) a projection marker referencing message index plus tool-call id that a future
`transcript_read` tool resolves. **Recommendation: (b)**, because it reuses an existing,
authorized, path-confined store rather than introducing a second retrieval mechanism.
## 5. Request lifecycle (target)

```
1  user message arrives                    bots/slack.py
2  run_prompt(thread_id, prompt)           runners/deepinfra.py
3  resolve context_window(model)           3.2  -> int, or raise
4  build session context                   core/injection.py (unchanged, boundary-scoped)
5  query() appends user msg                archive grows (append-only)
6  tool loop:
7    a  project(archive, policy, budget)   3.3  L1..L4 escalation
8    b  render(outgoing messages)          inject ephemeral, splice
9    c  budget gate                        3.4  counts rendered request
10   d  over budget -> reduce, back to a   (bounded steps)
11   e  still over -> ContextBudgetExceeded   explicit, non-retryable
12   f  create(**kwargs)                   provider
13   g  tool_calls?                        validate (3.5)
14      +- malformed -> structured feedback, no handler, bounded retry
15      +- valid     -> permission gate -> handler -> result
16   h  append result to archive           full, uncompressed
17 loop
18 final answer -> yield ResultMessage
```

Steps 7 to 11 are the only new code in the hot path; 7 to 9 are pure and cheap.

## 6. Implementation plan (files and functions)

| File | Change |
|---|---|
| `core/context/budget.py` **(new)** | `ContextBudget` (limit, reserve, margin, categories, `fits()`), `estimate_request()` counting the rendered request |
| `core/context/projection.py` **(new)** | `projection(transcript, policy) -> list[dict]`; L2 stub, L3 result-compaction, L4 windowing; pure and deterministic |
| `core/context/limits.py` **(new)** | `resolve_context_window(provider, model) -> int` implementing 3.2; raises typed `ContextWindowUnresolved` |
| `core/reasoning/registry_generated.py` | add `DEEPINFRA_LIMITS` (generated) |
| `scripts/refresh_reasoning_registry.py` | emit limits in the same reviewed pass |
| `core/providers.py` | remove `None` as a silent default; `context_window` resolves through `limits.py` |
| `core/tools/validation.py` **(new)** | `validate_args(tool, raw_args)` returning a tagged ok or invalid result |
| `runners/deepinfra.py` | wire steps 7 to 11; replace `_safe_json_args`; `_trim_history` becomes the projection (keep the name as a deprecated alias for one release) |
| `runners/fireworks.py`, `runners/local.py` | same wiring: the projection and budget modules are shared, so this is call-site only |
| `core/history.py` | pin the archive as append-only in the docstring; add an explicit `append()` used by the runners |

Deliberately not changed: `core/injection.py` (1.4 is healthy), AgentDB integration, the
tool registry's handlers (validation sits in front of them).

## 7. Test strategy (spec section 10)

Unit, no network:

- `test_context_limits.py` covers the four-layer hierarchy; missing gives an error, never
  `None`; catalog absent for a model gives an error, never a guess. Regression for D-2.
- `test_context_projection.py` covers purity (same input gives byte-identical output); L2
  stub preserves `tool_call_id` and ordering; L3 preserves head plus elision notice; L4
  never splits a tool-call/tool-result group (orphan invariant); summary turn never
  projected away.
- `test_context_budget.py` covers every category; refuses an over-budget request;
  escalation stops at `MAX_REDUCTION_STEPS`; system prompt never reduced below its floor;
  `ContextBudgetExceeded` not retried.
- `test_tool_validation.py` covers the five cases in 3.5; malformed calls never reach a
  handler (assert with a handler that raises if called); bounded recovery.

Integration, no network:

- `test_runner_tool_loop.py` drives `receive_response` with a scripted provider; asserts
  every request satisfies the budget and that tool-call/result pairing stays valid after
  projection.

Incident fixture, synthesized (spec section 10 explicitly forbids committing the
production transcript):

```
tests/fixtures/clm/incident_shaped.py
  ~4.43M chars, 137 user turns, ~2,100 tool calls
  55.6% assistant tool-call arguments, 26.8% tool results
```

The generator reproduces the shape, not the content. Acceptance thresholds are wired to
the measurements in this report: projection at most 60% of the full transcript estimate,
zero messages dropped, valid sequencing preserved.

Local validation performed for this report **[verified]**, available as the first
fixtures, using the real transcript read-only from `agent-sessions/`:

```
blank window          -> 1,265,236 est, unchanged (no trim, no compact)
window=131072         -> 129,047 est after turn-drop, 19/137 turns kept
L2+L3 projection      -> 519,972 est, 4,269/4,269 messages kept
```
## 8. Backward compatibility and migrations

| Risk | Mitigation |
|---|---|
| Existing installs with a blank `DEEPINFRA_CONTEXT_WINDOW` start failing loudly | This is the intended D-2 fix. Ship a one-release `CLM_STRICT_WINDOW=false` escape hatch that logs the resolved limit and proceeds unbounded, then retire it |
| Projection changes the request bytes, so prompt-cache misses | Projection is deterministic and recomputed identically each call, so the prefix is stable within a session; the first post-upgrade call per live session misses once |
| Trimming no longer deletes from `self.messages`, so the on-disk file grows without bound for very long sessions | Archive growth is intended; use the existing idle path as the only reaper, plus an opt-in archive rotation (out of scope for Phase 1) |
| Resume behaviour depends on finding a retained summary (#51, #52) | The summary turn stays in the archive and the projection always keeps it; the recognition logic is unchanged |
| `max_tool_iterations` is currently large in practice | Not changed here, but note in observability: iterations times bounded-context is the real cost driver |

## 9. Trade-offs and alternatives rejected

| Alternative | Why rejected |
|---|---|
| Only fix the configuration default (give deepinfra a 512K default like Fireworks) | Addresses D-2 only. D-1, D-3 and D-5 are untouched: a 512K window still re-sends everything until it silently truncates. This is the incident's proximate trigger, not its cause |
| Compress tool results harder (tune `AGENTGATE_TOOL_COMPRESSION_*`) | The spec explicitly warns about this. Tool results are 26.8% of volume; assistant tool-call arguments are 55.6%. Compression already exists and did not prevent the incident |
| Keep dropping whole turns, just more often | Destructive (violates spec section 5), forces the resume-recovery shims, and on this transcript the largest turn is only 2.6%, so windowing is a weak volume lever |
| Summarise inside the turn, per call | Non-deterministic output per call means cache thrash; and a summariser call inside the tool loop multiplies cost |
| Live network lookup of limits per request | Adds latency and a failure mode to the hot path; contradicts the documented rationale in `refresh_reasoning_registry.py` |
| Pass `tool_name` into every handler so handlers self-validate | Touches all eight handlers in `core/tools/registry.py` and every future one; central validation from `Tool.schema` gets the same guarantee with no signature churn |
| Let the provider return 400 and retry with truncation | That is today's behaviour: an error at 1,048,584 tokens with no principled recovery, and `except Exception` (D-7) obscures it |
| Local exact tokenizer (`tiktoken`-class) | Tokenizers are per-model and the provider's is not exposed. A conservative margin plus provider-reported usage calibration is cheaper and adds no dependency (see Q-1) |

## 10. Open decisions (maintainer approval required)

**Q-1, estimator fidelity (spec section 4).** Options: (a) keep `chars/3.5` with an
enlarged safety margin; (b) per-model byte-pair approximation; (c) calibrate empirically
against the provider-reported `usage.prompt_tokens` from the previous response and apply
the measured ratio. **Recommendation: (c), with (a) as the floor.** It needs no
dependency, self-corrects per model, and the ratio is already observable. Note the same
estimator under-counts (D-6).

**Q-2, where the projection lives.** As proposed, one shared `core/context/projection.py`
used by all three runners. Alternative: a Runner-protocol method each runner implements.
**Recommendation: shared module**, because the three runners have already diverged once
(`_trim_history` exists in all three with different guards), which is what
`core/injection.py` was created to stop.

**Q-3, retrieval of stubbed arguments.** Archive-only (a), `ArtifactStore` plus
`tool_result_read` (b), or a new `transcript_read` tool (c). **Recommendation: (b).**

**Q-4, default window for deepinfra.** Once Q-1 is settled, should the built-in default
become the catalog limit (most permissive, requires layer 3 to have data) or a
conservative constant (for example 131,072) that users raise? **Recommendation: catalog
limit, falling back to an explicit error**, because "unknown" must not mean "unlimited".

**Q-5, escape hatch lifetime.** Is a one-release `CLM_STRICT_WINDOW=false` acceptable, or
must the loud failure land immediately with no opt-out? **Recommendation: one release.**

**Q-6, scope of Phase 1.** Does 3.5 (tool validation) ship in the same milestone as the
budget gate and projection, or as a follow-on? They are independent code paths but share
the request loop. **Recommendation: split into two milestones**, M1 budget, projection and
limits (unblocks the incident), M2 tool validation plus observability.

## 11. Verification performed for this report

No network calls, no production writes, no source modifications. All measurements are
read-only over `agent-sessions/slack/deepinfra_history/1795282796.617009.json` through the
repo's own `_estimate_tokens`, `build_system_prompt`, `build_turn_injections` and
`DeepInfraAgentClient._trim_history`:

1. Volume attribution: 55.6% assistant tool-call arguments, 26.8% tool results, 14.4%
   assistant text, 0.6% user, 0.2% system.
2. Injection volume: RESUME 7,095 chars; WARM 28 chars.
3. Blank window: `_trim_history` returns without changing the message list.
4. Window 131,072: 118 turns dropped, 1,265,236 to 129,047 est, 19 kept.
5. L2 argument stubbing: 711,377 to 165,585 est.
6. L2 and L3 bounded projection: 1,263,924 to 519,972 est, 4,269 of 4,269 messages kept.
7. Turn-size distribution: largest turn 32,314 est (2.6%), median 8,505.

`git status` shows the repository unchanged apart from this report.

## 12. Assumptions (not executed)

- **[assumed]** The provider counts the `max_tokens` reserve against the same 1,048,576
  total as the prompt. The incident's numbers are consistent with it but not proof.
- **[assumed]** Catalog `metadata` exposes a limit field for DeepInfra models; the
  reasoning refresh script reads `metadata.tags` **[verified]** but no limit field was
  observed. If absent, layer 3 is unavailable and the design falls back to layers 1 and 2
  plus an explicit error. This makes Q-4 more important than it looks.
- **[assumed]** A deterministic projection does not measurably reduce prompt-cache hit
  rate. Unverified without billing data; the design keeps the projection stable within a
  session to make this true by construction.
- **[assumed]** No downstream consumer depends on trimmed turns being absent from
  `self.messages` on disk (the resume block reads the file; the #52 dedup handles the
  retained handoff). Confirmed only by reading #51 and #52, not by running them against a
  projected archive.

## Recommendation

Approve the architecture (append-only archive, derived bounded projection, hard budget
gate, loud window resolution) and split delivery into M1 (budget, projection and limits,
the incident fix) and M2 (tool validation plus observability). Settle Q-1, Q-3, Q-4 and
Q-5 before M1's milestone spec is written; they change interfaces, not just internals.
