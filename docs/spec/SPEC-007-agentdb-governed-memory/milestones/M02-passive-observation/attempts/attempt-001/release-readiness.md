# M02 — Release-readiness closure

**Accepted candidate:** `185d283` · **Upstream:** agentdb `bbeca8a`
**Scope:** the four release-readiness items only. No new abstractions, no new capture mechanism.

---

## 1. Session-close lifecycle and buffer cleanup

**Found: two real defects, both fixed.**

### 1a. Buffer leaked at session close
`close_client()` never touched `_capture`. A session closing with observations buffered by a
turn that never reached finalization left the buffer in the runner for the life of the process.
Proven before fixing:

```
buffer before close: True
buffer after close : True <- leak
```

**Fix:** `close_client` now flushes a pending turn (as `interrupted`) and drops the buffer,
on all three runners. `flush_turn_experience` also clears in a `finally`, so the clear is
unconditional.

### 1b. Flush ordered after the client was already dropped
The first fix flushed *after* `self._clients.pop(...)`, so `flush_session_history` could not
find a client to save the archive — the durability guard then correctly refused the write, and
an interrupted turn's work was silently lost. My own test caught it:

```
[memory] turn experience not persisted (turn 0): history not durably saved
```

**Fix:** flush **before** the client is removed — the archive can only be saved through the
client still registered.

### Coverage (3 tests, all passing)
| Test | Asserts |
|---|---|
| `test_session_close_flushes_and_clears_an_unfinalized_turn` | no buffer survives close |
| `test_session_close_is_safe_with_no_buffer` | close on an unknown session is a no-op |
| `test_session_close_flushes_to_the_store_when_the_contract_supports_it` | the buffered turn is **persisted** as `interrupted` and the buffer cleared |

---

## 2. Environment metadata propagation

Verified, **without inventing state**.

| Configured | Resolved |
|---|---|
| *(none)* | `local` — AgentGate is single-deployment and runs these bots on the operator's host |
| `AGENTGATE_ENV=prod` | `prod` |
| explicit `"staging"` | `staging` |

Propagation to the stored record is confirmed end to end: a persisted turn carries
`environment = "local"`, `repository_id = "unknown"` (no repository evidence in a scratch
workspace).

**Removed:** all three runners read `getattr(self, "_environment", "")` — an attribute that
**does not exist on any runner**, so that branch was dead code implying state that was never
populated. Replaced with an explicit `environment=""` plus a comment stating where the label
actually comes from. Nothing was added to hold environment state.

---

## 3. Logical key versus historical record resolution

| Concept | Behaviour |
|---|---|
| **Logical identity** | the asset **key** — `memory/experience/<session-slug>/turn-NNNN`. Stable across every replacement. This is what a consumer asks for. |
| **Record id** | a **new UUID per version**. Two versions of one key have different ids. |
| **Resolution** | `assets.get(key)` / `find(prefix=...)` return the **live** version. The superseded version is archived, so it is excluded by default but still retrievable by id or with `include_archived`. |
| **Relations** | a relation stores `from_key → to_key`, i.e. **logical keys**, so it resolves across versions without update. Verified: a relation created against version 1 still resolves after version 2 replaces it. |
| **Evidence refs** | `(session_id, message_index, tool_call_id)` — they address the **archive**, not the record id, so they are unaffected by versioning. |

**Consequence for consumers:** never persist a record id as a durable handle; persist the key.
Record ids are per-version implementation detail. This is stated in the M02 contract and is what
`experience_key()` exists to make unambiguous.

---

## 4. Retained bytes versus actual SQLite growth

Measured on a real store, 200 replacements of **one** key (3-occurrence turn record):

| Measure | Value | Per replacement |
|---|---|---|
| Rows | 200 (1 live, 199 archived) | — |
| Logical bytes (`key + value + id`) | 116 760 B | **584 B** |
| Actual file growth | 217 088 B | **1 085 B** |
| **File / logical ratio** | **1.86×** | — |
| Freelist | 0 pages | no reclamation |

**Reconciliation.** The 1.86× gap is not unaccounted data. Each row lives in a 4 KB page that
SQLite fills only partially, plus the `id` primary-key index and the `key`/`agent_id` lookups
the replacement path performs. JSON record size is 501 B, logical row ~584 B, file ~1 085 B —
the ordering is consistent and the difference is page overhead, not duplication.

**Retention is consumer-defined.** Nothing in AgentDB or AgentGate decays, deduplicates,
consolidates or deletes these rows. `DELETE FROM memories` and archival-by-age remain explicit
operator actions. The spec should state the cost honestly: **~1 KB of file growth per
replacement of a given key**, linear, bounded only by how often a caller rewrites that key.

---

## Suite

```
1660 passed, 5 skipped (baseline 1657, +3 session-close tests; total +13 memory tests)
```
