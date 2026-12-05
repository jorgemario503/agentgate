# AgentGate — CLM M2 tool-lifecycle assessment

**Scope:** source-level assessment only. No implementation, merge, deployment or paid inference.
**Method:** code reading plus deterministic reproduction against the incident transcript
(`agent-sessions/slack/deepinfra_history/1795282796.617009.json`) and a synthetic workspace.

---

## 0. Headline

The previously reported "empty Bash calls" are **not one defect but two**, and only one of them
is model error:

1. **Harness defect (confirmed).** A tool call whose arguments are *valid JSON but schema-incomplete*
   is executed anyway. `Write` with `file_path` and no `content` writes an empty file and reports
   `Wrote <path>` — success. The harness confirms a lie to the model.
2. **Model error (confirmed, downstream of 1).** The model emitted six `{}` calls in one turn and
   four more in the next. That is a model-side generation failure, but it persisted because the
   harness gave it no distinguishable feedback and applied no bound.

The two interact: because `_safe_json_args` collapses every failure mode to `{}`, and because
handlers return ordinary strings for missing arguments, the model could not tell "I sent nothing"
from "the tool rejected my input". It diagnosed this itself at message 4237.

---

## 1. Tool registration and model-facing schemas

| Runner | Registration | Notes |
|---|---|---|
| deepinfra | `runners/deepinfra.py:1680` → `build_tools` | shared registry |
| fireworks | `runners/fireworks.py:1076` | shared registry |
| local | `runners/local.py:1079` | shared registry |
| claude | SDK built-ins + MCP server | **not** this registry |

`core/tools/registry.py:185` builds 8 base tools; `tool_result_read` (when a pipeline is present),
`skill_read`/`skill_list` (when a catalog is present), `failure_index` (CLM), and
`milestone_submit` (when workflows are enabled).

**Every tool declares `required`.** `_tool_schema` (`registry.py:31`) emits a JSON-Schema
`required` array — and **nothing consumes it at dispatch time**. That is the root of EXT-style
under-validation and the direct cause of defect 1.

---

## 2. Argument parsing and validation

### Confirmed defect A — `_safe_json_args` erases failure modes

`runners/deepinfra.py:312`, duplicated verbatim in `fireworks.py:290` and `local.py:248`:

```python
def _safe_json_args(raw):
    if not raw: return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}
```

Reproduced — eight distinct inputs, three outputs:

| input | result |
|---|---|
| `'{"command":"ls"}'` | `{'command': 'ls'}` |
| `''`, `'{}'`, `None` | `{}` |
| `'{"command": ls}'` (malformed) | `{}` |
| `'{"command": "ls'` (truncated) | `{}` |
| `'[1,2]'`, `'null'` | `{}` |

The model's view of "I emitted nothing" and "my JSON was broken" is identical.

### Confirmed defect B — handlers accept schema-incomplete arguments

Reproduced against a temp workspace:

```
Write({"file_path": "t.py"})            -> "Wrote /tmp/.../t.py"   (0 bytes on disk)
Edit({"file_path": "t.py"})             -> "ERROR: old_string not found"
Bash({})                                -> "ERROR: no command provided"
```

`_make_write` (`registry.py:80`) uses `args.get("content", "")`. A missing key is treated as an
intentional empty write. This is the mechanism behind the incident's empty
`tests/test_handoff_usage_ledger.py` (message 4238): the transcript's `Write` call carried
**88 bytes — `file_path` only, no `content`**.

### Evidence from the incident

2,102 tool calls: **15 with empty/absent arguments, 0 with unparseable JSON.** So the failures were
*not* parse errors. They were calls arriving structurally incomplete — consistent with the
provider truncating or dropping the `arguments` payload on long generations, which is why the
model's own diagnosis ("my content didn't come through", message 4239) is plausible rather than
confused.

---

## 3. Permission requests and justification origin

