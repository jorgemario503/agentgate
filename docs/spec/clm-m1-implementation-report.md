# AgentGate CLM — M1 implementation report

**Status:** implementation complete, handed off for independent review.
**Authorized scope:** M1. **Base commit:** `c89447d`.
**Production transcripts modified:** none. **Deployed:** no. **Committed:** no (see §16).

**[verified]** = executed here. **[expected]** = reasoned, not executed.

## 1. Executive summary

M1 replaces the failure behind the incident. Previously a window could silently
resolve to "unlimited" and the request path had no gate. M1 supplies four pieces:

1. Per-model limit resolution that resolves or raises. No provider-wide default
   exists anywhere in the code.
2. An append-only archive plus a derived projection: reduction never mutates the
   transcript, and the old destructive trim and compact paths are inert whenever
   a budget is configured.
3. A deterministic reduction ladder (stub, compact, window, consolidate) where
   consolidation is what bounds projection size against an unbounded archive.
4. A hard pre-inference gate that measures the rendered request, including tool
   schemas, reserved output and a safety margin, and refuses rather than sends.

Three findings changed the design, each caught by a test that failed first:

- The original chars/3.5 estimator under-counted minified JSON by 37% and
  indented code by 22%.
- Stubbing, as first written, made the request larger for short commands.
- Windowing dropped early user constraints, because protection had been
  recency-shaped. It is now per-message.

## 2. Architecture implemented

```
archive (self.messages, append-only)
   |
   +-> project(level)   pure, deterministic, read-only
   |      L0 full / L1 stubs / L2 +result compaction / L3 +windowing / L4 consolidation
   |
   +-> budget.measure(rendered request)   messages + tool schemas + reserve + margin
   |
   +-> gate: fits ? send : escalate level : raise ContextBudgetExceeded
```

The budget is resolved once per client, not per call, so the enforced limit stays
auditable.

## 3. Files created and modified

Created

| File | Purpose |
|---|---|
| `core/context/estimation.py` | Conservative estimator plus per-model calibration |
| `core/context/limits.py` | Five-layer resolution plus typed refusal |
| `core/context/model_limits_generated.py` | Reviewed catalog import (90 models), provider data only |
| `core/context/budget.py` | Budget, report and refusal types |
| `core/context/projection.py` | Reduction ladder, protection set, archive references |
| `scripts/refresh_model_limits.py` | Catalog to generated module; `--apply`, `--offline` |
| `tests/test_context_limits.py` | 15 tests |
| `tests/test_context_budget.py` | 29 tests |
| `tests/test_context_projection.py` | 49 tests |
| `tests/test_context_gate_runner.py` | 7 tests |
| `tests/test_context_durability.py` | 13 tests |
| `tests/test_context_task_continuity.py` | 38 tests |
| `docs/spec/clm-evidence/estimator-calibration.py` | Estimator evidence |
| `docs/spec/clm-evidence/m1-budget-benchmark.py` | Budget and growth benchmark |

Modified

| File | Change | Risk |
|---|---|---|
| `core/providers.py` | two additive accessors | none, no behaviour change |
| `runners/deepinfra.py` | budget enforcement, projection wiring, telemetry, legacy guards gated | additive plus gating |

The Fireworks and local runners are untouched; Q-7 defers them to M1.1.

## 4. Public interfaces introduced or changed

```python
# core.context.limits
ContextLimit(model, tokens, source, catalog_max_tokens=None)
ContextLimitUnresolved(model, provider)
resolve_context_limit(model, *, provider_config, global_config, provider, catalog, manual)
resolve_from_settings(model, settings=None, provider="deepinfra")

# core.context.estimation
CHARS_PER_TOKEN_FLOOR = 2.2
estimate_text / estimate_message / estimate_messages / estimate_tool_schemas
Estimator.observe(model, estimated, provider_reported_input)
Estimator.apply_calibration(estimate, model)

# core.context.budget
ContextBudget(limit, reserved_output=4096, safety_margin=0.10)
ContextBudget.for_model(model, *, settings, provider, reserved_output, safety_margin)
  .measure(messages, *, tool_schemas, reduction_level, reduction_passes, override_tokens)
  .fits(...) / .observe_usage(estimated, usage)
BudgetReport.as_dict()          telemetry, no content
ContextBudgetExceeded(report)

# core.context.projection
ReductionLevel.{FULL, STUB_ARGUMENTS, COMPACT_RESULTS, WINDOW, CONSOLIDATE}
ProjectionPolicy(recent_turns_verbatim=2, consolidation_window_turns=60, ...)
project(messages, *, level, policy, session_id, workspace_id, estimate, stats)
smallest_fitting_level(messages, *, fits, policy, ...) -> (Projection | None, [stats])
archive_ref(session_id, workspace_id, message_index, call_index) -> "clm:<32 hex>"
protected_indices(messages) -> set[int]
```

