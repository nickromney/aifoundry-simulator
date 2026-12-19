#!/usr/bin/env python
"""Per-workload hotspot tables from the profiles benchmark_requests.py --profile-dir writes.

    benchmark_requests.py --app-root TREE --profile-dir PROF_DIR --out BENCH_JSON
    benchmark_hotspots.py PROF_DIR BENCH_JSON TREE > hotspots.md

cProfile inflates call-heavy code several times over, so use the tables to choose where to look and
benchmark_compare.py to decide what a change is worth.
"""

from __future__ import annotations

import argparse
import json
import pstats
from pathlib import Path
from typing import Any

TOP = 8
HARNESS = ("scripts/asgi_driver.py", "scripts/benchmark_requests.py")
INTRODUCTION = """# Per-workload hotspots (cProfile, inflated for call-heavy code)

Each table: function, class (app = app/*, framework = site-packages, stdlib, builtin), `file:line`, share of
profiled time (self or cumulative time over the sum of all self time), calls per request. Cumulative tables omit
the fixed outer chain (Starlette's application, middleware, routing and exception wrappers and the two app
middlewares in `app/main.py`), whose cumulative share is about 100% for every request. Self-time tables omit only
the profiler's own `disable()`. The harness's own frames (the ASGI driver) are left out of the tables and the
totals.
"""


def classify(path: str, app_root: Path) -> str:
    if path.startswith(str(app_root / "app")):
        return "app"
    if "site-packages" in path:
        return "framework"
    if path in ("~", "") or path.startswith("<"):
        return "builtin"
    return "stdlib"


def in_outer_chain(path: str, function: str) -> bool:
    """The call chain every request passes through: its cumulative share is about the total, so it says nothing."""
    wrappers = ("applications.py", "middleware/", "_exception_handler.py", "routing.py")
    if "starlette/" in path and any(part in path for part in wrappers):
        return True
    return path.endswith("app/main.py") and function in ("__call__", "send_with_id")


def short(path: str, line: int, app_root: Path) -> str:
    if "site-packages/" in path:  # first: a tree's own .venv is under the tree
        path = path.split("site-packages/")[1]
    elif path.startswith(str(app_root)):
        path = path[len(str(app_root)) + 1 :]
    elif "/lib/python3." in path:
        path = "stdlib:" + path.split("/lib/python3.")[1].partition("/")[2]
    return f"{path}:{line}"


def tables(profile: Path, bench: dict[str, Any], app_root: Path) -> list[str]:
    name = profile.stem
    measured = bench.get(name, {})
    calls = measured.get("profiled_calls")
    if not calls:
        return [f"\n## {name}\n", "No profiled calls recorded for this workload in the benchmark result.\n"]
    stats: Any = pstats.Stats(str(profile))
    rows = []
    for (path, line, function), (_, call_count, self_time, cumulative_time, _) in stats.stats.items():
        if path.endswith(HARNESS) or "_lsprof" in function:
            continue  # harness frames and the profiler's own disable() call
        rows.append((path, line, function, call_count, self_time, cumulative_time))
    total = sum(row[4] for row in rows)
    per_request = total / calls * 1e6
    p50 = measured.get("p50_ms", float("nan"))
    out = [
        f"\n## {name}\n",
        f"unprofiled p50 {p50:.3f} ms; profiled {per_request:.0f} µs/request over {calls} calls "
        f"({per_request / 1000 / max(p50, 1e-9):.1f}x inflation); "
        f"{sum(row[3] for row in rows) / calls:.0f} function calls/request.\n",
    ]
    for title, column in (("Top by self time", 4), ("Top by cumulative time", 5)):
        out += [f"**{title}**\n", "| function | class | location | share | calls/req |", "|---|---|---|---:|---:|"]
        shown = 0
        for row in sorted(rows, key=lambda row: -row[column]):
            path, line, function, call_count = row[:4]
            if column == 5 and (function == "<module>" or in_outer_chain(path, function)):
                continue
            out.append(
                f"| `{function}` | {classify(path, app_root)} | `{short(path, line, app_root)}` "
                f"| {row[column] / total * 100:.1f}% | {call_count / calls:.1f} |"
            )
            shown += 1
            if shown >= TOP:
                break
        out.append("")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("profiles", type=Path, help="the directory given to benchmark_requests.py --profile-dir")
    parser.add_argument("result", type=Path, help="the JSON that the same run wrote with --out")
    parser.add_argument("app_root", type=Path, help="the tree that was profiled")
    args = parser.parse_args()
    bench = json.loads(args.result.read_text())["workloads"]
    app_root = args.app_root.resolve()
    out = [INTRODUCTION]
    for profile in sorted(args.profiles.glob("*.prof")):
        out += tables(profile, bench, app_root)
    print("\n".join(out))


if __name__ == "__main__":
    main()