`_make_permission_callback` (`deepinfra.py:1335`) → `decide()` (`core/tool_policy.py:63`) →
`_describe_tool_call` (`runners/base.py:111`).

**Finding:** the justification shown to a human is derived **only from the tool call**, never from
the model's stated intent. For `Bash` it is `Run command:\n```{cmd[:800]}````. For an empty call this
renders as an empty code block.

- No harness defect for normal calls.
- **Gap:** a permission prompt for a schema-incomplete call asks the operator to approve nothing,
  and the operator cannot see that the arguments were truncated. Low severity (an empty command
  is refused downstream by Bash), but it is a real observability hole at the human gate.

---

## 4. Dispatch, execution status and result correlation

Dispatch is `_run_handler` → `asyncio.to_thread(tool.handler, args)` (`deepinfra.py:1100`).
Correlation uses `tool_call_id`, and result pairing is validated by CLM's projection
(`protected_indices`). No defect found in correlation.

**Gap:** there is **no execution-status concept**. A handler returns a string; success and failure
are indistinguishable except by inspecting the text. `_is_failure_result` (`core/context/projection.py:266`)
reconstructs status by matching error markers — a heuristic over prose. This is the single largest
structural gap in the lifecycle and the reason the other defects are invisible to every downstream
consumer (AgentDB, telemetry, the model).

---

## 5. Repeated invalid calls and unsuccessful loops

**Confirmed defect C — no consecutive-failure bound.**

`receive_response` (`deepinfra.py:1199`) loops over `max_tool_iterations` with no
consecutive-failure counter. The only backstop is the total iteration cap (configured at 200 in the
live `.env`). Reproduced from the transcript: messages 4225–4227 are three consecutive `{}` calls,
each answered `ERROR: no command provided`, with **no escalation and no change in feedback**. The
spiral continued to 4243 — roughly 15 wasted iterations in one turn.

A model that repeatedly fails identically should be told so explicitly and, after a small bound,
stopped. Today it is neither.

---

## 6. Boundaries already in place

| Boundary | Where | Verdict |
|---|---|---|
| Blocked-pattern gate | `check_blocked` before execution | sound |
| Ask/deny/allow ladder | `core/tool_policy.py:63` | sound |
| Skill-read bypass | `deepinfra.py` `_is_skill_read` skips lossy compression | sound |
| Read confinement | `_resolve` + workspace root | sound, but see below |
| CLM budget gate | `_enforce_context_budget` | sound; independent of this |
| Assistant/tool alternation | projection `protected_indices` | sound |

**Note on file reads:** `_make_read` resolves paths against the workspace but does not confine them
to it — `_resolve` (`registry.py:44`) returns absolute paths unchanged. This matches the existing
documented behaviour (the agent has real filesystem access), so it is **not** a new defect, but it
means "read boundary" means "cwd default", not "confined".

---

## 7. Model-generated errors vs harness defects

| Observation | Classification | Evidence |
|---|---|---|
| `{}` arguments emitted by the model | **model** | 15 calls in transcript; no parse failure |
| Empty `Write` silently succeeding | **harness** | reproduced: `Wrote ...`, 0 bytes |
| Malformed JSON indistinguishable from empty | **harness** | `_safe_json_args` collapses 6 modes |
| No escalation on repeated identical failure | **harness** | no consecutive-failure counter |
| `required` declared but never enforced | **harness** | `_tool_schema` output unused at dispatch |
| `files_written=[]` hard-coded | **harness** | `deepinfra.py:2000` |
| Permission prose from tool call only | **harness gap** | `_describe_tool_call` |

---

## 8. Proposed minimal fixes

Ordered by ratio of safety gained to code added. None requires a new abstraction.

**F1 — Stop lying about success (highest priority, ~8 lines).**
In `_make_write`, require `content` to be present:
`if "content" not in args: return "ERROR: missing required argument 'content'"`.
Same for `_make_edit`'s `old_string`/`new_string`. This alone fixes the empty-file incident.