Changed behaviour, breaking and intentional: the DeepInfra runner raises
`ContextLimitUnresolved` at client construction when a model resolves to no
limit. It previously configured an unlimited window silently.

Not changed: the Runner protocol, tool schemas, permission callbacks,
`tool_result_read`.

## 5. Decision resolutions

| Decision | Resolution as implemented |
|---|---|
| **Q-1** estimator | `max(chars/2.2, piece_count)` plus a 10% margin plus per-model calibration that only ever raises. Evidence: chars/3.5 scores 0.63 on minified JSON, 0.78 on indented Python, 0.85 on bash and JSON arguments. |
| **Q-3** retrieval | References of the form `clm:<hash>` point at the untouched archive. The stub carries an intent preview, so the common case needs no round-trip. Reuses existing artifact and permission boundaries. |
| **Q-4** resolution | Provider config, then global config, then catalog, then manual override, then raise. A test asserts no provider-wide default exists. The catalog is a reviewed import, never a request-path fetch. The catalog's `max_tokens` field is never used as an output limit. |
| **Q-5** escape hatch | No configuration can disable the gate. `BudgetReport.override_tokens` widens capacity for one measured request and still refuses when content exceeds it (tested). It is wired to no persistent setting. |
| **Q-6** separation | Tool validation and bounded malformed recovery are not in M1 (see §12). |
| **Q-7** provider scope | Shared modules are provider-agnostic; only the DeepInfra call site is wired. Contract in §11. |

## 6. Regression test results

```bash
.venv/bin/python -m pytest tests/ -q
```

Verified: `1165 passed, 3 skipped, 2 warnings`. Baseline before M1 was
`1009 passed, 3 skipped`.

CLM subset:

```bash
.venv/bin/python -m pytest tests/test_context_limits.py tests/test_context_budget.py \
  tests/test_context_projection.py tests/test_context_gate_runner.py \
  tests/test_context_durability.py tests/test_context_task_continuity.py -q
```

Verified: `151 passed`.

| Invariant | Test |
|---|---|
| 1-3 archive authoritative, projection derived, never destructive | `test_projection_leaves_the_archive_byte_identical`, `test_gating_leaves_the_transcript_untouched` |
| 4 every request gated | `test_the_gate_runs_again_inside_a_tool_loop` |
| 5 no replay | `test_projection_never_re_executes_a_completed_call` |
| 6 mandatory protected | `TestMandatorySet`, `test_a_completed_side_effect_appears_only_as_history` |
| 7 sequencing valid | `assert_sequences_valid` at every level |
| 8 references retrievable | `TestHistoricalArtifactsAreRetrievable` |
| 9 growth bounded | `test_projection_size_stops_tracking_archive_size` |
| 10 explicit refusal | `TestRejectionIsHard` |

Not run: Fireworks and local integration (out of scope), live provider calls (no
network use authorised), model-dependent continuity evaluation (see §8).

## 7. Context-budget benchmark results

Note: the five budget values below are **benchmark configurations**, not claims
about any model's real capacity.

```bash
.venv/bin/python docs/spec/clm-evidence/m1-budget-benchmark.py
.venv/bin/python docs/spec/clm-evidence/m1-budget-benchmark.py --growth
```

Verified. Selected rows, full matrix reproducible with the commands above. All
figures are conservative estimates in the estimator's units.

| case | budget | archive est | projected est | util | level | gate |
|---|---|---|---|---|---|---|
| normal multi-turn | 32,768 | 11,346 | 11,346 | 41% | FULL | PERMITTED |
| extremely long single turn | 32,768 | 86,858 | - | - | CONSOLIDATE | REJECTED |
| extremely long single turn | 131,072 | 86,858 | 86,858 | 73% | FULL | PERMITTED |
| large tool-call arguments | 32,768 | 51,311 | 7,535 | 27% | STUB_ARGUMENTS | PERMITTED |
| large tool results | 32,768 | 128,331 | 18,009 | 67% | COMPACT_RESULTS | PERMITTED |
| many calls per message | 32,768 | 39,441 | 23,457 | 89% | COMPACT_RESULTS | PERMITTED |
| large mandatory instructions | 32,768 | 91,621 | - | - | CONSOLIDATE | REJECTED |
| mandatory exceeds budget | any | 1,818,368 | - | - | CONSOLIDATE | REJECTED |

Growth, a normal conversation replicated:

| factor | archive msgs | archive est | projected msgs | projected est | level |
|---|---|---|---|---|---|
| x1 | 121 | 11,346 | 121 | 11,346 | FULL |
| x2 | 241 | 22,556 | 241 | 22,556 | FULL |
| x4 | 481 | 44,976 | 182 | 16,206 | CONSOLIDATE |
| x10 | 1,201 | 112,236 | 182 | 16,206 | CONSOLIDATE |

