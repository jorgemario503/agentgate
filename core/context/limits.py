"""Resolve a model's context limit, or fail loudly.

Before this module the DeepInfra runner took its window from a provider-wide
setting that defaulted to ``None``, and **every context guard was gated on that
value**. A blank configuration therefore disabled trimming and compaction
silently, with no error and no log line, and the transcript grew without bound
until the provider rejected a request. That is the defect this module closes.

The limit is resolved **per model**, through a fixed hierarchy:

  1. explicit per-provider configuration   ``DEEPINFRA_CONTEXT_WINDOW``
  2. explicit global configuration         ``CONTEXT_WINDOW``
  3. verified provider catalog metadata    ``metadata.context_length``
  4. maintained capability override        ``MANUAL_CONTEXT_LIMITS``
  5. failure                               ``ContextLimitUnresolved``

There is deliberately **no provider-wide default**. The catalog shows chat
models ranging from 32,768 to 1,048,576 tokens, so any single constant would be
32x too permissive for one model or 32x too strict for another.

The catalog is a *reviewed import* (``core/context/model_limits_generated.py``),
never a request-path network call. See ``scripts/refresh_model_limits.py``.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from core.context.model_limits_generated import DEEPINFRA_LIMITS


class LimitSource(Enum):
    """Where a resolved limit came from. Reported in telemetry."""

    PROVIDER_CONFIG = "provider_config"
    GLOBAL_CONFIG = "global_config"
    CATALOG = "catalog"
    MANUAL_OVERRIDE = "manual_override"


#: Hand-maintained corrections for models whose catalog entry is wrong or
#: missing. Empty by default: the catalog is the source of truth, and a guess
#: here would be exactly the "invented context window" the spec forbids.
MANUAL_CONTEXT_LIMITS: dict[str, int] = {}


class ContextLimitUnresolved(RuntimeError):
    """No trustworthy context limit could be established for a model.

    The message is actionable on purpose: it names the model, the layers that
    were tried, and the exact configuration line that fixes it. A silent
    fallback to "unlimited" is the failure mode this error exists to prevent.
    """

    def __init__(self, model: str, provider: str = "deepinfra") -> None:
        self.model = model
        self.provider = provider
        env_prefix = provider.upper()
        super().__init__(
            f"No context limit could be resolved for {provider} model "
            f"{model!r}.\n"
            f"Tried, in order:\n"
            f"  1. {env_prefix}_CONTEXT_WINDOW    (per-provider configuration)\n"
            f"  2. CONTEXT_WINDOW                 (global configuration)\n"
            f"  3. provider catalog metadata      (metadata.context_length; "
            f"model absent or field not published)\n"
            f"  4. maintained capability override (MANUAL_CONTEXT_LIMITS; no entry)\n"
            f"\n"
            f"Fix it by setting an explicit limit, for example:\n"
            f"    {env_prefix}_CONTEXT_WINDOW=131072\n"
            f"\n"
            f"AgentGate will not fall back to an unlimited window: an unresolved\n"
            f"limit would let the transcript grow without bound until the provider\n"
            f"rejects a request."
        )


@dataclass(frozen=True)
class ContextLimit:
    """A resolved context window and its provenance."""

    model: str
    tokens: int
    source: LimitSource
    #: The catalog's raw ``max_tokens`` field, when the limit came from the
    #: catalog. Recorded for diagnostics ONLY.
    #:
    #: Never use this as an output reservation. Across all 114 catalog entries
    #: that publish both fields, ``max_tokens == context_length``; it is a
    #: duplicate of the window, not a completion cap. Inferring an output limit
    #: from it would reserve the entire window for the reply.
    catalog_max_tokens: Optional[int] = None

    def __post_init__(self) -> None:
        if self.tokens <= 0:
            raise ValueError(f"context limit must be positive, got {self.tokens}")

    @property
    def describe(self) -> str:
        return f"{self.tokens:,} tokens ({self.source.value})"


def catalog_limits() -> dict[str, int]:
    """The imported catalog limits (model id -> context window).

    Catalog data only. There is deliberately no test-specific entry here: an
    unknown model must resolve to nothing so the resolver raises. Tests that
    need a window for a placeholder id configure one explicitly, which is also
    the path an operator would take.
    """
    return dict(DEEPINFRA_LIMITS)


def resolve_context_limit(
    model: str,
    *,
    provider_config: Optional[int] = None,
    global_config: Optional[int] = None,
    provider: str = "deepinfra",
    catalog: Optional[dict[str, int]] = None,
    manual: Optional[dict[str, int]] = None,
) -> ContextLimit:
    """Resolve a context limit for ``model``, or raise.

    Explicit configuration always wins over catalog metadata: an operator who
    sets ``DEEPINFRA_CONTEXT_WINDOW`` is correcting the catalog, not competing
    with it.

    Raises ``ContextLimitUnresolved`` when no layer produces a positive value.
    """
    model = (model or "").strip()

    if provider_config is not None and provider_config > 0:
        return ContextLimit(model, provider_config, LimitSource.PROVIDER_CONFIG)
    if global_config is not None and global_config > 0:
        return ContextLimit(model, global_config, LimitSource.GLOBAL_CONFIG)

    limits = catalog_limits() if catalog is None else dict(catalog)
    if model in limits and limits[model] > 0:
        return ContextLimit(model, limits[model], LimitSource.CATALOG)

    overrides = MANUAL_CONTEXT_LIMITS if manual is None else dict(manual)
    if model in overrides and overrides[model] > 0:
        return ContextLimit(model, overrides[model], LimitSource.MANUAL_OVERRIDE)

    raise ContextLimitUnresolved(model, provider)


def resolve_from_settings(model: str, settings=None, provider: str = "deepinfra") -> ContextLimit:
    """Resolve using a provider's resolved settings object.

    The source is derived from the settings' own provenance rather than from
    "which value happened to be non-empty": ``context_window`` is the *resolved*
    value of a four-layer cascade, so it is populated even when the operator set
    the global variable and never touched the provider-specific one. Passing it
    as ``provider_config`` unconditionally would report every global setting as
    a provider-level override.

    Kept separate from :func:`resolve_context_limit` so tests never need to
    touch the process environment.
    """
    if settings is None:
        from core.providers import settings_for

        settings = settings_for(provider)

    value = getattr(settings, "context_window", None)
    source = getattr(settings, "context_window_source", None)

    if value is not None and value > 0:
        # ``context_window_source`` is "provider" only when the per-provider
        # variable supplied it; every other origin is a lower layer of the
        # hierarchy and must be reported as such.
        if source == "provider":
            return resolve_context_limit(model, provider_config=value, provider=provider)
        return resolve_context_limit(model, global_config=value, provider=provider)

    return resolve_context_limit(model, provider=provider)
