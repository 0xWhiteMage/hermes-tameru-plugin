#!/usr/bin/env python3
"""Summarise a ``v2_shadow_log``: ``python scripts/v2_shadow_report.py LOG [LOG ...]``.

Tokens are the engine's estimate. ``cost`` charges the part a prompt cache could reuse at a tenth of the price and
everything else in full, which assumes every reusable token is a cache hit. Neither says whether answers stay as good.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

SCHEMA = "tameru.hermes-v2-shadow/1"
VIEWS = ("full", "sent", "v2")
CACHED_PRICE = 0.1


def summarise(rows: list[dict]) -> dict:
    out: dict = {"requests": len(rows)}
    for view in VIEWS:
        tokens = sum(r[f"{view}_tokens"] for r in rows)
        out[f"{view}_tokens"] = tokens
        out[f"{view}_cost"] = round(tokens - (1 - CACHED_PRICE) * sum(r[f"{view}_reused"] for r in rows))
    return out


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    rows, bad, events = [], 0, defaultdict(int)
    for name in argv:
        for line in Path(name).read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                if row["schema"] != SCHEMA:
                    raise ValueError
                events[row["event"]] += 1
                if row["event"] == "request":
                    rows.append(row)
            except (ValueError, KeyError, TypeError):
                bad += 1
    sessions = defaultdict(list)
    for row in rows:
        sessions[row["session"]].append(row)
    print(f"{'session':18}{'requests':>9}" + "".join(f"{v + ' tokens':>14}{v + ' cost':>14}" for v in VIEWS))
    for name, mine in [*sorted(sessions.items()), ("all", rows)]:
        s = summarise(mine)
        print(f"{name:18}{s['requests']:>9}" + "".join(f"{s[v + '_tokens']:>14,}{s[v + '_cost']:>14,}" for v in VIEWS))
    decisions = defaultdict(int)
    for row in rows:
        decisions[row["decision"]] += 1
    print("decisions:", dict(sorted(decisions.items())))
    print("result sightings not usable:", {k: sum(r[k] for r in rows) for k in ("unseen_whole", "too_long", "refused", "waiting")},
          "unpriced parts:", sum(r["unpriced_parts"] for r in rows))
    print("observations dropped:", max((r["dropped"] for r in rows), default=0),
          "errors:", max((r["errors"] for r in rows), default=0),
          "unavailable:", events["unavailable"], "unreadable lines:", bad)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