Headline result: tenfold archive growth leaves the projected context unchanged at
182 messages and 16,206 estimated units, because consolidation bounds it.

Rejections are correct behaviour, not failures. An unsatisfiable request (one
turn larger than the window, or mandatory content exceeding it) is refused
explicitly rather than silently truncated.

## 8. Task-continuity benchmark results

```bash
.venv/bin/python -m pytest tests/test_context_task_continuity.py -q
```

Verified: `38 passed`. The fixture encodes all eight required elements: an early
constraint, an architectural decision, a modified file, a historical tool
argument, a failed attempt, a completed side-effecting operation, an unresolved
task and a retrievable artifact.

Verified at every reduction level: the constraint, decision, modified file,
failure, unresolved call and current objective all remain represented; historical
references resolve to the untouched archive; a restart reproduces a
byte-identical projection.

**Corrected guarantee (remediation).** An earlier version of this section stated
that the constraint and the failure "remain visible" without qualification. That
was overstated and is withdrawn. What the implementation now guarantees, and
what it guaranteed before, differ:

| Property | Before remediation | After remediation |
|---|---|---|
| User constraints | Only the first 20 consolidated user turns reached the checkpoint; later ones were dropped with no reference | Every consolidated user turn is preserved: the newest 20 inline, all of them in the returned mandate index, each with a stable archive reference |
| Historical failures | Newest few inline; older ones dropped with no reference and no way to enumerate them — undiscoverable | Newest 12 inline in the checkpoint; all of them indexed and reachable by query through `failure_index` |
| Boundedness | Checkpoint grew with the archive (one line per user turn) | Checkpoint is bounded at roughly 2.9 KB regardless of archive size; indices are bounded separately |

The distinction that matters for continuity: content is preserved *and
addressable*, not merely archived. "Present in the archive" is not a guarantee a
model can act on, because a model cannot ask for a reference it does not know.
The index is what converts archival durability into discoverability.

Explicit limitation, representational not behavioural. The suite proves the
material is present and retrievable. It does not prove a model will act on it.
`test_continuity_is_representational_not_behavioural` asserts the constraint may
sit far from the current turn, which is exactly the gap a behavioural evaluation
must explore. That is M2 work.

## 9. Backward compatibility and migration

| Area | Behaviour |
|---|---|
| Unconfigured window | Now raises `ContextLimitUnresolved` naming the exact variable. Intended fix for the silent-unlimited defect; breaking by design. |
| Configured window | Precedence unchanged; provider and global variables still win. |
| Clients built without a budget | Legacy trim and compact still run, so an un-budgeted client keeps its old bound. Verified by the 1009-test baseline passing unchanged. |
| Legacy histories | A pre-CLM summary turn of the form `[Summary of N earlier turn(s)...]` is recognised and protected, so consolidation cannot discard it. |
| Prompt cache | Projection is deterministic, so the prefix is stable within a session; the first post-upgrade call per live session may miss once. [expected] |
| Archive growth | Intended and unbounded by design; the existing idle path remains the only reaper. |

No migration is required: no file format changed and no archive is rewritten.

## 10. Known limitations and remaining risks

1. The estimator is approximate, not a proven upper bound. No offline tokenizer
   matches a specific model. Mitigations: margin, output reserve, usage
   calibration, explicit refusal. Risk remains where a provider diverges sharply
   from the fixture set.
2. The catalog's `context_length` may be total or input-only. The catalog does not
   say. The incident arithmetic is consistent with total; the margin absorbs
   either reading at a few percent of headroom.
3. Consolidation is structural, not semantic. Checkpoints carry counts and
   carried-forward mandatory user text, not a written summary.
4. Protection is marker-based. Decision and constraint markers, failure markers
   and modifying-tool detection are heuristics. An assistant narration of a
   decision is protected only if it uses a marker.
5. **Resolved before the candidate was frozen.** The first implementation put a
   test-fixture table on the production resolution path. It has been removed:
   the catalog now carries provider data only, and the tests that need a window
   for a placeholder model id set `DEEPINFRA_CONTEXT_WINDOW`, which is the
   documented operator mechanism. `tests/test_context_limits_isolation.py`
   pins the absence of the seam.
6. Fireworks and local remain unprotected until M1.1. They keep the old guards.
7. Windowing is protection-dominated. When every turn contains a protected user
   message, windowing cannot drop anything and bounding comes from
   consolidation. This is by design, but it means windowing is the weakest lever
   for task-shaped transcripts.

## 11. M1.1 integration requirements

1. Construct `ContextBudget.for_model(model_id, provider=...)` at client creation
   and store it as `_budget`.
2. Call `_enforce_context_budget(outgoing)` immediately before every
   `create(**kwargs)`, mirroring `runners/deepinfra.py`.
