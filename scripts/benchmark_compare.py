#!/usr/bin/env python
"""Compare two source trees, workload by workload, in pairs of fresh processes.

    benchmark_compare.py --base TREE_A --cand TREE_B [--only a,b] [--pairs 9] [--n N] [--keep DIR]

Each pair runs benchmark_requests.py once per tree, each in its own process, and the tree that goes first
alternates. A workload is flagged only when its median ratio moves by more than ``--flag`` percent and at least
seven pairs in ten agree, because the same code compared with itself moves by several percent on a busy machine.
``make benchmark-compare BASE_REF=<ref>`` compares a commit with the working tree.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

BENCHMARK = Path(__file__).resolve().with_name("benchmark_requests.py")


def run(tree: str, only: str | None, calls: int | None, out: Path) -> dict[str, dict[str, float]]:
    command = [sys.executable, str(BENCHMARK), "--app-root", tree, "--out", str(out)]
    if only:
        command += ["--only", only]
    if calls:
        command += ["--n", str(calls)]
    subprocess.run(command, check=True, stderr=subprocess.DEVNULL)
    return json.loads(out.read_text())["workloads"]


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base", required=True, help="the tree to compare against")
    parser.add_argument("--cand", required=True, help="the tree with the change")
    parser.add_argument("--only", help="comma-separated workload names, or parts of names")
    parser.add_argument("--pairs", type=int, default=9)
    parser.add_argument("--n", type=int, help="cap the timed calls per workload")
    parser.add_argument("--keep", help="directory for each run's raw result (default: a new temporary one)")
    parser.add_argument("--flag", type=float, default=3.0, help="percent of difference that is flagged")
    args = parser.parse_args()
    kept = Path(args.keep or tempfile.mkdtemp(prefix="foundry-compare-")).resolve()
    kept.mkdir(parents=True, exist_ok=True)
    print(f"# compare base={args.base} cand={args.cand} pairs={args.pairs}")
    print("# load average at start: " + ", ".join(f"{load:.1f}" for load in os.getloadavg()))
    base: list[dict[str, dict[str, float]]] = []
    cand: list[dict[str, dict[str, float]]] = []
    for pair in range(args.pairs):
        order = [("base", args.base), ("cand", args.cand)]
        if pair % 2:
            order.reverse()
        got = {label: run(tree, args.only, args.n, kept / f"{label}-{pair}.json") for label, tree in order}
        base.append(got["base"])
        cand.append(got["cand"])
        print(f"# pair {pair + 1}/{args.pairs} done ({order[0][0]} first)", file=sys.stderr, flush=True)
    names = [name for name in base[0] if all("p50_ms" in result.get(name, {}) for result in base + cand)]
    print(
        f"\n{'workload':32s} {'base p50':>9s} {'cand p50':>9s} {'p50 ratio':>10s} {'cpu ratio':>10s} "
        f"{'wins':>5s} {'best-blk':>9s} {'ratio min..max':>16s}  flag"
    )
    medians = []
    for name in names:
        before = [result[name] for result in base]
        after = [result[name] for result in cand]
        pairs = list(zip(before, after, strict=True))
        ratios = [new["p50_ms"] / old["p50_ms"] for old, new in pairs]
        best_block = [new["p50_bestblock_ms"] / old["p50_bestblock_ms"] for old, new in pairs]
        cpu = [new["cpu_ms_op"] / old["cpu_ms_op"] for old, new in pairs]
        wins = sum(1 for ratio in ratios if ratio < 1)
        losses = sum(1 for ratio in ratios if ratio > 1)
        median = statistics.median(ratios)
        medians.append(median)
        flag = ""
        if median > 1 + args.flag / 100 and losses >= 0.7 * len(ratios):
            flag = "SLOWER"
        elif median < 1 - args.flag / 100 and wins >= 0.7 * len(ratios):
            flag = "faster"
        print(
            f"{name:32s} {statistics.median(row['p50_ms'] for row in before):9.3f} "
            f"{statistics.median(row['p50_ms'] for row in after):9.3f} {median:10.3f} "
            f"{statistics.median(cpu):10.3f} {wins:2d}/{len(ratios):<2d} {statistics.median(best_block):9.3f} "
            f"{min(ratios):7.3f}..{max(ratios):<7.3f}  {flag}"
        )
    if medians:
        print(
            f"\n# median of per-workload median ratios: {statistics.median(medians):.3f}; "
            f"spread across workloads min {min(medians):.3f} max {max(medians):.3f}"
        )
    failed = sorted({name for result in base + cand for name, value in result.items() if "error" in value})
    if failed:
        print("# workloads with errors (excluded):", ", ".join(failed))
    print(f"# raw results kept in {kept}")


if __name__ == "__main__":
    main()
