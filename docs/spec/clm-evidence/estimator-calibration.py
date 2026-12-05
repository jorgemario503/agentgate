"""Calibration evidence for the Q-1 decision (offline, no API calls).

Companion to /tmp/clmsec/probe_estimator.py and probe_calibrate.py. Records the
numbers cited in the decision-resolution report so they are reproducible rather
than asserted.

Run:  .venv/bin/python docs/spec/clm-evidence/estimator-calibration.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

TOKEN_RE = re.compile(r"\w+|[^\w\s]")


def piece_count(text: str) -> int:
    """Word/punctuation piece count: the conservative reference."""
    if not text:
        return 0
    return sum(1 if len(p) <= 8 else (len(p) + 7) // 8 for p in TOKEN_RE.findall(text))


def main() -> int:
    hist_path = REPO / "agent-sessions/slack/deepinfra_history/1795282796.617009.json"
    if not hist_path.exists():
        print(f"reference transcript absent: {hist_path}")
        print("(this is a local evidence script; it is skipped in CI)")
        return 0

    hist = json.loads(hist_path.read_text())
    bash_args = "\n".join(
        tc["function"]["arguments"]
        for m in hist for tc in (m.get("tool_calls") or [])
        if tc["function"]["name"] == "Bash"
    )
    tool_out = "\n".join(m.get("content") or "" for m in hist if m.get("role") == "tool")

    fixtures = {
        "minified JSON": json.dumps({"a": list(range(2000))}, separators=(",", ":")),
        "bash args (JSON+code)": bash_args[:500_000],
        "indented Python": ('    def f(x):\n        return {"k": x}\n' * 3000),
        "tool output": tool_out[:500_000],
        "english prose": " ".join(["the quick brown fox"] * 5000),
    }

    divisors = (3.5, 2.8, 2.5, 2.2, 2.0)
    print(f"{'fixture':24} {'ref':>8}  " + "  ".join(f"/{d:<4}" for d in divisors))
    print("-" * 80)
    worst = {d: 99.0 for d in divisors}
    for name, text in fixtures.items():
        ref = piece_count(text)
        row = []
        for d in divisors:
            ratio = (len(text) / d) / ref if ref else 0.0
            worst[d] = min(worst[d], ratio)
            row.append(f"{ratio:5.2f} ")
        print(f"{name:24} {ref:>8,}  " + "  ".join(row))

    print()
    print("worst case across fixtures (>= 1.00 means never under-estimates):")
    for d in divisors:
        print(f"  /{d}: {worst[d]:5.2f}  {'SAFE' if worst[d] >= 1.0 else 'UNSAFE'}")

    print()
    print("Conclusion: a single chars/N divisor cannot be safe for every shape")
    print("without large waste on prose. The guard therefore takes the MAX of a")
    print("chars divisor and a piece-approximation, then applies a margin.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
