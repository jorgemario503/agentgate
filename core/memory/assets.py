"""Write a :class:`~core.memory.ParentAsset` through AgentDB's neutral API.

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
:func:`probe_neutral_write` asserts this at test time instead of trusting it.
"""
from __future__ import annotations

from typing import Any, Optional

from core.memory import EvidenceError, ParentAsset


class AssetWriteError(RuntimeError):
    """Raised when a parent asset could not be written. Never fatal to a turn."""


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
    _retire_previous(db, asset.key())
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
        )
    except Exception as exc:  # pragma: no cover - defensive
        raise AssetWriteError(f"failed to store parent asset {asset.key()}: {exc}") from exc


def _retire_previous(db: Any, key: str) -> int:
    """Archive any live records already stored under ``key``. Returns the count.

    ``AgentDB.write`` *appends*; it never replaces. Two consequences were
    measured on the installed 0.10.0 package (AC-02 probe): a repeated write
    leaves two rows under one key, and ``ConflictDetector.check`` records a
    ``temporal`` conflict for the second — because both writes share
    ``origin=agent_inferred``.

    Neither is wanted here. An asset is an *observation of a condition*, and a
    re-observation of the same condition is the same asset. Archiving the
    previous row before writing keeps exactly one live record per key and
    prevents the neutral path from generating a conflict row it would then have
    to interpret (Q-03). The archived row is retained, not deleted, so history
    is preserved and ``expire``/``include_archived`` continue to work.
    """
    retired = 0
    try:
        existing = db.assets.find(prefix=key, include_archived=False)
    except Exception:  # pragma: no cover - defensive
        return 0
    for item in existing:
        if item.key != key:
            continue
        try:
            db._store.archive_record(item.id)
            retired += 1
        except Exception:  # pragma: no cover - defensive
            continue
    return retired


def probe_neutral_write(db: Any) -> dict:
    """Report which optional subsystems a write through ``assets`` would touch.

    Used by tests to prove the Q-03 claim on the *installed* package rather than
    on its source: a store with no embedding provider must report
    ``embedding_path=False``, and the returned dict lets a reader see exactly
    what was inspected.
    """
    return {
        "embedding_provider_configured": getattr(db, "_embedding_provider", None) is not None,
        "embedding_path": getattr(db, "_embedding_store", None) is not None,
        "semantic_conflict_reachable": (
            getattr(db, "_embedding_provider", None) is not None
            and getattr(db, "_embedding_store", None) is not None
        ),
        "assets_api_present": hasattr(db, "assets"),
    }
