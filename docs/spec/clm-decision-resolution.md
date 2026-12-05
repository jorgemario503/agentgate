# AgentGate CLM — M1 decision-resolution report

**Status:** decision-resolution report, returned for maintainer approval.
**Authorized work:** read-only verification, design refinement, baseline tests.
**Production source modified:** none. **Commits/pushes:** none.
**Evidence:** `docs/spec/clm-evidence/` (runnable, offline).
**Supersedes:** the Q-1..Q-6 recommendations in `context-lifecycle-design-report.md` §10
where they conflict (see §6).

---

## 1. Verified provider metadata capabilities

**Endpoint probed (read-only, authenticated):** `GET {base_url}/models`, where `base_url`
is the provider's configured OpenAI-compatible base. Credentials were read from
`core.providers.settings_for("deepinfra").api_key` and sent only as a bearer header; no
credential, header or full payload is printed by the probe or reproduced here.

**Result:** HTTP 200, `{"object": "data", "data": [...]}`, **169** model entries.

### 1.1 Fields verified present

Each entry has exactly these top-level keys:

```
id, object, created, owned_by, root, parent, metadata
```

`metadata` carries the capacity information. Populated across the 169 entries:

| field | populated | meaning |
|---|---|---|
| `metadata.context_length` | **114 / 169** | total context window, in tokens |
| `metadata.max_tokens` | **114 / 169** | advertised max tokens per request |
| `metadata.description` | 168 | free text |
| `metadata.pricing.*` | 162 | `input_tokens`, `output_tokens`, `cache_read_tokens`, … |
| `metadata.tags` | 169 | e.g. `chat`, `embed`, `image-gen`, `video-gen`, `stt` |

### 1.2 Answers to the four questions asked

**a. Context-window capacity — YES.** `metadata.context_length` is a plain integer.

**b. Maximum input tokens — NO distinct field.** There is no `max_input_tokens`.
`context_length` is the only total.

**c. Maximum output tokens — NOT DISTINGUISHABLE.** `metadata.max_tokens` exists, but
across **all 114 entries that carry both fields, `max_tokens == context_length` (0
exceptions)**. It is therefore a duplicate of the window, not an output cap. Using
`max_tokens` as a completion reservation would be wrong.

**d. Model identifiers and aliases — PARTIAL.**
- `id` is the canonical, request-accepted identifier.
- `root` duplicates `id` for every entry we checked (the configured model's `root` is
  identical to its `id`, `parent` is `null`).
- A bare short name is **not** a valid id: `deepseek-v4.1-flash-1017` returns nothing;
  the id is `deepseek-ai/DeepSeek-V4.1-Flash-1017`. No alias table is published.

### 1.3 Limitations that shape the design

1. **No per-model detail endpoint.** `GET /models/{id}` returns **404** (with and without
   a trailing slash). The list endpoint is the only source; there is no richer view.
2. **55 of 169 entries publish no capacity at all** — all of them image / video / speech /
   embedding models. Every entry tagged **`chat` publishes `context_length`** (90 of 90,
   verified directly). So coverage for this project's use is complete *today*, but the
   absence is silent: a model can appear in the catalog with no capacity field, and
   nothing about the entry distinguishes "no limit" from "limit not published".
3. **`context_length == max_tokens` everywhere**, so neither can be used to derive a
   separate output reservation. The reservation must come from configuration or a
   conservative constant.
4. **The catalog is not authoritative about the input/output split.** It gives one number.
   Whether that number is the total window or the input allowance cannot be determined
   from the metadata, and the incident's arithmetic (`1,048,580` rejected against
   `1,048,576`) is consistent with *total*, but the metadata does not prove it.
5. **Values vary widely by model**, which is the point: the distribution across chat
   models spans 32,768 → 1,048,576. A provider-wide default is measurably wrong —
   it would be 32× too permissive for the smallest model and 32× too strict for the
   largest.