3. Re-raise `ContextBudgetExceeded` from any broad `except Exception` in the
   request loop, otherwise a refusal becomes a retryable error string.
4. Gate the legacy trim and compact paths on `_context_budget() is None`.
5. Populate catalog limits for those providers; the refresh script supports
   DeepInfra only today.

Provider-independent contract: `projection.py`, `budget.py`, `limits.py` and
`estimation.py` contain no DeepInfra specifics. The only provider input is the
model id and the provider name used in error text.

## 12. M2 backlog

- Tool-argument validation and bounded malformed-call recovery (D-4). The
  reference transcript contains 15 empty-argument calls and 16 error results.
- Model-written consolidation checkpoints, replacing the structural marker.
- Advanced observability: per-category breakdown, reduction timeline.
- Behavioural continuity evaluation: does a model honour a constraint that
  survived reduction?
- Mid-turn consolidation (M1 is boundary-only).
- Archive rotation and retention policy.

## 13. Safely recovering the original failing session

Not performed. This is outside the M1 authorisation. Procedure when authorised:

```bash
# 1. Confirm the archive is intact, read-only.
.venv/bin/python - <<'PY'
import json, pathlib
p = pathlib.Path("agent-sessions/slack/deepinfra_history/1795282796.617009.json")
h = json.loads(p.read_text())
print(len(h), "messages;", sum(1 for m in h if m.get("role") == "user"), "user turns")
PY

# 2. Simulate the projection without touching anything.
.venv/bin/python - <<'PY'
import json, pathlib, sys
sys.path.insert(0, ".")
from core.context.budget import ContextBudget
from core.context.limits import resolve_context_limit
from core.context.projection import smallest_fitting_level
h = json.loads(pathlib.Path(
    "agent-sessions/slack/deepinfra_history/1795282796.617009.json").read_text())
b = ContextBudget(limit=resolve_context_limit("deepseek-ai/DeepSeek-V4.1-Flash-1017"))
proj, tried = smallest_fitting_level(
    h, fits=lambda m: b.fits(m), session_id="1795282796.617009", workspace_id="ws")
print("levels tried:", [t.level.name for t in tried])
print("fits:", proj is not None,
      "| projected messages:", len(proj.messages) if proj else None)
PY
```

3. Send one message in the thread. The next request is projected and gated
   automatically, and the archive is never modified.
4. If the projection is refused, the error names the limit to raise.

## 14. Reproducible commands

```bash
.venv/bin/python -m pytest tests/ -q

.venv/bin/python -m pytest tests/test_context_limits.py tests/test_context_budget.py \
  tests/test_context_projection.py tests/test_context_gate_runner.py \
  tests/test_context_durability.py tests/test_context_task_continuity.py -q

.venv/bin/python docs/spec/clm-evidence/estimator-calibration.py
.venv/bin/python docs/spec/clm-evidence/m1-budget-benchmark.py --growth
.venv/bin/python scripts/refresh_model_limits.py
```

## 15. Open questions for the reviewer

1. ~~Fixture seam in a generated module~~ — resolved during candidate
   preparation; see §10.5. No longer open.
2. Windowing is near-inert on task-shaped transcripts (§10.7). Should the ladder
   order consolidation before windowing, since consolidation is the lever that
   actually bounds?
3. Protection breadth (§10.4). Is "every user turn is protected" the right
   default, given it makes windowing rare but keeps constraints safe?
4. Refusal surfacing. `ContextBudgetExceeded` propagates out of
   `receive_response`. Should the bot layer render it with the remediation text?
   That is M2, but the contract is worth fixing now.

## Deviations from the milestone spec

| Deviation | Justification |
|---|---|
| ~~Declared fixture limits alongside the catalog~~ (withdrawn) | Present in the first draft; removed before the candidate was frozen. The production catalog carries provider data only, and the 17 affected tests now set `DEEPINFRA_CONTEXT_WINDOW` explicitly. |
| Legacy trim and compact retained behind a no-budget guard | Removing them outright changes behaviour for un-budgeted clients in ways outside M1 scope. They are inert in production. |
| Consolidation carries mandatory user text into the checkpoint | Pure structural consolidation dropped early constraints; the task-continuity harness caught it. Carrying the text was chosen over accepting a semantic regression. |
| Stubbing skipped when it would not save bytes | The first implementation grew the request. Reduction must never increase size. |

## 16. Candidate commit

Not created. The task instructions forbid committing without maintainer approval,
and the implementation procedure requires an immutable candidate commit before
handoff.

Working tree: the M1 changes are uncommitted. `core/handoff/usage.py` and
`tests/test_handoff_usage_ledger.py` predate this session and are untouched by M1.

Review cannot begin until a candidate commit exists. Request approval to commit
the M1 files and provide a SHA to hand off, or confirmation that review proceeds
from the working tree.
