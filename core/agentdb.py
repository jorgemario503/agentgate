"""Thin delegation for the AgentDB surfaces shared by every runner.

This module deliberately knows NOTHING about providers, capabilities or
governance policy:

* which capability profile a runtime uses is chosen in the runner
  (``SERVERLESS_CAPABILITIES`` / ``LOCAL_CAPABILITIES`` / ``CLAUDE_CAPABILITIES``,
  all defined by agentdb), and
* governance defaults and write scopes live in agentdb's ``memory.yaml`` and in
  ``permissions.yaml``.

Runners own the middleware. This module initializes it and shares the work
context, lifecycle configuration, and query calls used by the runners.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.memory.observe import CaptureBuffer


class AgentDBInitError(RuntimeError):
    """Raised when AgentDB is enabled but cannot be initialized.

    AgentDB is enabled by default; this is a hard, actionable startup failure
    (decision: fail loudly, not silently run without memory).
    """


def init_agentdb_for(runner: Any, platform: Any, *, config: Any) -> None:
    """Build AgentDB, wire it into `runner`, and run one lifecycle sweep.

    Shared by every bot so the construction and hard-fail policy live in one
    place instead of being triplicated. Raises :class:`AgentDBInitError` with a
    clear remedy when the package or permissions file is missing or the
    workspace cannot be initialized. Skips startup when memory is disabled.
    """
    storage = getattr(platform, "storage", None)
    enabled = storage.agentdb_enabled if storage is not None else getattr(config, "AGENTDB_ENABLED", False)
    if not enabled:
        return
    memory_dir = storage.agentdb_dir if storage is not None else config.AGENTDB_MEMORY_DIR

    try:
        from agentdb import AgentDB
    except ImportError as e:  # package not installed
        raise AgentDBInitError(
            "AgentDB is enabled but the 'agentdb' package is not installed. "
            "Install it with: pip install 'agentdatabase>=0.11.0' "
            "or set AGENTDB_ENABLED=false to run without governed memory."
        ) from e

    perms = Path(config.AGENTDB_PERMISSIONS_PATH)
    if not perms.exists():
        raise AgentDBInitError(
            f"AgentDB permissions file not found: {perms}. "
            "Create it (see permissions.yaml) or set AGENTDB_PERMISSIONS_PATH. "
            "Set AGENTDB_ENABLED=false to run without governed memory."
        )

    try:
        db = AgentDB(
            memory_dir=memory_dir,
            permissions_path=perms,
        )
    except Exception as e:  # bad config, unwritable dir, corrupt store, ...
        raise AgentDBInitError(
            f"AgentDB failed to initialize at {str(memory_dir)!r}: {e}. "
            "Check AGENTDB_MEMORY_DIR permissions, or set AGENTDB_ENABLED=false."
        ) from e

    runner.init_agentdb(db, platform=platform)
    db.lifecycle.run_sweep()


def build_consolidation_llm_fn(provider: str) -> Any:
    """Resolve AgentGate config and hand it to agentdb's ``build_llm_fn``.

    AgentGate owns only its own configuration here: the on/off flag and the
    consolidation model/params (resolved from ``core.providers``). All the
    client construction and ``llm_fn`` wrapping lives in the agentdb package
    (``agentdb.providers.consolidation.build_llm_fn``) — AgentGate does not
    import ``openai`` or wrap any callable itself.

    Returns ``None`` unless all of these conditions hold:
    * ``AGENTDB_CONSOLIDATION_ENABLED`` is on,
    * a consolidation model is configured for the provider
      (``{PREFIX}_CONSOLIDATION_MODEL`` or a global ``CONSOLIDATION_MODEL``), and
    * the installed agentdb exposes ``build_llm_fn`` (import succeeds).

    Returning ``None`` leaves session-close synthesis disabled. AgentDB controls
    its automatic consolidation separately. The package handles model-call
    errors and falls back to the top source value.
    """
    try:
        import core.config as _cfg

        if not getattr(_cfg, "AGENTDB_CONSOLIDATION_ENABLED", False):
            return None

        from core.providers import settings_for

        settings = settings_for(provider)
        model = settings.consolidation_model
        if not model:
            return None

        # The high-level helper (client construction + wrapping) lives in agentdb.
        from agentdb.providers.consolidation import build_llm_fn

        return build_llm_fn(
            model=model,
            base_url=settings.base_url,
            api_key=settings.api_key or None,
            max_tokens=settings.consolidation_max_tokens,
            temperature=settings.consolidation_temperature,
        )
    except Exception:
        return None


def prune_session_directories(middleware: Any, session_id: str) -> int:
    """Drop dead entries from the session's directory list; return how many.

    The directory list is re-injected into the model's context every turn, and
    agentdb keeps it until the 200-entry cap evicts it by age. A long session
    therefore accumulates paths for scratch directories that were deleted —
    each of which costs the model a line of context and a moment of "is that
    supposed to still be there?".

    agentdb owns the block's rendering, so the honest place to fix the *read*
    side is to trim the state we hand it. Entries are re-checked with
    ``os.path.isdir`` immediately before injection. Non-elevated records only:
    an elevated record is a deliberate, persisted grant and is never dropped
    because the directory happens to be absent right now.

    Never raises; on any unexpected shape it leaves the state untouched.
    """
    try:
        from core.context.dir_evidence import prune_existing_dirs

        records = getattr(middleware, "_session_dir_state", {}).get(session_id)
        if not records:
            return 0
        kept = []
        dropped = 0
        for record in records:
            path = getattr(record, "path", None)
            if getattr(record, "elevated", False):
                kept.append(record)
                continue
            if path and prune_existing_dirs([path]):
                kept.append(record)
            else:
                dropped += 1
        if dropped:
            middleware._session_dir_state[session_id] = kept
        return dropped
    except Exception:
        return 0


def record_tool_work_context(
    middleware: Any, session_id: str, turn_num: int, capture: CaptureBuffer | None,
) -> None:
    """Feed AgentDB's existing session summary from successful file tools."""
    from core.context.dir_evidence import MAX_DIRS, prune_existing_dirs

    files = capture.file_activity() if capture is not None else {}
    reads = files.get("read", [])
    writes = list(dict.fromkeys(
        [entry["path"] for entry in files.get("written", [])] + files.get("edited", [])
    ))
    directories = dict.fromkeys(os.path.dirname(os.path.normpath(path)) for path in reads + writes)
    middleware.report_directories(session_id, prune_existing_dirs(directories)[:MAX_DIRS])
    middleware.record_turn_context(
        session_id=session_id, turn_num=turn_num,
        files_read=reads, files_written=writes, key_fact="",
    )


class AgentDBSurface:
    """Forwards the shared AgentDB query calls to a middleware instance."""

    __slots__ = ("_middleware",)

    def __init__(self, middleware: Any = None) -> None:
        self._middleware = middleware

    # -- wiring ---------------------------------------------------------
    def bind(self, middleware: Any) -> None:
        self._middleware = middleware

    @property
    def middleware(self) -> Any:
        return self._middleware

    def _require(self) -> Any:
        if self._middleware is None:
            raise RuntimeError("AgentDB not initialized — call init_agentdb first")
        return self._middleware

    # -- shared surfaces ------------------------------------------------
    def list_pending_conflicts(self) -> list:
        return self._require().pending_conflicts()