**Configured model verified:** `deepseek-ai/DeepSeek-V4.1-Flash-1017` publishes
`context_length = 1,048,576` and `max_tokens = 1,048,576`.

---

## 2. Final context-limit resolution hierarchy

Per model, never per provider:

```
resolve_context_limit(provider, model_id) -> ContextLimit(value, source, raw_fields)

  1. EXPLICIT per-provider config      DEEPINFRA_CONTEXT_WINDOW
  2. EXPLICIT global config            CONTEXT_WINDOW
  3. VERIFIED provider metadata        metadata.context_length  (catalog, reviewed import)
  4. MAINTAINED capability definition  hand-written override table for models whose
                                       catalog entry is wrong or missing
  5. FAIL                              ContextLimitUnresolved
```

Non-negotiable properties, each with the defect it closes:

- **No provider-wide default.** There is no `DEEPINFRA_CONTEXT_WINDOW_DEFAULT`. Removing
  `context_window_default=None` entirely is the fix for D-2; the value is either resolved
  or the request does not happen.
- **Layer 3 is a reviewed import, not a hot-path call.** The catalog is fetched by the
  existing `scripts/refresh_reasoning_registry.py` workflow (extended to emit
  `DEEPINFRA_LIMITS`), so the numbers arrive as a reviewed diff. No network call on the
  request path.
- **Absence is explicit.** A model present in the catalog *without* `context_length`, or
  absent from it entirely, resolves to nothing at layer 3 — it does not fall back to a
  guess.
- **Failure is actionable.** `ContextLimitUnresolved` names the model id, lists the four
  layers it tried, and prints the exact setting to add, e.g.
  `DEEPINFRA_CONTEXT_WINDOW=<tokens>`. It fails at startup for a configured model and at
  request time for anything else.
- **Output reservation is separate from the window.** Because `max_tokens ==
  context_length` in the catalog (1.2c), the reservation comes from `DEEPINFRA_MAX_TOKENS`
  or a conservative constant, and the budget is `input + reserve + margin <= window`.

**Benchmark budgets are not defaults.** 32,768 / 65,536 / 131,072 / 262,144 / 1,048,576
appear only in the benchmark harness (§5), never as implicit limits.

---

## 3. Proposed archive reference and retrieval interface

Addresses decision 4: archival preservation is not semantic preservation.

### 3.1 Two-tier model

| tier | what it holds | mutability |
|---|---|---|
| **archive** | the full, original message objects, append-only | never rewritten |
| **projection** | a derived view, recomputed per request | never persisted |

Stubbing **never touches the archive**. The archive remains the single source of truth;
the projection carries a reference back to it.

### 3.2 Reference format

Every reduced element carries a stable, opaque reference:

```json
{
  "id": "<tool_call_id>",
  "type": "function",
  "function": {"name": "Bash", "arguments": "{\"_agentgate_ref\": \"clm:3f9a...:1902:0\"}"}
}
```

- `clm:` prefix marks it as an AgentGate projection stub, never a model-authored request.
- Derivation: `sha256(session_id | workspace_id | message_index | tool_call_index)`,
  truncated — deterministic (same transcript ⇒ same ref, across restarts), opaque
  (leaks no path or content), and scoped (a ref from another session does not resolve).
- **Intent is preserved on the stub itself**, as a ≤120-char preview of the defining
  argument (`command=`, `file_path=`, `pattern=`). This satisfies "preserve the tool name
  and relevant execution intent" without a retrieval round-trip for the common case.
- **Outcome is preserved** on the paired tool result, which keeps its head plus an
  explicit elision notice; the full body is retrievable.

### 3.3 Retrieval

Reuse the existing authorized store rather than inventing a second one:

- Arguments and result bodies are written to the existing `ArtifactStore`
  (`_artifacts/<sess>/<ws>/`, path-confined, `0700`, restart-persistent, already
  permission-checked).
