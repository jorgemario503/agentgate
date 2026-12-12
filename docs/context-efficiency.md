# Context efficiency (native tool-result compression)

Status: **implemented, default OFF.** Optional feature; nothing changes unless
you set a flag. This page is the operator and contributor guide for the feature.

## What it does

When a tool returns a **bulky text result** (long logs, large JSON, minified
assets), AgentGate can compress it before the model sees it, keeping the exact
original on disk and retrievable. This saves input tokens on the stateless
runners (local / fireworks / deepinfra) that re-send full history each turn.

It is **targeted and conservative**:

| Content | Behaviour |
|---|---|
| Repetitive logs | Collapse similar lines; keep first/last of a run, **all** error/fatal/traceback/exit lines and surrounding context |
| Large JSON arrays/objects | Annotated summary with counts + representative/anomalous records |
| Dense lines (minified JS/CSS, base64) | Keep head + tail, elide the middle with a count |
| Source code, diffs, tracebacks | **Conservative** — never lossy-reworded; tracebacks keep the terminal exception |
| System / user / assistant messages | **Never touched** |

Compression is **not redaction**. Secrets are not scrubbed by this feature.

## Safety properties (enforced by tests)

- **Fail open.** Any error returns the original tool text unchanged; a tool turn
  never breaks because of compression (`compact_fallback`).
- **Original always kept.** If the original cannot be stored, the text is *not*
  compressed (no lossy output under a false retrieval promise).
- **Prefix-stable.** A tool message is transformed once, when first appended; it
  is never rewritten when later turns arrive, so the provider cache prefix holds.
- **Retrieval is authorized.** `tool_result_read` checks the caller's session
  **and** workspace on every read; an id from another session returns nothing.
  Ids are opaque, path-confined, restart-persistent, and reads are bounded.
- **No new network/model calls.** Pure, deterministic, in-process.

## Configuration

In `.env` (or the environment):

```dotenv
AGENTGATE_TOOL_COMPRESSION_ENABLED=true   # master switch (default false)
AGENTGATE_TOOL_COMPRESSION_MIN_CHARS=4000 # only results >= this are considered
AGENTGATE_TOOL_ARTIFACT_DIR=              # blank -> <session-base>/_artifacts
```

With the flag off, outbound requests are byte-for-byte identical to before.

## Example: compressed tool output and retrieval

A `Bash` result of 3,000 log lines with one `FATAL` becomes (elided middle):

```
INFO step 0 ok latency=0ms
…[1499 similar lines elided: info step # ok latency=#ms]…
INFO step 1500 ok latency=3ms
FATAL disk full at /var/data
INFO step 1501 ok latency=4ms
…[1498 similar lines elided: info step # ok latency=#ms]…
INFO step 2999 ok latency=6ms

[AgentGate compressed tool result | original=<64-hex-id> | original_chars=58,918 |
 emitted_chars=612 | transforms=log_collapse |
 retrieve=tool_result_read('<64-hex-id>', start, limit)]
```

The model can recover any part exactly:

```
tool_result_read(artifact_id="<64-hex-id>", offset=0, limit=20000)
```

## Cross-turn deduplication (C2, optional)

When `AGENTGATE_CROSS_TURN_DEDUP_ENABLED=true`, a tool result whose bytes were
already produced **verbatim** earlier in the same session is replaced by a
short pointer to the original instead of being re-sent:

```
[AgentGate duplicate tool result | identical content already sent earlier in
 this session | occurrence #2 | original=<id> |
 retrieve=tool_result_read('<id>', start, limit)]
```

Properties: exact byte matching only (no near-match folding in v1), earliest
copy is canonical, index persists across restart, scoped per session+workspace
(no cross-session exposure), and applied to the *new* result only — earlier
messages never change (prefix-stable). Composes with compression: a duplicate
short-circuits to the pointer; a first occurrence goes through compression.

> **Source of truth:** [`injection-ground-truth.md`](injection-ground-truth.md). This page
> goes deeper on the repo map; it is one asset among several.

## Repository map (C3, optional)

