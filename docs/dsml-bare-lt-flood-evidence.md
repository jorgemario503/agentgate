# Bare-`<` flood — session evidence (read-only)

**Slack reference:** <https://datosurf.slack.com/archives/C0BGLDT65TQ/p1796687263609179>
**Thread:** `1796687263.609179` (channel `C0BGLDT65TQ`)
**Scope:** read-only examination of the two symbol-flood replies as they exist on
disk. No inference, no replay, no re-run of either turn. Nothing here derives
from orchestration usage attribution.

**What this document is for.** The validator fix contains the failure; it does
not explain why the provider never materialised a call. This is the evidence for
the backend question, kept separate from the code change for exactly that reason.

---

## 1. How "flood" was identified without replaying anything

The saved transcript is the runner's own message list, exactly as replayed to the
provider:

`agent-sessions/slack/deepinfra_history/1796687263.609179.json` (413 messages)

Each assistant record carries only `role`, `content` and `tool_calls`. Counting
`<` in every assistant `content` gives **0** across the whole thread, and the
longest assistant `content` is 104 characters. So the flooded replies — the runs
of `<` lines — **are not in the saved transcript at all.**

They are in the operator's Slack scrollback, which is where the screenshot/link
comes from. That asymmetry is itself the first finding (see §4).

## 2. The last real structured call and its result, before each flood

Because the floods never entered the transcript, the last recorded state before
each one is a normal, completed structured call. Both floods followed the same
pattern: a call, its result, then a reply that was not persisted.

### Flood A — last recorded turn: message 202

| Index | Role | What it holds |
|---|---|---|
| 202 | assistant | `content: ""`, **`tool_calls`: 1** |
| 203 | tool | result of that call |

The call in message 202:

```
id      call-db5d8acb-4b0a-4cf5-92f7-10cddc0d097e
name    Bash
args    {"command": "cd /Users/jm/Documents/github/agentorchestrator && cat /tmp/part1…"}
```

Its result is a `SyntaxError` traceback, which is consistent with the reply that
followed: the session was stuck rebuilding a file from chunks because a denied
write had blocked its usual path.

### Flood B — last recorded turn: message 210

| Index | Role | What it holds |
|---|---|---|
| 210 | assistant | `content: ""`, **`tool_calls`: 1** |
| 211 | tool | result of that call |

The call in message 210:

```
id      call-d4e5a900-683e-4c5a-b45e-23886eb81ca4
name    Bash
args    {"command": "cd /tmp && python - <<'PY'\nimport ast\nsrc=open('/tmp/cat.txt'…"}
```

Its result is `parses` — the very command that fixed the chunk-assembly problem.

**Both last real calls were structured `tool_calls` and both executed.** There is
no half-formed call, no orphaned result, and no tool record without a matching
assistant call anywhere in the thread.

## 3. Did either affected completion carry structured `tool_calls`?

**Nothing was dispatched — that is certain. Whether the completion *carried* an
empty list or never produced a record is not separable from disk**, and I am not
going to dress one up as the other. What the record does establish:

* Of 200 assistant messages in the thread, **all 200 carry a non-empty
  `tool_calls` list**, and **zero** carry an empty `[]` list.
* The writer (`runners/deepinfra.py`) appends the `tool_calls` key only when the
  list is non-empty. A completion that *is* written therefore never shows
  `tool_calls: []` — so an empty list and an absent record are indistinguishable
  in this transcript. That is exactly why §3 cannot separate them.
* The transcript's run simply stops: there is no record for either flooded reply
  at all (see §1).

Two readings survive, and both end with nothing dispatched: the reply carried no
call and the turn ended, or the reply was discarded before persistence. Neither
involves a structured call reaching a handler.

## 4. Did any handler run after the model said it would read or edit?

**No.** There is nothing after either flood to run — the session stops.

The relevant internal evidence is that every single "let me …" preamble that
*was* persisted carried its call in the same record:

| Index | Calls | Prose (trimmed) |
|---|---|---|
| 2 | 2 | "I'll start by getting oriented…" |
| 63 | 2 | "Let me load the implement skill…" |
| 92 | 1 | "Now I have the picture. Let me cut the branch…" |
| 96 | 1 | "Now the configuration owner that derives…" |
| 168 | 1 | "Now assembling the full module…" |
| 259 | 1 | "Good — module is complete. Small formatting fix…" |
| 265 | 1 | "Now the imports and the rest of `spawn_runner`:" |
| 277 | 1 | "Now update the two existing test harnesses…" |
| 287 | 1 | "Now wire the configuration through `run_role_attempt`…" |
| 349 | 1 | "Now reorder the spawner so a blank identity…" |
| 391 | 1 | "Now replace the botched sections…" |
| 401 | 1 | "Now add the shared-directory guard…" |
| 407 | 1 | "Now pass it through both boundaries:" |

Thirteen for thirteen. Every intent sentence the transcript contains has its
structured call in the same record. The two flooded completions are the only
places an intent sentence appears without one — and those two are precisely the
replies with no record at all. No handler ran after them because nothing was
there to dispatch, and the turn ended there.

The audit log is consistent with this, and its coverage is worth stating
precisely. `agent-sessions/slack/1796687263.609179/audit.log`, scoped to the
thread's own window (records before `1796687532.5055912`, when the operator's
next session began), holds **83 `tool_call` records** — 77 `auto_allow` and 6
`blocked` — plus one `auto_approve_toggle`.