- The existing `tool_result_read` tool reads them; the ref encodes the artifact id.
- Recommended: extend the existing tool rather than add `transcript_read` (Q-3 = (b)).

### 3.4 Sequencing and execution safety

- **Provider schema requires a `tool_calls` entry to have `id` + `function.name`.**
  A stub keeps both; only `arguments` changes. A `tool` message keeps its
  `tool_call_id`. Pairing therefore stays valid, and no orphan is created.
- **Stubs are structurally non-executable.** The projection is built per request from the
  archive and is never written back; the tool loop only ever executes `tool_calls` from a
  *fresh provider response*. A stubbed historical call cannot re-enter the loop.
  Enforced by construction (projection is read-only and per-request), plus an assertion
  in M1 tests.

---

## 4. Final reduction strategy and its limitations

Addressed in decision 5's terms, reconciled with the report's L1–L4.

### 4.1 The ladder (cumulative, deterministic, cheapest first)

| level | mechanism | recency-dependent? | reversible by |
|---|---|---|---|
| **L0** | full fidelity | — | — |
| **L1** | consolidation of completed tool groups / structured checkpoint | no (whole groups) | summary + archive |
| **L2** | historical argument stubbing | yes (recent kept verbatim) | archive ref |
| **L3** | tool-result compression | yes | archive ref |
| **L4** | turn windowing | yes | archive |

Escalation is **bounded**: L2 → L3 → L4, then explicit rejection. L1 (consolidation) is
what supplies the *unbounded-growth* answer; L2–L4 alone are recency schemes and, as
decision 5 states, insufficient on their own.

### 4.2 Measured behaviour (`projection-benchmark.py`)

Reference transcript, 138 turns. Budgets are benchmark configurations.

| budget | level | mechanism | est. out | util | full | stubbed | compacted | gate |
|---|---|---|---|---|---|---|---|---|
| 32,768 | 3 | L2+L3+L4 windowing | 20,256 | 71% | 93 | 20 | 4 | PERMITTED |
| 65,536 | 3 | L2+L3+L4 windowing | 44,305 | 72% | 150 | 75 | 23 | PERMITTED |
| 131,072 | 3 | L2+L3+L4 windowing | 111,451 | 88% | 326 | 276 | 80 | PERMITTED |
| 262,144 | 3 | L2+L3+L4 windowing | 230,934 | 89% | 627 | 577 | 170 | PERMITTED |
| 1,048,576 | 1 | L2 argument stubs | 912,571 | 87% | 2,401 | 1,868 | 1 | PERMITTED |

L0 baseline: 1,771,198 estimated tokens. Archival integrity: **0 archived messages
modified**; every reduction is a per-request projection.

### 4.3 Bounded growth under indefinite history

Archive replicated to simulate unbounded growth, with L1 consolidation applied:

| growth | turns | archive (est) | L2+L3 projection | after L1 cap |
|---|---|---|---|---|
| x1 | 138 | 1,771,198 | 703,915 | **302,918** |
| x2 | 275 | 3,542,396 | 1,402,175 | **302,918** |
| x3 | 412 | 5,313,594 | 2,100,435 | **302,918** |
| x4 | 549 | 7,084,792 | 2,798,695 | **302,918** |

**The archive grows 4×; the projected context does not move.** This is the property the
review asks to demonstrate, and it is what L2–L4 alone could not deliver (column 4 grows
linearly).

### 4.4 Limitations — stated, not glossed

1. **L1 caps size, not information.** Consolidation into a checkpoint discards detail the
   checkpoint did not capture. Mitigated by the archive retaining everything and by
   protecting the mandatory set (§4.5), not eliminated.
2. **Recency is still the L2–L4 signal.** Decision 6 forbids recency as the *sole*
   measure; M1 therefore protects a non-recency set (§4.5) and treats recency as one
   input among them, not the criterion.