**F2 — Make parse failure distinguishable (~20 lines, one shared module).**
Replace the three copies of `_safe_json_args` with one function returning a tagged result
(`("ok", args)` / `("empty", {})` / `("invalid", reason)`), and have the dispatch loop return a
structured `ERROR: invalid tool arguments (<reason>)` instead of executing. Reuse the existing
`required` arrays from `_tool_schema` — no new schema.

**F3 — Bound consecutive failures (~10 lines).**
Count identical consecutive failures per tool; after 3, return an explicit
`ERROR: repeated invalid call — stopping this tool loop` and end the turn. Reuses
`max_tool_iterations` semantics.

**F4 — Record execution status (~15 lines).**
Have the dispatch loop record `{"tool", "ok", "error_kind"}` per call. This is the prerequisite for
the AgentDB hooks below and is needed anyway for CLM failure records.

Total: roughly 50–60 lines, one shared module, no new concepts.

---

## 9. Passive AgentDB observation points

All of these **add no model-facing tools, no prompt tokens and no inference calls**. They read
values the code already computes.

| Signal | Available at | Notes |
|---|---|---|
| **Intent** (tool + arguments) | `deepinfra.py:1236` `args = _safe_json_args(...)` | already parsed |
| **Operation** (tool name, target) | `_describe_tool_call` (`base.py:111`) | already built for permissions |
| **Outcome** (ok/fail, error kind) | requires F4 | today only inferable from prose |
| **Reflection** (model's own words) | `response_text` (`deepinfra.py:1993`) | already extracted; `key_fact` takes 120 chars today |
| **Failure records** | `build_failure_records` (CLM) | **117 records already derivable** from the incident archive, 63 resolved / 54 unresolved |
| **Artifacts** | `_preserve_tool_result` → `ArtifactStore` | raw output already stored with a stable ref |

Two gaps worth naming:

1. **`files_written=[]` is hard-coded** (`deepinfra.py:2000`) while `files_read` is extracted. The
   middleware is structurally blind to writes. Fix: derive from `Edit`/`Write` calls already in
   the turn — no new parsing.
2. **`key_fact`** truncates the model's response at 120 chars and first sentence. The natural
   reflection ("my content didn't come through") is exactly what an observer would want, and it is
   currently discarded.

**Reuse, not new infrastructure.** CLM already persists raw results, derives failure records, and
exposes artifacts by stable reference. A passive observer would write to those existing structures.

---

## 10. Integration complexity

| Item | Effort | Risk |
|---|---|---|
| F1 required-argument checks | very low | none; changes only failing paths |
| F2 shared parse result | low | touches 3 runners identically |
| F3 consecutive-failure bound | low | changes loop control; needs a test |
| F4 execution status | medium | new return shape; prerequisite for hooks |
| `files_written` | very low | derive from existing tool calls |
| Passive hooks | medium | depends on F4; should stay out of M2 unless authorised |

**Estimated: 1–2 focused sessions** for F1–F4 plus tests. The AgentDB hooks are a separate,
smaller change once F4 exists.

---

## 11. What I did not verify

- **Whether the provider truncated the arguments** or the model emitted `{}` itself. The transcript
  cannot distinguish these; the stored call is post-parse. Resolving it would need provider-side
  logs.
- **The Claude runner's path** — it uses SDK built-ins plus MCP, not this registry, and was not
  assessed.
- **Whether other sessions show the same pattern** — I checked one archive only.

---

## 12. Recommendation

M2 should be scoped to **F1–F4**, which are small, independently testable, and each closes a
confirmed harness defect. The `required` arrays already exist, so F2 adds no schema. F4 is the
prerequisite for any passive AgentDB observation and should land before hooks are considered.

Do not build a validation framework. The smallest correct change is: check the arguments you
already declared as required, tell the model when parsing failed, and stop after repeated
identical failures.
