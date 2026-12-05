"""Refresh the model context-window registry from the provider catalog.

The context-budget gate needs a per-model window. The provider publishes one at
``metadata.context_length``; this tool imports it into a reviewed Python module
so the gate never makes a network call.

Why a tool and not a live lookup
--------------------------------
The gate runs before every inference request. A network call there would add
latency and a failure mode to the hot path, and would make the enforced limit
unreviewable. The catalog is consulted deliberately here, and its output is a
generated file that goes through the same review as any other change.

What is imported, and what is not
---------------------------------
Only ``metadata.context_length`` — the window.

``metadata.max_tokens`` is **not** imported. In the live catalog it equals
``context_length`` in every entry that publishes both (114 of 114 verified), so
it is a duplicate of the window rather than an output cap. Importing it would
invite a caller to reserve the entire window for the completion.

Usage
-----
    python scripts/refresh_model_limits.py            # show the diff
    python scripts/refresh_model_limits.py --apply    # write the fragment
    python scripts/refresh_model_limits.py --offline FILE   # diff from a saved payload
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

CATALOG_ENDPOINTS: dict[str, str] = {
    "deepinfra": "https://api.deepinfra.com/v1/openai/models",
}

TARGET = _REPO_ROOT / "core" / "context" / "model_limits_generated.py"

#: Tags that mark a non-chat model. Such entries frequently publish no
#: ``context_length``; skipping them keeps the diff focused on models this
#: project can actually run a conversation against.
NON_CHAT_TAGS = frozenset({
    "embed", "rerank", "image-gen", "video-gen", "stt", "tts",
    "text-to-image", "text-to-video", "image-to-video", "upscale", "clip",
})


def fetch_catalog(provider: str, api_key: str) -> list[dict]:
    url = CATALOG_ENDPOINTS[provider]
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    return payload.get("data") or []


def entries_from(models: list[dict]) -> tuple[dict[str, int], list[str]]:
    """Return (id -> context_length, ids skipped for having no usable value)."""
    limits: dict[str, int] = {}
    skipped: list[str] = []
    for model in models:
        model_id = model.get("id")
        if not model_id:
            continue
        meta = model.get("metadata") or {}
        tags = {str(t).lower() for t in (meta.get("tags") or [])}
        if tags & NON_CHAT_TAGS:
            continue
        value = meta.get("context_length")
        if isinstance(value, (int, float)) and value > 0:
            limits[model_id] = int(value)
        else:
            skipped.append(model_id)
    return limits, sorted(skipped)


def current_limits() -> dict[str, int]:
    try:
        from core.context.model_limits_generated import DEEPINFRA_LIMITS
    except Exception:
        return {}
    return dict(DEEPINFRA_LIMITS)


def diff(old: dict[str, int], new: dict[str, int]):
    added = {k: new[k] for k in sorted(new.keys() - old.keys())}
    removed = {k: old[k] for k in sorted(old.keys() - new.keys())}
    changed = {
        k: (old[k], new[k])
        for k in sorted(old.keys() & new.keys())
        if old[k] != new[k]
    }
    return added, removed, changed


def render(limits: dict[str, int], *, generated_at: str) -> str:
    template = TARGET.read_text()
    header_marker = '#: ISO-8601 UTC timestamp of the import, or "" when never refreshed.'
    lines = template.splitlines()
    out: list[str] = []
    for line in lines:
        if line.startswith('GENERATED_AT = '):
            out.append(f'GENERATED_AT = "{generated_at}"')
        elif line.startswith("DEEPINFRA_LIMITS: dict[str, int] = "):
            out.append("DEEPINFRA_LIMITS: dict[str, int] = {")
            for model_id in sorted(limits):
                out.append(f'    {model_id!r}: {limits[model_id]},')
            out.append("}")
        else:
            out.append(line)
    assert header_marker in template
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the fragment")
    parser.add_argument("--offline", metavar="FILE",
                        help="read a saved catalog payload instead of fetching")
    parser.add_argument("--provider", default="deepinfra")
    parser.add_argument("--show-skipped", action="store_true",
                        help="list chat-like models with no context_length")
    args = parser.parse_args(argv)

    if args.offline:
        models = json.loads(Path(args.offline).read_text())
        if isinstance(models, dict):
            models = models.get("data") or []
    else:
        from core.providers import settings_for
        api_key = settings_for(args.provider).api_key or ""
        if not api_key:
            print(f"no API key configured for {args.provider}; use --offline")
            return 2
        models = fetch_catalog(args.provider, api_key)

    new, skipped = entries_from(models)
    old = current_limits()
    added, removed, changed = diff(old, new)

    print(f"catalog entries: {len(models)}")
    print(f"imported limits: {len(new)}")
    print(f"added: {len(added)}  removed: {len(removed)}  changed: {len(changed)}")

    for model_id, value in added.items():
        print(f"  + {model_id}: {value:,}")
    for model_id, value in removed.items():
        print(f"  - {model_id}: {value:,}")
    for model_id, (before, after) in changed.items():
        print(f"  ~ {model_id}: {before:,} -> {after:,}")

    if args.show_skipped and skipped:
        print("\nchat-like models with no context_length (will not resolve):")
        for model_id in skipped:
            print("   ", model_id)

    if args.apply:
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        TARGET.write_text(render(new, generated_at=stamp))
        print(f"\nwrote {TARGET.relative_to(_REPO_ROOT)} ({len(new)} entries)")
    else:
        print("\n(dry run; pass --apply to write)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