3. **M1 does not implement intelligent summarisation** (per decision 5). L1 in M1 is a
   *structural* consolidation — a bounded, deterministic checkpoint of the mandatory set —
   not a model-written summary. The interface (`reduce(level)` returning a projection +
   a checkpoint object) is what lets M2 add a summariser without redesign.
4. **Estimator error is not a guarantee.** See §5.
5. **Windowing cannot satisfy a budget smaller than the mandatory set.** If the protected
   set alone exceeds the budget, the result is an explicit rejection, by design.

### 4.5 Mandatory (never reduced) vs eligible

| mandatory | eligible for reduction |
|---|---|
| system instructions / hard rules | old assistant prose |
| current user objective (latest turn) | old tool-call arguments (L2) |
| unresolved tool calls (no matching result) | old tool result bodies (L3) |
| current task decisions & constraints (checkpoint) | completed tool groups (L1) |
| relevant execution failures (non-zero exits, tracebacks) | superseded reasoning |
| pending actions | oldest whole turns (L4) |
| the compaction/summary turn | |

Protection is **structural predicates**, not recency: "has no matching `tool_call_id`",
"is the last user message", "matches an error marker", "was written by consolidation".
M1 enforces this in the projection and asserts it in tests.

---

## 5. Exact M1 implementation scope

### 5.1 In scope

| # | Item | Files |
|---|---|---|
| M1-1 | `ContextLimit` + 5-layer resolution, `ContextLimitUnresolved` | `core/context/limits.py` (new), `core/providers.py` |
| M1-2 | Catalog import of `context_length` via reviewed refresh | `scripts/refresh_reasoning_registry.py`, `core/reasoning/registry_generated.py` |
| M1-3 | Conservative estimator + calibration from provider `usage` | `core/context/budget.py` (new) |
| M1-4 | `ContextBudget`: reserve, margin, categories, `fits()`, rejection | `core/context/budget.py` |
| M1-5 | Deterministic projection L0–L4, mandatory-set protection | `core/context/projection.py` (new) |
| M1-6 | Archive references (stable ids) + retrieval via `ArtifactStore` | `core/context/projection.py`, `core/history.py` |
| M1-7 | Hard gate before **every** inference call, incl. inside the tool loop | `runners/deepinfra.py` (call site only) |
| M1-8 | Oversized-session recovery, read-side only | `core/context/projection.py` |
| M1-9 | Minimum telemetry (§ decision 8) | `core/context/budget.py` |
| M1-10 | Regression tests + benchmark harness | `tests/`, `docs/spec/clm-evidence/` |

**Fireworks/local:** the modules are shared, so wiring is a call-site change. **Proposed
for M1.1** to keep M1 tight and reviewable — flagged as a scope decision (§6, Q-7).

### 5.2 Explicitly out of scope (M2)

Tool-argument validation and bounded malformed-call recovery (D-4); model-written
summarisation; advanced observability; improved checkpoint semantics.

### 5.3 Non-negotiable invariants for M1

- Archive is append-only; projection is never persisted.
- No inference request is submitted above the resolved budget.
- A completed tool call is never re-executed by projection.
- Mandatory set is never reduced; if it cannot fit, reject explicitly.
- Existing permission checks and tool gates are untouched.

---

## 6. Outstanding decisions and blockers

### 6.1 Exact wording and recommendations for Q-1..Q-6

**Q-1 — Estimator fidelity.**
*Wording:* "Should the budget guard use a fixed chars-per-token divisor, a per-model
tokenizer, or an empirically calibrated estimator?"
**Recommendation (revised): `conservative = max(chars/2.2, piece_count)` + configurable
margin, calibrated from provider-reported `usage.prompt_tokens` when available.**
Evidence: `estimator-calibration.py` shows chars/3.5 under-estimates minified JSON by
**0.63**, bash/JSON arguments by 0.85, indented Python by 0.78 — all dominant in agent
transcripts. A single divisor is unsafe below 2.2 and wasteful above it.
**Conflict with my original report:** yes — I originally proposed calibrating *around*
chars/3.5. That is now rejected, because the divisor fails structurally on the exact
content this incident contained.