The audit log is *not* a complete record of executions: the transcript holds 210
assistant `tool_calls` and 210 matching tool results, against 83 audit records.
It records *decisions* (and only some of them), not every dispatch, so "nothing
in the audit log" is not on its own proof that nothing ran. The conclusion in §4
rests on the transcript instead: it pairs every call with its result, and there
is no call, and no result, after either flood.

*(The file is append-only and still grows while an investigation runs, so the
count above is taken at a fixed timestamp rather than "as of now". At the time
of writing it held 222 records, of which 138 were this investigation's own tool
calls.)*

## 5. Fields the existing logs supply — and the ones they do not

| Field | Value | Source |
|---|---|---|
| **Backend** | **`deepinfra`** | history is stored under `<runner_name>_history` (`core/history.py`), and `DeepInfraRunner.name == "deepinfra"` (`runners/deepinfra.py:1763`), so `agent-sessions/slack/deepinfra_history/` is the deepinfra runner's store |
| **Model ID** | **not recorded in this session** | the transcript carries no `model` field (0 of 413 records); see §5 |
| **`finish_reason`** | **not recorded** | 0 of 413 records carry it |
| **Provider completion ID** | **not recorded** | 0 of 413 records carry it |

Per-record field census over the whole thread:

```
fields present: ['content', 'role', 'tool_calls']
records carrying 'id':            0
records carrying 'finish_reason': 0
records carrying 'model':         0
records carrying 'timestamp':     0
records carrying 'usage':         0
```

The diagnostic designed to capture exactly these fields
(`runners/deepinfra_diagnostics.py`, emits `[diag] dsml_leak`) left **no event
on disk** for this session. Two things are true of that, and they must not be
merged:

* It fires only when the DSML *guard* returns, i.e. when `completion_error()`
  yields the leak error. Repeated `<` lines carry no protocol token, so the
  markup patterns would not match and the guard would not be entered — which is
  consistent with §3's finding that nothing was dispatched.
* Even if it had fired, `emit_leak_event()` writes with `print()`, which reaches
  the terminal only. The durable bot log that would have kept a copy landed on
  `troubleshoot/deepinfra-dsml` and is **not on `main`**;
  `~/.local/state/agentgate/logs/` does not exist on this machine. So *no
  `[diag]` line on disk* is weaker evidence than it looks: it means "not
  recorded", not necessarily "not emitted".

## 6. Backend evidence, reported separately

**Backend: `deepinfra`. Model ID: unknown for this session.**

The strongest thing the record supports, stated at exactly its strength:

* Every structured call in the thread is well formed and executes.
* Both floods came immediately after a *successful* structured call and its
  result.
* The two completions that flooded carried no call at all.

That shape — a model that has been emitting valid calls all session, emits one
with the intent sentence and an empty call channel — is the same signature
recorded in `docs/dsml-source-investigation.md` for the earlier DSML incidents
(PR #70's evidence), but at a different layer: **there the call leaked into
`content` as DSML; here the call did not materialise at all and the text channel
filled with repeated `<`.**

What cannot be established from disk, and is *not* asserted:

| Question | Status |
|---|---|
| Which model served thread `1796687263.609179` | **unknown** — not persisted |
| Whether the outbound request carried a `tools` array | **unknown** — nothing records it for these two calls |
| The provider `finish_reason` | **unknown** — read and discarded |
| The provider completion ID | **unknown** — the response `id` is never read into the record |

## 7. Why this is *not* added as a citable entry in the DeepInfra provider report

The prior investigation (`docs/dsml-source-investigation.md`, §7) set the
condition for a provider report explicitly: quote the captured response ID, the
model, the endpoint. **None of those is recoverable for this incident.**

* No `[diag]` event is recorded on disk for thread `1796687263.609179` (§5), and
  the only output path that existed when the thread ran was the terminal.
* No record in the thread carries `id` (0 of 413).
* A repository-wide search for the thread ID in tracked files returns nothing,
  and the only occurrences of the string in the session directory are this
  session's own `grep` commands echoing back.

So the incident is recorded here as an **uncitable symptom**, not inserted into
the provider report as a numbered finding. Inserting it there without a
completion ID would weaken a report whose whole value is that each entry names
its response. When the widened diagnostic (§8) captures an ID for a flood of
this shape, the entry can move.

## 8. Consequences for the fix

The validator fix is **sufficient to contain the failure** but is *not* an
explanation of it:

* Containment is end-to-end proven (see `tests/test_open_model_replies.py`): one
  terminal error, completed tool work preserved, flooded reply absent from Slack
  and history, on all three OpenAI-compatible backends.
* Containment does not answer *why the call never materialised*. That remains
  provider-side and unexplained.

The missing metadata is the blocker, and it is the same blocker the earlier
investigation recorded. Until `finish_reason`, the response `id`, and a
`tools`-present flag are persisted for a completion that *fails to call*, this
cannot be turned into an actionable provider report: there is no completion ID
to cite.

**Recommended next step (not implemented here):** widen the existing `[diag]`
event so it also fires when a completion carries *no* `tool_calls` while its
prose matches the flood/leak shape — the case that emitted nothing this time.
That is the smallest change that would make the next occurrence name its own
response.
