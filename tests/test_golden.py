"""Deterministic embeddings and cache behaviour must match the committed oracle.

docs/performance/foundry-golden.json is the before/after proof for every
optimization. If this fails, the change altered behaviour: fix the change, do
not regenerate the file.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GOLDEN = REPO_ROOT / "docs" / "performance" / "foundry-golden.json"


def test_behaviour_matches_the_committed_golden_output():
    result = subprocess.run(
        [sys.executable, "scripts/benchmark_foundry.py", "--golden"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )
    assert result.stdout == GOLDEN.read_bytes()


def test_golden_file_matches_its_checksum():
    recorded, name = (REPO_ROOT / "docs/performance/golden_checksums.txt").read_text().split()
    assert name == "docs/performance/foundry-golden.json"
    assert hashlib.sha256(GOLDEN.read_bytes()).hexdigest() == recorded