**Q-2 — Where the projection lives.**
*Wording:* "One shared module, or a per-runner implementation?"
**Recommendation: shared `core/context/projection.py`.**
**Conflict:** none.

**Q-3 — Retrieval of stubbed arguments.**
*Wording:* "Archive-only, reuse `ArtifactStore` + `tool_result_read`, or add a new
`transcript_read` tool?"
**Recommendation: reuse `ArtifactStore` + `tool_result_read`.** Reuses the authorized,
path-confined, restart-persistent store; no second retrieval mechanism.
**Conflict:** none.

**Q-4 — Default window for deepinfra.**
*Wording:* "Should there be a built-in default when nothing resolves?"
**Recommendation (revised): no default at all.** The catalog covers 100% of `chat`-tagged
models today, so layer 3 will almost always answer; where it does not, fail explicitly.
My original report's "catalog limit, falling back to an explicit error" is now
strengthened: the fallback is the *only* non-configured outcome.
**Conflict with my original report:** refined, not reversed.

**Q-5 — Escape hatch lifetime.**
*Wording:* "Is a one-release `CLM_STRICT_WINDOW=false` acceptable?"
**Recommendation (revised): no permanent bypass exists — see decision 7.** Replace it with
a **single-request, explicitly-typed, logged, bounded** override that is documented and
self-expiring; never a configuration flag that silently disables the gate.
**Conflict with my original report:** yes — I proposed a one-release flag. That is
rejected as too close to the failure mode being fixed (D-2).

**Q-6 — Scope of Phase 1.**
*Wording:* "Does tool validation ship with the budget gate or follow it?"
**Recommendation: split (M1 = budget/projection/limits, M2 = validation/observability).**
**Conflict:** none; this matches the review's decision 10.

### 6.2 New decisions raised by this review

**Q-7 — Fireworks/local wiring: in M1 or M1.1?** Recommendation: **M1.1**, so M1 is one
reviewable vertical slice on DeepInfra while the shared modules land provider-agnostically.

**Q-8 — Maximum reduction escalations per request.** Recommendation: **3** (L2, L3, L4)
then reject; configurable but never unbounded.

**Q-9 — Should consolidation (L1) run at a session boundary or mid-turn?**
Recommendation: **boundary only in M1** (deterministic, cache-stable); mid-turn
consolidation is M2.

**Q-10 — Where does the calibrated chars-per-token ratio live?** Recommendation: a
per-message-type table in `core/context/budget.py`, updated from the last response's
`usage`; never a single global constant.

### 6.3 Blockers

- **None blocking M1.** The metadata question is resolved (§1), so the `ContextLimit`
  interface can be finalised.
- **One caveat to record:** the catalog proves the *window* number but not the
  input/output split (1.2c, 1.3.4). M1 must therefore never infer the reservation from
  `max_tokens`; it must come from explicit config or the conservative constant. If
  provider behaviour ever diverges (rejecting below `context_length`), the reserved-output
  policy is the first thing to revisit.
- **Unverifiable without live inference (not required for M1):** whether the provider
  counts the output reservation against the same total. The incident arithmetic is
  consistent with it; M1's margin absorbs either interpretation at a cost of a few percent
  of headroom.

---

## Recommendation

Approve M1 as scoped in §5 with §5.3's invariants, on the resolution hierarchy in §2 and
the reduction ladder in §4. Four decisions materially change interfaces and should be
confirmed before M1's milestone spec is frozen: **Q-1** (estimator), **Q-3** (retrieval
reuse), **Q-5** (no permanent bypass), **Q-7** (Fireworks/local deferral). Q-4, Q-6, Q-8,
Q-9 and Q-10 do not change the interface and can be confirmed at review.
