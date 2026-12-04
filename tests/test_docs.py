"""Tracked Markdown and the contract matrix point only at files that exist.

Deleting or renaming a doc fails here until every reference to it is fixed.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)


def _tracked_markdown() -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode == 0:
        candidates = [REPO_ROOT / line for line in listed.stdout.splitlines()]
    else:  # exported tree with no git metadata
        candidates = [p for p in REPO_ROOT.rglob("*.md") if not {".venv", "node_modules", ".run"} & set(p.parts)]
    return sorted(path for path in candidates if path.is_file())


def test_markdown_links_resolve():
    files = _tracked_markdown()
    assert files, "expected to find Markdown files"
    broken = []
    for path in files:
        text = FENCE.sub("", path.read_text(encoding="utf-8"))
        for target in LINK.findall(text):
            if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
                continue
            relative = target.split("#", 1)[0].split("?", 1)[0]
            base = REPO_ROOT if relative.startswith("/") else path.parent
            if not (base / relative.lstrip("/")).exists():
                broken.append(f"{path.relative_to(REPO_ROOT)} -> {target}")
    assert not broken, f"Markdown links to files that do not exist: {broken}"


def test_contract_doc_refs_exist():
    document = yaml.safe_load((REPO_ROOT / "contracts" / "contract_matrix.yml").read_text(encoding="utf-8"))
    missing = sorted(
        {
            f"{contract['id']} -> {ref}"
            for contract in document["contracts"]
            for ref in contract.get("doc_refs", [])
            if not (REPO_ROOT / ref.split("#", 1)[0]).exists()
        }
    )
    assert not missing, f"contract matrix doc_refs that do not exist: {missing}"
