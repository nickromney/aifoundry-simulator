"""Mutation-test the curated modules and report a score for each.

Coverage says a line ran. Mutation testing says whether the suite would notice
if that line changed: mutmut changes one thing in a module, runs the tests, and
a mutant the tests do not fail on has survived. A survivor is an assertion gap
on that exact line.

Each module is run on its own, with a time budget, and scored from
``mutmut results``. A module whose mutants could not all be given a verdict is
reported as NOT SCORED and fails the run: on macOS a share of mutmut's forked
children can die before reporting, and dropping those would turn a
half-measured module into a flattering score.

    uv run --extra dev --extra mutation python scripts/mutation_test.py            # the curated list, fail on survivors
    uv run --extra dev --extra mutation python scripts/mutation_test.py --no-fail  # measure a baseline
    uv run --extra dev --extra mutation python scripts/mutation_test.py --module app.tools
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / ".run" / "mutation"

# Modules whose behaviour is decided by logic rather than by wire-shape
# literals, small enough for a run to finish and a survivor to be actionable.
# Every one of them is held at zero survivors by `make mutation-gate`.
DEFAULT_MODULES = (
    "app.tools",
    "app.rate_limits",
    "app.response_store",
    "app.request_log",
)

# Statuses mutmut reports that mean the suite noticed the mutant.
KILLED = {"killed", "timeout"}


def results() -> dict[str, str]:
    """Every mutant mutmut knows about, with its status."""
    completed = subprocess.run(
        ["mutmut", "results", "--all", "true"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    found: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        name, separator, status = line.strip().rpartition(": ")
        if separator and name.startswith("app."):
            found[name] = status
    return found


def score(module: str, budget_seconds: int, max_children: int) -> tuple[str, list[str]]:
    """Run one module. Returns its report row and the mutants that survived or were never reached."""
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    log = REPORT_DIR / f"{module}.log"
    # mutmut matches names with fnmatch, and a mutant is <module>.x_<function>__mutmut_<n>.
    command = ["mutmut", "run", "--max-children", str(max_children), f"{module}.*"]
    try:
        with log.open("w", encoding="utf-8") as output:
            subprocess.run(
                command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, timeout=budget_seconds, check=False
            )
    except subprocess.TimeoutExpired:
        return f"{module}\tNOT SCORED\ttimed out after {budget_seconds}s\tlog: {log}", [module]
    statuses = {name: status for name, status in results().items() if name.startswith(f"{module}.")}
    counts = Counter(statuses.values())
    killed = sum(counts[status] for status in KILLED)
    survived, unreached = counts["survived"], counts["no tests"]
    unscored = len(statuses) - killed - survived - unreached
    if not statuses or unscored:
        detail = ", ".join(f"{status} {count}" for status, count in sorted(counts.items())) or "no mutants"
        return f"{module}\tNOT SCORED\t{detail}\tlog: {log}", [module]
    gaps = sorted(name for name, status in statuses.items() if status in ("survived", "no tests"))
    percent = killed * 100 // max(1, killed + survived + unreached)
    return f"{module}\t{killed} killed\t{survived} survived\t{unreached} unreached\t{percent}%", gaps


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--module", action="append", help="module to mutate; repeat for several (default: the curated list)"
    )
    parser.add_argument("--budget", type=int, default=1800, help="seconds allowed per module (default 1800)")
    # mutmut forks a pytest per mutant and otherwise takes every core.
    parser.add_argument("--max-children", type=int, default=2, help="concurrent mutants (default 2)")
    parser.add_argument("--no-fail", action="store_true", help="report the score and exit 0")
    args = parser.parse_args()

    rows: list[str] = []
    gaps: list[str] = []
    for module in args.module or DEFAULT_MODULES:
        print(f"mutating {module} ...", flush=True)
        row, found = score(module, args.budget, args.max_children)
        rows.append(row)
        gaps += found
    print("\n--- mutation score ---")
    print("\n".join(rows))
    if gaps:
        print("\nNot killed (show one with `make mutation-show MUTANT=<name>`):")
        print("\n".join(f"  {name}" for name in gaps))
    return 0 if args.no_fail or not gaps else 1


if __name__ == "__main__":
    sys.exit(main())
