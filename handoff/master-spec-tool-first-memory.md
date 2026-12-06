# AgentDB and AgentGate spec — Tool-first memory

This spec supersedes the initial **Scoped learned knowledge** spec.

## Goal

Improve task accuracy and reduce repeated context. Let agents look up learned guidance and older session details on demand. Give the model one brief automatic handoff when essential session state is missing. Keep scope, access, activation, and corrections under host control.

| Asset | Pilot behavior |
|---|---|
| Learned guidance | Native search tool. Try a targeted nudge only when replay shows a recurring missed lookup. |
| Episodic details | Keep the live transcript. Pilot authorized, same-session recall in place of raw episodic replay. |
| Resume and compaction state | Supply one brief handoff when equivalent state is missing from retained history. |
| Other governed memory | Preserve existing behavior, including conflict and override handling. |

## Deployment baseline

The November 21 AgentDB 0.7.0 deployment assessment found four directory-tracking records, no curated observations or canonicals, and 596 outcomes. Treat those counts as a dated baseline. The reviewed AgentGate checkout requires AgentDB 0.10.0 or later. Before the pilot, record the installed version, effective capture settings, both legacy consolidation paths, and candidate traces.

A successful runner turn can be recorded as `task_complete`. Capture independent work-item outcomes separately. The automatic consolidation hook counts middleware events and can archive its sources. The AgentGate session-close synthesis flag controls a separate path. Keep pilot evidence outside both paths' candidate pools. [AgentGate dependency](https://github.com/jorgemario503/agentgate/blob/520202f4ac86943423da058fec40dc5e8a7eeea2/pyproject.toml#L43) · [Middleware event](https://github.com/datosurf-dev/agentdb/blob/aa4bb1df7060d4ca1fb95b1e5606b540d92d30d9/src/agentdb/adapters/middleware.py#L169) · [Automatic consolidation](https://github.com/datosurf-dev/agentdb/blob/aa4bb1df7060d4ca1fb95b1e5606b540d92d30d9/src/agentdb/interface/client.py#L676)

## Scope decision (recorded after AgentDB #20)

The pilot below was written before anything shipped. What actually shipped, and what
that changes about this plan:

| Piece | Status |
|---|---|
| **Maintainer-managed guidance** — one short instruction for a specific decision, selected by a maintainer-configured record key | **Delivered** as infrastructure (#48, #49). Selected guidance is **inactive** — see below. |
| Per-request withdrawal of a record | **Delivered** — a consequence of the `select_unique()` lookup, not a separate mechanism |
| Recall exclusion for the guidance namespace | **Delivered**, DeepInfra-specific, independent of selected guidance. Compaction summaries are excluded on all four runners — a different namespace with no such policy (see *What is actually active today*). |
| **Learned-claim lifecycle** (Milestone 1 below) | **Deferred.** Implemented and archived at branch `learned-claims-v1` / tag `learned-claims-v1-archive` in agentdb. No consumer needs it yet. |
| **Automated distillation** (Milestone 2) | **Deferred.** Promotion thresholds and shadow replay have no evidence to tune against. |
| **Learned search tool** (Milestone 3) | **Deferred.** Requires a taxonomy decision and a consumer. |
| **Session continuity** (Milestone 4) | **Part delivered** — compaction persistence, summary exclusion and exactly-once retained-handoff delivery shipped (#51, #52); the episodic-recall audit closed with no runtime change (#53). Recovery for a re-created session and `recall_session` remain deferred. See [`continuity-slice-spec.md`](continuity-slice-spec.md). |
| **CLM M2 — execution integrity** (separate specification, not this pilot) | **Delivered and merged** (#61). Tool arguments validated before dispatch; execution status recorded structurally. Then (#63) DeepInfra's `failure_index` prefers those structured outcomes for results paired within their own assistant batch, falling back to the text classifier when evidence is missing or ambiguous; an unmatched error stays unresolved and unattributed. Adds no AgentDB dependency. See [`clm-m2-execution-evidence-handoff.md`](../docs/spec/clm-m2-execution-evidence-handoff.md) §7–§11. |

### Why selected guidance is inactive

Maintainer-managed guidance delivers only when the host can supply the **current
logical work item's** verified repository and task. Nothing in the open-model runtime
does: the workspace path is a scratch directory, `ADDITIONAL_DIRS` is a reach registry,
conversation history is user- or model-controlled, and a process-wide setting cannot
serve a shared bot. The runner therefore declines to deliver, and
`managed_guidance_unavailable_reason()` reports `"no verified work item binding"`.

Activation requires a real workflow that supplies that binding from trusted host state
before each request. The seam is
`DeepInfraRunner._verified_work_item_binding()`; its four conditions are documented in
`README.md`. Until such a workflow exists, maintainer-managed guidance stays available
but inactive.

### What is actually active today

* records under `memory/guidance/` never reach the model through generic recall —
  **DeepInfra only**; Local, Fireworks and Claude pass `include_guidance=False`. The
  exclusion is the public `AgentDBMiddleware(exclude_key_prefixes=)` option;
* records under `memory/compaction/summary/` never reach the model through generic
  recall on **all four runners** (DeepInfra, Local, Fireworks, Claude). A handover note
  belongs to the session that wrote it, and this namespace carries no guidance policy,
  so every runner that injects generic recall excludes it;
* a withdrawn guidance record stops resolving on the next request;
* the legacy compaction callbacks persist the summary and retain it in the
  compacted transcript (#51). DeepInfra’s normal budgeted path now projects
  a bounded provider request from an append-only transcript (CLM M1, #56);
* if the transcript already contains a legacy handoff, the resume digest
  omits its duplicate (#52);
* the repo map injects at session start or resume, unchanged.

Maintainer-managed guidance remains **available but inactive** until a host supplies a
verified work item (see *Why selected guidance is inactive*).

## Milestone 1 — AgentDB claim lifecycle (deferred, see scope decision)

- **Propose.** Create an immutable revision with one conditional claim, a stable knowledge ID, explicit `repository_id` and `task_type`, and snapshots of supporting and contradicting observations pinned to source IDs. Validate source existence, readability, and exact scope. Preserve source observations. Repeating the same proposal operation with the same content and evidence reuses the revision.
- **Activate.** Publish the exact proposed revision after revalidating evidence and authorization. Enforce one active revision per knowledge ID. Record actor, time, and reason. Human-approval provenance requires an explicit human event.
- **Suspend or replace.** Remove suspended revisions from search immediately. Replace revisions atomically and preserve history.
- **Correct evidence.** Preserve `write()` conflict semantics. Durably invalidate dependent revisions when a genuine conflict contests a referenced observation or an authorized action explicitly withdraws, corrects, or rescopes it. Use source-ID-based supersession when a repeat write cannot express the correction, including same-text rescoping. An unrelated record sharing a key leaves the claim valid. Conflict closure, sibling deletion, or restoring the original evidence must not resurrect a revision without explicit revalidation and activation.
- **Retrieve.** Before candidate caps or ranking, require active state, exact scope, valid evidence, and readability of all required sources. Apply query-dependent relevance and allow an empty result. Return structured claim revisions and metadata without raw source excerpts. Loss of access for one caller affects that caller's results.
- **Inspect.** Let authorized callers inspect proposal state, revision history, evidence references, lifecycle actors, and withdrawal reasons.

AgentGate supplies repository identity and an opaque, nonempty task type. Generated text cannot establish or broaden scope. Keep learned claims out of generic retrieval and legacy consolidation. Guard their lifecycle against generic writes and deletes. Prefer the existing `memories` table if it can enforce those guarantees. Preserve compatibility with existing record kinds and databases.

Exclude invalidated and superseded claims from search immediately. Preserve enough lineage to explain the decision. Configurable retention and dependency-aware purging are follow-up work. If embeddings are later justified, index active revisions outside the request path. Deduplicate jobs by revision, content digest, and embedding model. Remove withdrawn revisions from the active index.

**Acceptance tests** cover proposal invisibility before activation, exact scope, abstention on unrelated queries, candidate starvation, source authorization under deny-by-default policy, concurrent replacement, same-text rescoping, edit-then-restore before any read, explicit archive or deletion, and unrelated same-key siblings. Confirm that resolving a conflict does not make invalidated guidance reappear. The deterministic fixture exercises the API independently of any promotion threshold.

## Milestone 2 — AgentGate observation capture and shadow distillation (deferred)

Pilot one repository and two common task types. Capture user corrections, verified checks, and confirmed failure causes. Each observation carries a stable source-event ID, work-item ID, repository, task type, author, provenance, and evidence reference. Personal preferences also require an explicit user subject.

Deduplicate repeated delivery by source-event ID. Keep agreeing observations from independent work items. Raw response capture and legacy synthesis are optional deployment choices.

Trigger retryable shadow processing when verified evidence changes, limited to the affected scope. Try three independent work items as a starting threshold for inferred patterns. Retries and summaries of one work item count once. Agents can draft observations and claims. The host owns promotion. Explicit corrections can withdraw affected guidance immediately. Select a synthesis model after comparing grounded claims on chronological replay.

## Milestone 3 — AgentGate learned search and feedback (deferred)

Register `search_learned_knowledge(query)` in the shared native tool registry on one open-model runner. Bind the repository, task type, and caller at dispatch. Expose the tool only with resolved scope. Start with this description:

> Search prior lessons for the current repository and task. Use this when choosing verification steps, diagnosing a recurring failure, or checking an unclear repository convention. Include the component, symptom, or decision.

Start with scoped lexical relevance. Return a few claims with a trigger, action, short rationale, and revision ID, or an empty result. The model decides whether to search. Test a targeted nudge before the relevant decision only when replay shows missed lookups. Test semantic lookup separately.

Record which revisions the agent saw, which checks it performed, and what verified outcomes or user corrections established. Retrieval counts as exposure. A recorded action can establish adoption. Verified evidence can justify revising the claim. Keep model-facing memory mutation outside the pilot.

Bound how long full tool results are replayed. Preserve valid assistant/tool message pairs when pruning. Test that withdrawn or out-of-scope claim text stops replaying after a scope change or correction.

## Milestone 4 — Episodic recall and summary recovery (part delivered, remainder deferred)

**Delivered** — [`continuity-slice-spec.md`](continuity-slice-spec.md) is the design of record:

* **Legacy compaction persistence** (#51). Removing the obsolete `checkpoint()`
  call restored summary writes on DeepInfra, Fireworks, and Local. Tests verified
  that compaction kept the summary in the transcript and persisted it in AgentDB.
  Under CLM M1 (#56), DeepInfra’s normal budgeted path projects a bounded request
  from an append-only transcript and skips the legacy compaction callback.
* **Summary exclusion from generic recall** (#51) on all four runners.
* **Retained-handoff deduplication** (#52). The resume digest avoids replaying
  a legacy handoff that is already in the transcript.
* **Episodic-recall audit** (#53, pre-CLM baseline). Response capture was disabled
  in the audited deployment. The capture-enabled fixture showed duplication,
  but AgentDB 0.10.0 response records carry no stable link to their transcript
  entries. Any future audit must measure coverage in the actual provider request
  after projection.

**Still deferred**, each with its reopening condition in the continuity slice:

* **Recovering a missing handoff for the same logical session** — needs a trusted
  logical-session identity from host state. Similar wording is insufficient; a thread id
  is an address, not a session.
* **Bounded handoff when state is missing** (criterion 2).
* **Further replay reduction** (criterion 4).
* **`recall_session`** — no evidence yet that older detail is needed beyond the handoff.
* **Automated learning** (Milestones 1–3 above).

**What the deferred work needs, before it is picked up.**

Handoff *recovery* turns on one missing piece: a trusted logical-session identity, written
when state was persisted and matched exactly on resume. Without it a lookup can only
compare wording, and two sessions can produce summaries that read alike while describing
different work. A thread id cannot serve — it is a conversation address, permanent on
Telegram and WhatsApp, so one address routinely hosts many logical sessions.

`recall_session` stays unjustified: neither the episodic-recall audit nor the resume
fixtures produced evidence that older detail is needed beyond the handoff. It should be
specified only against such evidence, with duplicate-episode, intact-history,
missing-history, unrelated-summary and reused-thread-id cases, plus a rollback flag and
separate verification of Claude's tool and native resume behaviour.

## Neutral asset API — prerequisite for adoption

AgentDB is developing a neutral, mechanism-only asset API as `db.assets` on the
**candidate branch `feat/neutral-asset-api`**: `put`, `get`, `find`, `relate`,
`related`, `expire`, `rank_by`. It adds no schema and delegates to the same store
and permission router the richer client uses. This is a *candidate*, not a released
version: AgentGate's declared dependency (AgentDB 0.10.0 and later) does not contain
it.

**The governing principle is unchanged: AgentDB authorizes reads, and AgentGate
chooses what authorized context reaches the model.** The neutral API supplies the
mechanism; it must not become a path around access control.

**Prerequisite — read authorization across the asset read methods (agentdb PR #25).**
PR #25 targets the candidate branch, not `main` and not a released version. The
reviewed revision had two gaps:

* `find()` filtered by author and never applied the read policy, so under a
  deny-by-default policy an agent could write a record it was forbidden to read and
  read it back through `find()`, while `get()` denied the same key;
* `get()`, `find()` and `related()` disagreed about relation endpoints, and the
  endpoint check consulted the key policy rather than the record-level rule, so a
  derived canonical with an unreadable source could still leak through a relation.

PR #25 applies the full record-level read rule to every endpoint, before any result
limit, and leaves `select_unique()` unchanged.

**AgentGate adoption requires the corrected API in the version AgentGate actually
uses.** Merging #25 into the candidate branch is necessary but not sufficient: the fix
must reach the artifact AgentGate installs — a released AgentDB version (or an
explicitly pinned commit) whose `db.assets` carries the corrected read path. A
candidate-branch merge alone changes nothing for AgentGate, which resolves AgentDB
through its dependency declaration.

Until that condition is met, `db.assets.find()` is not a safe read path for a
policy-scoped deployment and AgentGate must not use it to assemble authorized context.
Even then, adoption is a separate decision that needs a consumer from the milestone
work below.

**Known limit carried forward.** `find()`'s `agent_id` is both the caller identity and
the author filter, so a permitted caller cannot *list* another author's records though
it can `get()` them by key. This is deferred until a consumer needs cross-author
listing; it would then need a distinct caller-identity argument — an API change, not
a documentation fix.

## AgentGate decision record

| Decision | Direction |
|---|---|
| DEC-507 · Taxonomy | Use a predefined host taxonomy. Prefer explicit workflow or issue labels. Let the classifier abstain. Re-evaluate on intent changes. |
| DEC-508 · Repository and first turn | Resolve identity from current work-item evidence. Skip learned reads and scoped evidence writes while unresolved. A mature repository can expose search on turn one when scope is known. Rebind on repo switches. |
| DEC-509 · Promotion | Use evidence-triggered shadow replay. Three independent work items is a trial threshold. Choose the synthesis model using replay quality and cost. |
| DEC-510 · Relevance and cost | Compare no learned context, tool-only, tool plus targeted nudge, and direct guidance. Measure correct checks and diagnoses, missed or irrelevant calls, total tokens including schemas and replies, and latency. Preserve the generic composite-score default. |
| Transfer | Keep V1 repository-local. Later require explicit, revocable user approval for the claim revision, destination repository, and task type. |