When `AGENTGATE_REPO_MAP_ENABLED=true`, AgentGate injects a small, deterministic
**repo map** at session start and on resume: language breakdown, top-level dirs,
and Python classes/functions with `file:line` and signatures. It is added as
*ephemeral per-session context* (a system-role message just before the user
turn), so the cacheable system-prompt prefix is not disturbed.

It is injected **once per session, not per turn**. The map is near-static, so
re-sending it every turn would spend the budget on identical text and re-scan the
repository on every message. The scope is declared in `core/injection.py` and
consulted *before* the producer runs, so a warm turn does not scan at all.

- **Rooted on session evidence:** the session workspace is a scratch dir that
  usually sits inside some other checkout, so walking up from it finds the wrong
  repository. The root comes from paths *this session* named that exist on disk,
  plus the workspace when it is not nested. `ADDITIONAL_DIRS` is not evidence —
  it is the operator's registry, and treating it as evidence made the first entry
  win, which is how a session working in one project received a map of another.
  When nothing resolves to a repository, **no map is injected** — a wrong map is
  worse than no map, because the model cannot tell the difference.
- **Scoped, not place-dependent:** `core/injection.py` declares the scope of each
  context asset. The map and the orientation block are session-boundary assets,
  so a warm turn neither builds nor sends them; retrieved memory is a per-turn
  asset and still is. The declaration also stops the two from overwriting each
  other, which a single shared variable allowed.
- **Safe scanning:** root-confined, honours `.gitignore` plus a default deny
  list (VCS dirs, `.env`/key/credential files, vendored deps, build output,
  caches, binaries). Oversize and binary files are skipped, not guessed. Project
  code is parsed with `ast` and **never executed**.
- **Incremental:** a per-file content-hash manifest is persisted; unchanged
  files are reused across restarts, changed/added/deleted files update the map.
- **Bounded:** rendered to a token budget (`AGENTGATE_REPO_MAP_MAX_TOKENS`).
- **Exact source stays on demand:** the map is an overview; the model reads
  exact bytes with the existing `Read`/`Grep` tools (no new broad-access tool,
  so secret/ignore protections are unchanged).
- Syntax errors are reported in the map (`parse_failures()`) and the scan
  continues; a failed map build yields no segment (normal context unchanged).

## Where it lives

| Module | Role |
|---|---|
| `core/tool_compression.py` | Pure transforms + `maybe_compress()`; never raises |
| `core/artifacts.py` | Bounded, scoped, restart-persistent original store |
| `core/tool_pipeline.py` | Shared runner adapter + `tool_result_read` handler |
| `core/config.py` | Flags (`AGENTGATE_TOOL_COMPRESSION_*`) |
| `runners/{local,fireworks,deepinfra}.py` | One call at the tool-result boundary |

## Tests

```bash
python -m pytest tests/test_artifacts.py tests/test_tool_compression.py \
                 tests/test_tool_pipeline.py tests/test_runner_tool_compression.py -q
```

Covers: disabled == identity, log/JSON/dense/traceback transforms, fail-open,
store-unavailable refusal, retrieval round-trip, cross-session isolation,
path/symlink security, metadata + prefix stability.

## Measuring the effect

An offline, deterministic replay harness ships with the project:

```bash
python -m core.benchmark
```

It runs built-in synthetic fixtures (a repetitive log, a large JSON array with
an anomaly, a dense minified asset, and a repeated file read) through three
variants — baseline (raw), compression only, and compression + dedup — and
prints per-session token estimates (~chars/3.5). It makes **no network or model
calls**; the numbers are estimates on synthetic fixtures, useful for comparing
configurations, not a production measurement.

To exercise the same feature against a real model, use the opt-in live checks
(they are budget-guarded and skipped by default):

```bash
AGENTGATE_LIVE_TESTS=1 AGENTGATE_LIVE_TOKEN_BUDGET=6000 \
  python -c "from core.live_task_check import run_task_correctness; print(run_task_correctness())"
```

These reuse the configured `DEEPINFRA_*` environment variables and model id and
enclose the whole run in a hard cumulative token budget. With `AGENTGATE_LIVE_TESTS`
unset (the default) they do not run and cost nothing. See
[live-tests.md](live-tests.md) for the full operator guide (enabling, budget
semantics, reading results).

## Context Lifecycle Management (CLM) — Phase 1

