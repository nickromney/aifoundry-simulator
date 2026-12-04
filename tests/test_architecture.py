"""Ownership rules for app/, checked on the syntax tree.

Each rule names the one module allowed to do something. A failure message says
which module to move the code into.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = REPO_ROOT / "app"

MUTATORS = {"append", "extend", "insert", "pop", "remove", "clear", "update", "setdefault", "sort", "reverse"}


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(APP.rglob("*.py")):
        yield path.relative_to(REPO_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _calls(names: set[str], *, allowed: set[str]) -> list[str]:
    """Call sites of ``names`` in app/ outside the ``allowed`` modules."""
    found = []
    for module, tree in _modules():
        if module in allowed:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) in names:
                found.append(f"{module}:{node.lineno} {_call_name(node)}()")
    return found


def test_runtime_stores_are_created_per_app_instance():
    """Stores live on AppState, and only create_app builds one.

    A store built anywhere else is shared between app instances, so tests and
    workers would leak cache entries, counters and blocklist edits into each
    other.
    """
    stores = _calls(
        {"SemanticCache", "ResponseStore", "SafetyStats", "JwksCache", "Blocklists"}, allowed={"app/state.py"}
    )
    assert not stores, f"build runtime stores in app/state.py (AppState) only: {stores}"
    states = _calls({"AppState"}, allowed={"app/main.py"})
    assert not states, f"build AppState in app/main.py (create_app) only: {states}"


def test_generation_order_has_one_owner():
    """Filtering, cache lookup/store and their counters run only in app/generation.py.

    A wire format that calls these itself gets its own order, and the next
    step added to ``generate`` silently skips it.
    """
    steps = {"apply_filter_policy", "begin", "complete", "record_prompt_check", "record_output_check"}
    stray = _calls(steps, allowed={"app/generation.py", "app/semantic_cache.py", "app/content_safety.py"})
    assert not stray, f"move these into app.generation.generate: {stray}"


def test_engine_payloads_are_built_only_by_a_wire_format():
    """The chat and Responses engines are reached through WireFormat.build, so through generate."""
    stray = []
    for module, tree in _modules():
        if module == "app/engine.py":
            continue
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef) or function.name == "build":
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and _call_name(node) in {"chat_completion_payload", "responses_payload"}:
                    stray.append(f"{module}:{node.lineno} in {function.name}()")
    assert not stray, f"call the engine from a WireFormat.build passed to generate: {stray}"


def _rooted_on(node: ast.AST, attrs: set[str]) -> bool:
    """True when ``node`` is ``<anything>.<attr>`` or a subscript of it."""
    while isinstance(node, ast.Subscript):
        node = node.value
    return isinstance(node, ast.Attribute) and node.attr in attrs


def test_blocklists_have_one_writer():
    """Only app/blocklists.py changes blocklists; app/config.py only parses them at load.

    Routes and the management API call ``state.blocklists`` so both surfaces
    apply the same rules.
    """
    allowed = {"app/blocklists.py", "app/config.py"}
    stray = _calls({"Blocklist", "BlocklistItem"}, allowed=allowed)
    for module, tree in _modules():
        if module in allowed:
            continue
        for node in ast.walk(tree):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, ast.AugAssign | ast.AnnAssign):
                targets = [node.target]
            elif isinstance(node, ast.Delete):
                targets = list(node.targets)
            for target in targets:
                if isinstance(target, ast.Subscript) and _rooted_on(target, {"blocklists"}):
                    stray.append(f"{module}:{target.lineno} writes .blocklists[...]")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATORS
                and _rooted_on(node.func.value, {"blocklists", "items"})
            ):
                stray.append(f"{module}:{node.lineno} .{node.func.attr}() on blocklist data")
    assert not stray, f"change blocklists through app.blocklists.Blocklists: {stray}"


def test_every_delete_asks_for_referrers():
    """A function that deletes a named resource checks app.config.referrers first.

    Without it a delete leaves a dangling reference, a state no config file
    could have produced.
    """
    resources = {"deployments", "content_filters", "blocklists", "_lists"}
    deletes = 0
    for module, tree in _modules():
        functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]

        def calls(function: ast.AST, names: set[str]) -> bool:
            return any(isinstance(n, ast.Call) and _call_name(n) in names for n in ast.walk(function))

        guards = {"referrers"} | {f.name for f in functions if calls(f, {"referrers"})}
        for function in functions:
            for node in ast.walk(function):
                if isinstance(node, ast.Delete) and any(_rooted_on(t, resources) for t in node.targets):
                    deletes += 1
                    assert calls(function, guards), (
                        f"{module}:{node.lineno} {function.name}() deletes a resource without calling app.config.referrers"
                    )
    assert deletes >= 3, "expected to find the deployment, content filter and blocklist deletes"
