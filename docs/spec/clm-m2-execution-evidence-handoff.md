# Execution-evidence handoff — what the host can actually observe

**Scope:** source-level findings for a future passive AgentDB integration.
No AgentDB changes are made here.

---

## 1. Structured outcomes are available in memory, keyed by tool-call ID

`ExecutionRecord(tool_call_id, tool, status, failure_kind, executed)` is
recorded by `_record_execution` at the exact point the `tool` message is
appended (`runners/deepinfra.py:1402`), keyed by `tc["id"]`.

`status` comes from the invocation that did the work (`ToolResult`), not from
reading the result text. For Bash it is the real process exit code; for Edit
and the other file tools it is a structured failure kind (`no_match`,
`ambiguous_match`, `write_error`, …).

## 2. It does not persist — and the archive has no suitable write point today

Verified: after a turn, the archived tool message carries exactly
`['content', 'role', 'tool_call_id']`. The `ExecutionRecord` lives only in the
per-client `ExecutionLog` (in-memory, capped at 500, lost on restart).

The history store is a plain JSON message list (`core/history.py:65`). Adding a
sidecar means changing the persisted file format — outside this slice. **Reuse
is therefore not yet possible**: there is a write *site* but no write
*mechanism*.

## 3. `files_written=[]` means "no evidence collected", not "no writes occurred"

This is the important correction. All three runners pass a literal empty list
(`deepinfra.py:2107`, `fireworks.py:1371`, `local.py:1379`). Nothing ever
populates it — not the tool layer, not the middleware.

Worse, the sibling field is also not tool evidence: `files_read` comes from a
**regex over the assistant's prose** (`_extract_files`, `deepinfra.py:109`):

| assistant text | reported "files" |
|---|---|
| `"I edited /tmp/a.py and wrote /tmp/b.py"` | two files |
| `"Done."` | none |
| `"The file src/x.py was updated"` | `src/x.py` |

So a turn that writes a file without naming it reports nothing, and a turn that
merely mentions a path reports it. `files_written=[]` must be read as
**"the host never asked"**, never as a claim that no writes happened.

A real signal is now available but unused: `Write`/`Edit` return
`outcome={"path": ..., "bytes_written"|"matches": ...}`. Wiring that into
`record_turn_context` would turn an empty literal into evidence.

## 4. Permission decisions: the decision is recorded, the reason is not

`append_audit_log` records `{tool, target[:500], decision}` where decision is
one of `blocked`, `deny_rule`, `policy_allow`, `auto_allow`, `allow`, `deny`,
`answered`, `error`.

The human-readable `description` (`_describe_tool_call`) is shown in the prompt
and **not** logged. An observer can therefore learn *that* a call was asked
about and *what the answer was*, but not *why* it was asked.

`description` describes the **call**, never the model's intent — it is built
from the arguments (`f"Run command:\n```{cmd[:800]}```"`). No hook in the code
carries the model's stated reason for wanting an action.

## 5. Full assistant response: available, then truncated

At `deepinfra.py:2105` the *complete* `response_text` is in scope. Two things
are then derived from it destructively:

* `key_fact` = `response_text[:120].split(".")[0]` — the first sentence only;
* `files` — the prose regex above.

So the naturally expressed reflection a passive observer would most want is
discarded at the moment it is available. The full text is passed to
`_record_outcome(response_text, ...)` but not to the middleware.

## 6. What this means for the integration

| signal | available at | currently persisted | hook cost |
|---|---|---|---|
| intent (tool + args) | permission callback | target truncated to 500 | none — already in scope |
| permission decision | `append_audit_log` | yes | none |
| permission *reason* | `_describe_tool_call` | **no** | one extra audit field |
| operation outcome | `ToolResult` | **no** (memory only) | needs a persistence point |
| files written | `Write`/`Edit` outcome | **no** (literal `[]`) | pass the list through |
| full reflection | `response_text` | **no** (120 chars) | pass the text through |

None of these requires a new model-facing tool, a prompt change, or an
inference call. The gaps are all in what the host *forwards*, not in what it
*knows*.

**Blocking prerequisite:** outcome persistence. Until a record survives restart,
an observer would be recording a per-session guess.