CLM Phase 1 (delivered; originally specified under `docs/spec/context-lifecycle-*`, now
consolidated here) makes AgentGate own the inference **context lifecycle** independently of the
model/provider. It establishes four separated lifecycles: complete recoverable **execution
history**, bounded **active context**, **task state**, and **evidence artifacts**.

Phase-1 guarantees, enforced by `core/context/*` and its tests:

- **Budget enforcement:** no inference request is knowingly submitted above the resolved context
  budget; missing configuration cannot silently enable unbounded growth (`core/context/budget.py`,
  `limits.py`, `estimation.py`).
- **History vs active context:** execution history stays recoverable after context reduction; the
  request carries a bounded projection, not the raw archive (`core/context/projection.py`).
- **Cross-turn/within-turn management:** context management operates within and across turns;
  completed operations are never replayed (`projection.py`, `dedup.py`, `recall_exclusion.py`).
- **Tool-call integrity:** tool-call/result relationships remain valid; malformed tool calls cannot
  invoke handlers; oversized sessions recover without replaying completed side effects
  (`core/context/tool_pipeline.py`, `tool_compression.py`, `dir_validation.py`).
- **Observability + regression:** `core/context/*` and the tests that exercise it cover the above.
- **Execution integrity (M2):** tool arguments are validated against each tool's declared schema
  *before* dispatch, so a refused call cannot produce a side effect; every execution records its
  own status and failure kind structurally rather than leaving it to be re-derived from prose
  (`core/tools/arguments.py`, `core/tools/registry.py`). See below.

For DeepInfra, the default 4,096-token reservation leaves room for generation
when measuring input. With no configured `MAX_TOKENS` or
`DEEPINFRA_MAX_TOKENS`, the runner omits `max_tokens` and DeepInfra applies the
model's output limit within the context window. An explicit setting both
reserves that many tokens and caps the request.

Module map: `budget`, `limits`, `estimation`, `projection`, `dedup`, `recall_exclusion`,
`managed_guidance`, `repo_map`, `tool_pipeline`, `tool_compression`, `artifacts`, `cache_key`,
`dir_evidence`, `dir_validation`, `model_limits_generated`, `orientation`.

**Out of scope / future direction:** the long-term objective — CLM as a fully provider-agnostic,
shared capability beyond Phase 1 — is **unapproved future architectural direction**, not a
committed obligation. Revisit via a new specification if pursued.

## Failure lookup uses structured outcomes

`failure_index` tells the model which earlier tool calls failed, so it can check whether an
approach already failed before retrying. It is built from the transcript, and the question it
asks — *did this result fail?* — is answered from the execution record, not from reading the
result text.

The text classifier was the original source of truth and is still the fallback, but on its own it
gets both directions wrong: a command that exits 0 while quoting an error in its output (a test
fixture, a log file) reads as a failure, and a real failure whose message names no error keyword
reads as a success.

**One rule governs where the record may be used.** A tool result may use structured evidence — or
participate in failure resolution — only if it **pairs with a call in its own assistant batch**.
A user message closes the batch. Unmatched results fall back to the text classifier, and an
unmatched error is reported as **unresolved and unattributed**. Resolution requires the same
operation (tool name plus canonicalised arguments), and a success resolves a failure only when it
came later.

Consequences worth knowing when reading the code (`core/context/projection.py`):

- a text-only handler supplies no structured outcome, so its result is classified by text — its
  record is marked as producing none rather than defaulting to success;
- a call id is unique only within one assistant message, so ambiguity across the transcript
  declines to the text fallback instead of guessing;
- absent, ambiguous or unmatched evidence changes only *which classifier decides failure*. The text
  marker classifier decides; batch pairing and the resolution rules still apply exactly as above.
  So an unmatched error is still reported as a failure, but as **unresolved and unattributed**,
  and it cannot be resolved by an unmatched success.

This changes no context-reduction decision: `protected_indices`, the checkpoint digest and
`PreparedArchive.failure_flags` still use the text classifier. DeepInfra is the only runner that
builds `failure_index`. For the full finding, including the defects that motivated it, see
[`docs/spec/clm-m2-execution-evidence-handoff.md`](spec/clm-m2-execution-evidence-handoff.md).
