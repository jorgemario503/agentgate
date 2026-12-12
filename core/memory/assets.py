"""Write and discover parent assets through AgentDB's neutral API.

Why not ``AgentDB.write`` directly
---------------------------------
``db.assets.put`` delegates to ``AgentDB.write``, so authorization, provenance,
versioning and the write audit trail behave exactly as they always have. What
it *does not* do is decide anything on the caller's behalf — SPEC-007 DEC-903
removed automatic scoring, reinforcement, decay, conflict interpretation and
consolidation from the default execution path.

What ``put`` actually invokes (verified, SPEC-007 Q-03)
------------------------------------------------------
Reading ``AgentDB.write`` at agentdatabase 0.10.0 (``4faba34``):

* authorization via the permission router — **kept** (DEC-902);
* ``_derive_trust_level`` — **kept**, purely a function of ``origin``;
* conflict detection — **still runs**: ``ConflictDetector.check`` fires when a
  live record already exists under the same key, ``store_conflict`` and a
  ``conflict_detected`` audit row follow. On the neutral asset path this is
  harmless rather than absent: every write carries ``origin=agent_inferred``,
  so the only rule that can match is *same origin → ``temporal``*, and a
  ``temporal`` row is a note that a rewrite happened, not an interpretation of
  meaning. Semantic conflict detection additionally requires an embedding
  provider, which this path never configures;
* embedding + ``check_semantic_batch`` — guarded by
  ``self._embedding_provider is not None``; a store handed to this module
  without ``embeddings.enabled`` never reaches it;
* ``audit_log.append(EVENT_MEMORY_WRITE, …)`` — **kept** (provenance).

No scoring, no reinforcement, no decay and no consolidation happens on this
path — ``put`` calls ``write`` only. ``reinforce`` lives on the lifecycle
manager and is reachable only from ``retrieve``; neither is called here.
The test-side `probe_neutral_write` asserts this instead of trusting it.
"""
from __future__ import annotations

from typing import Any, Optional

from core.memory import (
    MAX_ACTION_CHARS,
    MAX_TRIGGER_CHARS,
    PRODUCER,
    EvidenceError,
    ParentAsset,
    knowledge_repository_prefix,
)

_MAX_DISCOVERED_ASSETS = 5


class AssetWriteError(RuntimeError):
    """Raised when a parent asset could not be written. Never fatal to a turn."""


def discover_parent_assets(
    db: Any, *, agent_id: str, binding: tuple[str, str],
) -> list[str]:
    """Return bounded trigger/action text for a verified repository and task."""
    repository_id, task_type = binding
    if not agent_id or not repository_id.strip() or not task_type.strip():
        return []

    matches: list[str] = []
    for record in db.assets.find(
        prefix=knowledge_repository_prefix(repository_id),
        agent_id=agent_id,
        include_expired=False,
    ):
        value = record.value
        if not isinstance(value, dict) or value.get("producer") != PRODUCER:
            continue
        scope = value.get("scope")
        if (
            not isinstance(scope, dict)
            or scope.get("repository_id") != repository_id
            or scope.get("task_type") != task_type
            or record.metadata.get("repository_id") != repository_id
            or not value.get("evidence")
        ):
            continue
        trigger, action = value.get("trigger"), value.get("action")
        if (
            not isinstance(trigger, str) or not 0 < len(trigger.strip()) <= MAX_TRIGGER_CHARS
            or not isinstance(action, str) or not 0 < len(action.strip()) <= MAX_ACTION_CHARS
        ):
            continue
        matches.append(f"- When {' '.join(trigger.split())}: {' '.join(action.split())}")
        if len(matches) == _MAX_DISCOVERED_ASSETS:
            break
    return matches


def put_parent_asset(
    db: Any,
    asset: ParentAsset,
    *,
    agent_id: str,
    session_id: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Any:
    """Store ``asset`` as a discoverable record. Returns the stored view.

    ``db`` is an ``agentdb.AgentDB`` instance. The call is synchronous, matching
    the store, and must be made off the event loop by the caller.

    Evidence completeness is enforced upstream — :class:`ParentAsset` cannot be
    constructed without a reference — and re-checked here so a hand-built
    object cannot bypass it (AC-01).
    """
    if not asset.evidence:
        raise EvidenceError("refusing to store a parent asset with no evidence")
    value = asset.value()
    body = dict(metadata or {})
    repo = value["scope"].get("repository_id") or None
    task = value["scope"].get("task_type") or None
    try:
        return db.assets.put(
            asset.key(),
            value,
            agent_id=agent_id,
            type=asset.kind,
            session_id=session_id,
            metadata={
                "repository_id": repo,
                "task_type": task,
                **{k: v for k, v in body.items() if k in
                   ("environment", "workspace_id", "observed_at")},
            },
            replace=True,
        )
    except Exception as exc:  # pragma: no cover - defensive
        raise AssetWriteError(f"failed to store parent asset {asset.key()}: {exc}") from exc
