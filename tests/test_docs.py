"""Tracked Markdown and the contract matrix point only at files and headings that exist.

Deleting or renaming a doc, or a heading another file links to, fails here
until every reference is fixed.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SKIPPED_DIRECTORIES = {".git", ".venv", "node_modules", ".run", ".terraform"}

FENCE = re.compile(r"^ {0,3}(```|~~~).*?^ {0,3}\1[^\n]*$", re.MULTILINE | re.DOTALL)
INLINE_CODE = re.compile(r"(`+)[^\n]*?\1")
# [text](target), ![alt](target), with one level of parentheses inside the target.
INLINE_LINK = re.compile(r"\]\(\s*<?((?:[^()\s<>]|\([^()\s]*\))+)>?(?:\s+[\"'(][^)]*)?\)")
# [label]: target
REFERENCE = re.compile(r"^ {0,3}\[(?!\^)[^\]\n]+\]:\s*<?([^\s>]+)>?", re.MULTILINE)  # not a [^footnote]
HTML_LINK = re.compile(r"""\b(?:href|src|srcset)\s*=\s*["']([^"']+)["']""")
HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
SETEXT_HEADING = re.compile(r"^ {0,3}(\S[^\n]*)\n {0,3}(?:=+|-+)[ \t]*$", re.MULTILINE)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
EXPLICIT_ANCHOR = re.compile(r"""<a\s+(?:name|id)\s*=\s*["']([^"']+)["']""")


def tracked_markdown(root: Path = REPO_ROOT) -> list[Path]:
    try:
        listed = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        names = listed.stdout.splitlines() if listed.returncode == 0 else None
    except FileNotFoundError:  # no git binary
        names = None
    if names is None:  # an exported tree, or no git: every Markdown file outside tool directories
        candidates = [path for path in root.rglob("*.md") if not SKIPPED_DIRECTORIES & set(path.parts)]
    else:
        candidates = [root / name for name in names]
    return sorted(path for path in candidates if path.is_file())


def _prose(text: str) -> str:
    return INLINE_CODE.sub("", HTML_COMMENT.sub("", FENCE.sub("", text)))


def anchors(text: str) -> set[str]:
    """Heading anchors as GitHub derives them, plus explicit <a name> and id anchors."""
    found: set[str] = set(EXPLICIT_ANCHOR.findall(text))
    unfenced = FENCE.sub("", text)
    for heading in HEADING.findall(unfenced) + SETEXT_HEADING.findall(unfenced):
        plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # keep a link's text
        slug = re.sub(r"[^\w\- ]", "", plain.lower()).replace(" ", "-")
        candidate, repeat = slug, 0
        while candidate in found:
            repeat += 1
            candidate = f"{slug}-{repeat}"
        found.add(candidate)
    return found


def broken_links(files: list[Path], root: Path = REPO_ROOT) -> list[str]:
    broken = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        prose = _prose(text)
        targets = INLINE_LINK.findall(prose) + REFERENCE.findall(prose) + HTML_LINK.findall(prose)
        for target in targets:
            if re.match(r"[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target.startswith("//"):
                continue  # another site
            relative, _, fragment = target.partition("#")
            relative = relative.split("?", 1)[0]
            base = root if relative.startswith("/") else path.parent
            destination = (base / relative.lstrip("/")) if relative else path
            where = f"{path.relative_to(root)} -> {target}"
            if not destination.exists():
                broken.append(where)
            elif fragment and destination.suffix == ".md" and destination.is_file():
                if fragment.lower() not in anchors(destination.read_text(encoding="utf-8")):
                    broken.append(f"{where} (no such heading)")
    return broken


def test_markdown_links_resolve():
    files = tracked_markdown()
    assert files, "expected to find Markdown files"
    broken = broken_links(files)
    assert not broken, f"Markdown links to files or headings that do not exist: {broken}"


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


def test_every_link_form_is_checked(tmp_path):
    (tmp_path / "there.md").write_text(
        "Setext title\n============\n\n# Title\n\n## Second part: the `code` (v2)\n\n## Second part: the `code` (v2)\n"
    )
    (tmp_path / "paren(1).md").write_text("x\n")
    page = tmp_path / "page.md"
    page.write_text(
        "[ok](there.md) [ok](there.md#title) [ok](there.md#second-part-the-code-v2-1) [ok](#local)\n"
        '[ok](paren(1).md) [ok](<there.md>) [ok](there.md "a title") ![ok](there.md)\n'
        "[ok][ref] [ok](https://example.com/gone.md) [ok](mailto:someone@example.com)\n"
        "`[not a link](inline-code.md)` and ``[nor this](double.md)``\n"
        "```\n[not a link](fenced.md)\n```\n"
        '<a name="local"></a>\n\n'
        "[ref]: there.md\n"
        "A footnote.[^1] <!-- [commented out](gone-comment.md) --> [ok](there.md#setext-title)\n\n"
        "[^1]: note-text\n"
        "[bad](gone.md) [bad](there.md#no-such-heading) [bad](#nowhere) ![bad](gone.png)\n"
        '[bad][dangling] <a href="gone.html">bad</a> <img src="gone.svg"> <source srcset="gone-dark.svg">\n\n'
        "[dangling]: missing.md\n"
    )
    assert sorted(line.split(" -> ", 1)[1] for line in broken_links([page], tmp_path)) == [
        "#nowhere (no such heading)",
        "gone-dark.svg",
        "gone.html",
        "gone.md",
        "gone.png",
        "gone.svg",
        "missing.md",
        "there.md#no-such-heading (no such heading)",
    ]


def test_markdown_is_found_without_git(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x\n")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "vendored.md").write_text("x\n")

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", no_git)
    assert tracked_markdown(tmp_path) == [tmp_path / "docs" / "a.md"]
