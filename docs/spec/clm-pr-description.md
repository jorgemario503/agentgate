# CLM M1 — bounded inference context

Replaces the defect behind the 1,048,584-token incident: a context window that
could silently resolve to "unlimited", and a request path with no gate.

**Frozen candidate:** `0291b7a2395aa3d172388f3394127794d8688667`

---

## What changed

**Per-model limit resolution.** `core/context/limits.py` resolves a window from
explicit config, then the provider catalog, then a maintained override — and
otherwise **fails loudly**. There is no provider-wide default. The configured
model resolves to 1,048,576 tokens from a 90-model catalog imported by
`scripts/refresh_model_limits.py`.

**Archive/projection separation.** The transcript is append-only. Reduction
derives a bounded view and never writes back. The old destructive trim/compact
paths are inert once a budget exists.

**Deterministic reduction ladder.** Argument stubs → result compaction → turn
windowing → consolidation. Consolidation is what bounds size against an
unbounded archive.

**A hard pre-inference gate.** Every request — including every tool-loop
iteration and every recovery attempt — is measured in full (messages, tool
schemas, output reservation, safety margin) and refused if it cannot fit.
Bounded provider context-limit recovery re-reduces rather than raising the limit.

**Mandatory content is never truncated.** Every user turn is carried complete;
if the mandatory set cannot fit, the request is refused.

## Behavioural evaluation

42 runs (7 tasks × 3 repetitions × 2 arms), model `deepseek-ai/DeepSeek-V4.1-Flash-1017`.

| arm | complete | constraint violations | repeated side effects | input units | cost |
|---|---|---|---|---|---|
| FULL (unreduced) | 16/21 | **0** | **0** | 1,146,774 | $0.239 |
| CLM (projected) | 20/21 | **0** | **0** | 719,522 | $0.154 |

Totals: 1,866,296 input + 34,217 output = 1,900,513 units, **$0.39 against a
$5.00 cap**. Zero constraint violations and zero repeated side effects in both
arms.

**These results do not establish statistical equivalence** — 21 runs per arm is
too few. FULL's five incomplete runs were harness limits (8 tool iterations),
not model-quality findings.

## Context savings

| archive | full | projected | saved |
|---|---|---|---|
| 100 turns | 41,089 | 19,678 | 52% |
| 300 turns | 123,289 | 24,197 | 80% |
| 1,000 turns | 410,989 | 40,107 | 90% |

Mandatory context is a constant ~2.9% of the archive; overall savings grow with
size. Two different figures — do not read one as the other.

## Performance

3,000 turns × 100 iterations: **3,368 ms → 2,932 ms** (~1.15×). A single
projection is ~29 ms. Preparation is paid up front; the gain comes from reuse
across reduction levels.

## Tests

**1316 passed, 3 skipped** (baseline before CLM: 1009). 39 test files touched or
added; the CLM subset is 267 tests.

## Configuration required

**None.** A model in the catalog needs no setting.

```dotenv
DEEPINFRA_CONTEXT_WINDOW=   # blank: resolved from the catalog (recommended)
DEEPINFRA_MAX_TOKENS=       # blank: 4096 output reservation, sent explicitly
DEEPINFRA_SUMMARY_MODEL=    # optional; enables summarisation over truncation
```

**Breaking change:** a model the catalog does not publish now **fails at client
construction** with a message naming the variable to set. This is the intended
fix for silent unbounded growth. If you run a model outside the catalog, set
`DEEPINFRA_CONTEXT_WINDOW` explicitly before deploying.

## Deployment

1. Merge to `main`.
2. No migration, no data change. Histories and archives are read, never rewritten.
3. Refresh the catalog if models have changed since 2026-12-04:
   `.venv/bin/python scripts/refresh_model_limits.py --apply` (review the diff).
4. Restart the bot. On the first request per session the projection may miss the
   prompt cache once.
5. Watch for `[clm]` telemetry lines: `context_budget_permitted` /
   `context_budget_rejected`, with `reduction_level` and `utilization`.

## Rollback

Revert the merge commit and restart. **No data migration is involved**, so
rollback is safe at any point: the archive was never rewritten by CLM, and
pre-CLM code reads the same files. Any session that compacted under CLM keeps its
archive; the old code will simply re-send more of it.

## Verification after deploy

```bash
# limits and catalog
.venv/bin/python -c "from core.context.limits import resolve_context_limit; \
  print(resolve_context_limit('deepseek-ai/DeepSeek-V4.1-Flash-1017').describe)"

# gate telemetry: one [clm] line per provider request
grep '\[clm\]' <bot log> | tail

# projection arithmetic without touching anything
.venv/bin/python docs/spec/clm-evidence/m1-budget-benchmark.py --growth
```

## Known limitations

- **Mandatory context grows with archive size.** Long histories must eventually
  be refused rather than truncated. This is by design.
- **The estimator is approximate**, not a proven upper bound. Provider reporting
  is authoritative; a mismatch triggers bounded re-reduction.
- **Live provider context-limit recovery is unverified** — covered by mocked
  tests only.
- **No independent review.** Every review in the record is same-agent. Approval
  provenance is documented honestly in
  `docs/spec/clm-review-workflow-findings.md`.
- **Preparation cost.** A cold projection is slower than pre-CLM (41 ms vs 34 ms);
  the gain only materialises on reuse.
- **Conflict with AgentDB:** none. AgentDB integration is unchanged.

## Scope

Contains **no AgentDB Phase 1 changes**. Candidates `9e35279` (AgentDB) and
`04ab504` (AgentGate) are frozen separately and are not in this branch.
