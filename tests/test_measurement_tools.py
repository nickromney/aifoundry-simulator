"""The behaviour oracle and the request benchmarks in scripts/ still run against the app as it is.

They are not part of the gate's proof of anything: these tests keep them usable, so that the next change that
must leave behaviour alone can be held to them (docs/FOUNDRY-PERFORMANCE.md).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"


def script(name: str, *args: object, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / name), *map(str, args)],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=check,
    )


def record(tree: Path, out: Path) -> str:
    """Run the oracle on a tree; the sha256 it prints."""
    printed = script("behaviour_oracle.py", "run", "--app-root", tree, "--out", out).stdout
    assert printed.startswith("sha256 "), printed
    return printed.split()[1]


def test_two_runs_of_the_oracle_record_the_same_answers(tmp_path):
    # Each run signs its test tokens with a key of its own, so this also holds the signatures out of the record.
    first = record(REPO_ROOT, tmp_path / "first.jsonl")
    second = record(REPO_ROOT, tmp_path / "second.jsonl")
    assert first == second
    lines = (tmp_path / "first.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) > 4000
    assert sum('"signed-with-the-run-key"' in line or ".signed-with-the-run-key" in line for line in lines) > 50
    assert script("behaviour_oracle.py", "diff", tmp_path / "first.jsonl", tmp_path / "second.jsonl").returncode == 0


def test_the_oracle_tells_a_tree_that_answers_differently(tmp_path):
    tree = tmp_path / "tree"
    shutil.copytree(REPO_ROOT / "app", tree / "app", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO_ROOT / "examples", tree / "examples")
    config = tree / "examples" / "foundry.json"
    document = json.loads(config.read_text(encoding="utf-8"))
    document["name"] = "another-resource"
    config.write_text(json.dumps(document), encoding="utf-8")

    here = record(REPO_ROOT, tmp_path / "here.jsonl")
    other = record(tree, tmp_path / "other.jsonl")
    assert here != other
    compared = script("behaviour_oracle.py", "diff", tmp_path / "here.jsonl", tmp_path / "other.jsonl", check=False)
    assert compared.returncode == 1
    assert "another-resource" in compared.stdout


def test_every_workload_of_the_benchmark_runs(tmp_path):
    names = script("benchmark_requests.py", "--list").stdout.split()
    assert len(names) == len(set(names)) > 50
    out = tmp_path / "result.json"
    profiles = tmp_path / "profiles"
    script("benchmark_requests.py", "--app-root", REPO_ROOT, "--n", 3, "--profile-dir", profiles, "--out", out)
    workloads = json.loads(out.read_text(encoding="utf-8"))["workloads"]
    assert list(workloads) == names
    assert {name: result["error"] for name, result in workloads.items() if "error" in result} == {}
    assert all(result["p50_ms"] > 0 for result in workloads.values())

    tables = script("benchmark_hotspots.py", profiles, out, REPO_ROOT).stdout
    assert all(f"\n## {name}\n" in tables for name in names)
    assert "| app | `app/" in tables


def test_the_comparison_runs_both_trees_in_pairs(tmp_path):
    compared = script(
        "benchmark_compare.py",
        *("--base", ".", "--cand", "."),  # relative, as make benchmark-compare gives them
        *("--only", "health,chat.plain", "--pairs", 2, "--n", 3, "--keep", tmp_path),
    )
    rows = [line.split()[0] for line in compared.stdout.splitlines() if line.startswith(("health", "chat.plain"))]
    assert rows == ["chat.plain", "health"]
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "base-0.json",
        "base-1.json",
        "cand-0.json",
        "cand-1.json",
    ]
