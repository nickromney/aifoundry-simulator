"""Write CONFORMANCE.md and contracts/azure/conformance.json: ``make conformance``."""

from __future__ import annotations

import sys

from scripts.conformance import report, verdicts


def main() -> int:
    results = report.run()
    news = [
        f"{result.contract} {result.operation}: {line}"
        for result in results
        for line in verdicts.unexplained(result.contract, result.operation, result.findings)
    ]
    for line in news:
        print(f"unexplained: {line}", file=sys.stderr)
    for line in (stale := verdicts.stale(results)):
        print(f"no longer so: {line}", file=sys.stderr)
    if news or stale:
        print("Mend the simulator, or explain it in contracts/azure/deviations.yml.", file=sys.stderr)
        return 1
    scorecard = report.scorecard(results)
    report.write(scorecard)
    print(report.headline(scorecard))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
