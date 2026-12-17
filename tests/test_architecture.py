"""Ownership rules for app/, checked on the syntax tree.

Each rule names the one module allowed to do something, and a failure message
says which module to move the code into.

These are tripwires for the direct way to break a rule: a call or a write
spelled out where it should not be, including under an import alias. They do
not follow local variables or helper functions, on purpose: that tracking
flagged honest code more often than it caught mistakes. The behaviour is
pinned by tests that run the app: the generation guard in conftest.py fails
any test whose request reaches the engine, cache or safety counters outside
``generate``, and tests/test_management_resources.py checks every kind
refuses to delete a resource that is in use.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = REPO_ROOT / "app"

MUTATORS = {
    "append",
    "extend",
    "insert",
    "pop",
    "popitem",
    "remove",
    "clear",
    "update",
    "setdefault",
    "sort",
    "reverse",
}
REMOVERS = {"pop", "popitem", "clear"}
Function = ast.FunctionDef | ast.AsyncFunctionDef


class Module:
    """One parsed file, with ``from x import y as z`` resolved back to ``y``."""

    def __init__(self, name: str, source: str) -> None:
        self.name = name
        self.tree = ast.parse(source)
        self.aliases = {
            alias.asname: alias.name
            for node in ast.walk(self.tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.asname
        }

    def call_name(self, node: ast.Call) -> str | None:
        if isinstance(node.func, ast.Name):
            return self.aliases.get(node.func.id, node.func.id)
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        return None

    def calls(self, names: set[str], within: ast.AST | None = None) -> Iterator[ast.Call]:
        for node in ast.walk(within or self.tree):
            if isinstance(node, ast.Call) and self.call_name(node) in names:
                yield node

    def functions(self) -> list[Function]:
        return [node for node in ast.walk(self.tree) if isinstance(node, Function)]

    def at(self, node: ast.AST, what: str) -> str:
        return f"{self.name}:{getattr(node, 'lineno', '?')} {what}"


def _modules(source_root: Path = APP) -> list[Module]:
    return [
        Module(path.relative_to(source_root.parent).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(source_root.rglob("*.py"))
    ]


def _chain(node: ast.AST) -> Iterator[ast.AST]:
    """``node`` and each receiver under it: a.b[c].d() yields the call, a.b[c].d, a.b[c], a.b, a."""
    while True:
        yield node
        if isinstance(node, ast.Attribute | ast.Subscript | ast.Starred):
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        else:
            return


def _reads(node: ast.AST, attrs: set[str]) -> bool:
    """True when ``node`` is reached through ``.<attr>``: state.blocklists[name].items reads blocklists."""
    return any(isinstance(link, ast.Attribute) and link.attr in attrs for link in _chain(node))


def _write_targets(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.Assign | ast.Delete):
        return list(node.targets)
    if isinstance(node, ast.AugAssign | ast.AnnAssign):
        return [node.target]
    return []


# --- Runtime stores -------------------------------------------------------


def _store_classes(state: Module) -> set[str]:
    """The classes AppState builds: every ``default_factory`` and every call in its body, except stdlib."""
    app_state = next(
        node for node in ast.walk(state.tree) if isinstance(node, ast.ClassDef) and node.name == "AppState"
    )
    imported = {
        alias.asname or alias.name
        for node in state.tree.body
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app")
        for alias in node.names
    }
    used = {node.id for node in ast.walk(app_state) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    annotations = {
        node.annotation.id
        for node in app_state.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.annotation, ast.Name) and node.value is None
    }
    return {state.aliases.get(name, name) for name in (imported & used) - annotations}


def stray_stores(modules: list[Module]) -> list[str]:
    state = next(module for module in modules if module.name == "app/state.py")
    stores = _store_classes(state)
    stray = []
    for module in modules:
        if module.name != "app/state.py":
            stray += [module.at(call, f"{module.call_name(call)}()") for call in module.calls(stores)]
        if module.name != "app/main.py":
            stray += [module.at(call, "AppState()") for call in module.calls({"AppState"})]
    return stray


def test_runtime_stores_are_created_per_app_instance():
    """Stores live on AppState, and only create_app builds one.

    A store built anywhere else is shared between app instances, so tests and
    workers would leak cache entries, counters and blocklist edits into each
    other. The store classes are read from AppState, so a store added there
    is covered without touching this test. State kept some other way (a
    module-level dict, a class attribute) is not detected.
    """
    modules = _modules()
    assert {"SemanticCache", "ResponseStore", "SafetyStats", "JwksCache", "Blocklists"} <= _store_classes(
        next(module for module in modules if module.name == "app/state.py")
    )
    stray = stray_stores(modules)
    assert not stray, f"keep runtime state on AppState (app/state.py), built by create_app: {stray}"


# --- Generation order -----------------------------------------------------

FILTER_STEPS = {"apply_filter_policy", "record_prompt_check", "record_output_check"}
CACHE_STEPS = {"begin", "complete", "lookup", "store"}
ENGINE_CALLS = {"chat_completion_payload", "responses_payload", "completion_result", "completion_text"}
WIRE_METHODS = {"build", "completion", "apply_filters"}
GENERATION_OWNERS = {"app/generation.py", "app/semantic_cache.py", "app/content_safety.py"}


def stray_generation_steps(modules: list[Module]) -> list[str]:
    stray = []
    for module in modules:
        if module.name in GENERATION_OWNERS:
            continue
        stray += [module.at(call, f"{module.call_name(call)}()") for call in module.calls(FILTER_STEPS)]
        for call in module.calls(CACHE_STEPS):
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            # state.semantic_cache is the cache; state.config.semantic_cache is its settings.
            if receiver is not None and _reads(receiver, {"semantic_cache"}) and not _reads(receiver, {"config"}):
                stray.append(module.at(call, f"semantic cache .{module.call_name(call)}()"))
    return stray


def test_generation_order_has_one_owner():
    """Filtering, cache lookup/store and their counters run only in app/generation.py.

    A wire format that calls these itself gets its own order, and the next
    step added to ``generate`` silently skips it.
    """
    stray = stray_generation_steps(_modules())
    assert not stray, f"move these into app.generation.generate: {stray}"


def _wire_classes(module: Module) -> list[ast.ClassDef]:
    return [
        node
        for node in ast.walk(module.tree)
        if isinstance(node, ast.ClassDef)
        and {item.name for item in node.body if isinstance(item, Function)} >= WIRE_METHODS
    ]


def stray_engine_calls(modules: list[Module]) -> list[str]:
    wire_names = {wire.name for module in modules for wire in _wire_classes(module)}
    stray = []
    for module in modules:
        if module.name in {"app/engine.py", "app/generation.py"}:
            continue
        inside_build = {
            id(call)
            for wire in _wire_classes(module)
            for method in wire.body
            if isinstance(method, Function) and method.name == "build"
            for call in module.calls(ENGINE_CALLS, within=method)
        }
        stray += [
            module.at(call, f"{module.call_name(call)}() outside a wire format's build()")
            for call in module.calls(ENGINE_CALLS)
            if id(call) not in inside_build
        ]
        for call in module.calls(WIRE_METHODS):
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            if isinstance(receiver, ast.Call) and module.call_name(receiver) in wire_names:
                stray.append(module.at(call, f"wire format .{module.call_name(call)}() called outside generate"))
    return stray


def test_engine_completions_are_built_only_by_a_wire_format():
    """The engine's completion functions are called from a wire format's ``build``, which ``generate`` calls.

    A wire format is any class with ``build``, ``completion`` and
    ``apply_filters``. Calling the engine from anywhere else, or building a
    wire format and calling it on the spot, skips the prompt filter, the
    cache and the output filter.
    """
    modules = _modules()
    assert any(_wire_classes(module) for module in modules), "expected to find the wire format classes"
    stray = stray_engine_calls(modules)
    assert not stray, f"pass the wire format to app.generation.generate instead: {stray}"


# --- Blocklists -----------------------------------------------------------

BLOCKLIST_WRITERS = {"app/blocklists.py", "app/config.py"}


def stray_blocklist_writes(modules: list[Module]) -> list[str]:
    stray = []
    for module in modules:
        if module.name in BLOCKLIST_WRITERS:
            continue
        stray += [
            module.at(call, f"{module.call_name(call)}()") for call in module.calls({"Blocklist", "BlocklistItem"})
        ]
        for node in ast.walk(module.tree):
            for target in _write_targets(node):
                rebinding = isinstance(target, ast.Attribute) and target.attr == "blocklists"
                if rebinding and module.name == "app/state.py":
                    continue  # AppState attaches the one Blocklists writer
                inside = isinstance(target, ast.Attribute | ast.Subscript) and _reads(target.value, {"blocklists"})
                if rebinding or inside:
                    stray.append(module.at(target, "writes blocklist data"))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATORS
                and _reads(node.func.value, {"blocklists"})
                and not _copies(node.func.value)
            ):
                stray.append(module.at(node, f".{node.func.attr}() on blocklist data"))
    return stray


def _copies(node: ast.AST) -> bool:
    """True when the chain passes through a call, such as ``.copy()`` or ``.get(name)``: no longer the stored object."""
    return any(isinstance(link, ast.Call) for link in _chain(node))


def test_blocklists_have_one_writer():
    """Only app/blocklists.py changes blocklists; app/config.py only parses them at load.

    Routes and the management API call ``state.blocklists`` so both surfaces
    apply the same rules. A write counts when it is spelled through a
    ``.blocklists`` attribute.
    """
    stray = stray_blocklist_writes(_modules())
    assert not stray, f"change blocklists through app.blocklists.Blocklists: {stray}"


# --- Deletes --------------------------------------------------------------

RESOURCES = {"deployments", "content_filters", "blocklists", "_lists"}
RESOURCE_OWNERS = {"app/config.py", "app/blocklists.py", "app/state.py"}


def unguarded_removals(modules: list[Module]) -> tuple[list[str], int]:
    problems, removals = [], 0
    for module in modules:
        functions = module.functions()
        asks = {function.name for function in functions if any(module.calls({"referrers"}, within=function))}
        guards = {"referrers"} | asks
        if module.name not in RESOURCE_OWNERS:
            for node in ast.walk(module.tree):
                for target in _write_targets(node):
                    if (
                        not isinstance(node, ast.Delete)
                        and isinstance(target, ast.Attribute)
                        and target.attr in RESOURCES
                    ):
                        problems.append(module.at(target, f"replaces .{target.attr} wholesale"))
        for function in functions:
            for node in ast.walk(function):
                removes = isinstance(node, ast.Delete) and any(
                    isinstance(target, ast.Subscript) and _reads(target.value, RESOURCES) for target in node.targets
                )
                removes = removes or (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in REMOVERS
                    and _reads(node.func.value, RESOURCES)
                    and not _copies(node.func.value)
                )
                if not removes:
                    continue
                removals += 1
                if not any(module.calls(guards, within=function)):
                    problems.append(
                        module.at(node, f"{function.name}() removes a resource without calling app.config.referrers")
                    )
    return problems, removals


def test_every_delete_calls_referrers():
    """A function that removes a named resource also calls app.config.referrers, directly or through a helper.

    Without it a delete leaves a dangling reference, a state no config file
    could have produced. Removal means ``del``, ``pop``, ``popitem`` or
    ``clear`` spelled on a resource dict. Whether the answer is acted on is
    not checked here: test_every_kind_refuses_to_delete_a_resource_in_use
    checks that by deleting one.
    """
    problems, removals = unguarded_removals(_modules())
    assert removals >= 3, "expected to find the deployment, content filter and blocklist deletes"
    assert not problems, problems


# --- Refusals -------------------------------------------------------------

# Content Safety and Language word their own errors; app/main.py answers for paths that no route has.
ERROR_CALLERS = {
    "app/errors.py",
    "app/refusals.py",
    "app/main.py",
    "app/routes/content_safety_api.py",
    "app/routes/language_api.py",
}


def _error_bodies(errors: Module) -> set[str]:
    """The functions of app/errors.py that build a reply, but for an injected fault, which is no refusal."""
    return {
        node.name
        for node in errors.tree.body
        if isinstance(node, ast.FunctionDef) and isinstance(node.returns, ast.Name) and "Response" in node.returns.id
    } - {"injected_fault"}


def stray_refusals(modules: list[Module]) -> list[str]:
    bodies = _error_bodies(next(module for module in modules if module.name == "app/errors.py"))
    stray = []
    for module in modules:
        if module.name in ERROR_CALLERS:
            continue
        for call in module.calls(bodies):
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            # refusals.unauthorized() and errors.unauthorized() share a name.
            if receiver is None or (
                isinstance(receiver, ast.Name) and module.aliases.get(receiver.id, receiver.id) == "errors"
            ):
                stray.append(module.at(call, f"{module.call_name(call)}()"))
    return stray


def test_inference_refusals_are_chosen_in_one_place():
    """Only app/refusals.py picks the body an inference request is refused with.

    A check that builds its own reply has to know the endpoint and the
    operation, and gets one of them wrong. An error shape written out by
    hand is not detected.
    """
    modules = _modules()
    assert {"openai_error", "unauthorized", "chat_rate_limit"} <= _error_bodies(
        next(module for module in modules if module.name == "app/errors.py")
    )
    stray = stray_refusals(modules)
    assert not stray, f"raise a refusal from app/refusals.py instead: {stray}"


# --- The rules notice what they are meant to, and leave honest code alone --


def _planted(tmp_path: Path, source: str) -> list[Module]:
    """The real app/ copied aside with app/routes/planted.py added, parsed."""
    root = tmp_path / "app"
    for path in APP.rglob("*.py"):
        target = root / path.relative_to(APP)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    (root / "routes" / "planted.py").write_text(source, encoding="utf-8")
    return _modules(root)


def _lines(found: list[str]) -> list[int]:
    return sorted(int(line.split(":")[1].split(" ")[0]) for line in found if "planted" in line)


def test_store_rule_catches_an_aliased_store(tmp_path):
    modules = _planted(
        tmp_path,
        "from app.semantic_cache import SemanticCache as _SC\n"
        "from app.state import AppState\n"
        "GLOBAL_CACHE = _SC()\n"
        "def route(config):\n"
        "    return AppState(config=config)\n"
        "NAMES: list[str] = []\n"
        "LOOKUP = dict(a=1)\n",
    )
    assert _lines(stray_stores(modules)) == [3, 5]


def test_generation_rules_catch_a_bypass_and_ignore_unrelated_names(tmp_path):
    modules = _planted(
        tmp_path,
        "from app import engine\n"
        "from app.content_safety import apply_filter_policy as check\n"
        "from app.pipeline import _ChatWire\n"
        "def build(model, messages):\n"
        "    return engine.chat_completion_payload(model=model, messages=messages, max_tokens=None)\n"
        "async def route(state, deployment, messages, upload, future, kind):\n"
        "    check('text', None, state.config)\n"
        "    state.semantic_cache.lookup('d', [])\n"
        "    _ChatWire(max_tokens=None, stop=None).build(deployment, messages)\n"
        "    engine.completion_text(messages, 'm', None)\n"
        "    await upload.begin()\n"
        "    future.complete()\n"
        "    kind.store(state, (), {})\n"
        "    settings = state.config.semantic_cache\n"
        "    settings.lookup('k')\n"
        "    state.config.semantic_cache.lookup('k')\n"
        "def make_wire():\n"
        "    class Wire:\n"
        "        def build(self, deployment, messages):\n"
        "            return engine.responses_payload(model='m', messages=messages, max_output_tokens=None)\n"
        "        def completion(self, payload):\n            return ''\n"
        "        def apply_filters(self, payload, prompt, output):\n            return None\n"
        "    return Wire()\n",
    )
    assert _lines(stray_generation_steps(modules)) == [7, 8]
    assert _lines(stray_engine_calls(modules)) == [5, 9, 10]


def test_blocklist_rule_catches_direct_writes_and_ignores_copies(tmp_path):
    modules = _planted(
        tmp_path,
        "def route(state, name, item, page, row, policy):\n"
        "    state.config.blocklists[name] = item\n"
        "    state.config.blocklists[name].items.append(item)\n"
        "    state.config.blocklists = {}\n"
        "    del state.config.blocklists[name]\n"
        "    page.items.append(row)\n"
        "    state.blocklists.put(name, 'description')\n"
        "    names = policy.blocklists.copy()\n"
        "    names.append('z')\n"
        "    policy.blocklists.copy().append('z')\n"
        "def other(value):\n"
        "    value = []\n"
        "    value.append('gpt')\n",
    )
    assert _lines(stray_blocklist_writes(modules)) == [2, 3, 4, 5]


def test_delete_rule_catches_del_pop_and_clear_and_ignores_copies(tmp_path):
    modules = _planted(
        tmp_path,
        "from app.config import referrers\n"
        "def pops(state, name):\n"
        "    state.config.deployments.pop(name)\n"
        "def clears(state):\n"
        "    state.config.content_filters.clear()\n"
        "def deletes(state, name):\n"
        "    del state.config.deployments[name]\n"
        "def replaces(state):\n"
        "    state.config.deployments = {}\n"
        "def asks(state, name):\n"
        "    if referrers(state.config, 'deployment', name):\n"
        "        raise ValueError(name)\n"
        "    del state.config.deployments[name]\n"
        "def asks_through_a_helper(state, name):\n"
        "    asks(state, name)\n"
        "    state.config.deployments.pop(name)\n"
        "def works_on_a_copy(state, name, headers):\n"
        "    deployments = state.config.deployments.copy()\n"
        "    deployments.pop(name)\n"
        "    state.config.deployments.copy().pop(name)\n"
        "    headers.pop(name)\n",
    )
    problems, _ = unguarded_removals(modules)
    assert _lines(problems) == [3, 5, 7, 9]


def test_refusal_rule_catches_a_built_error_and_ignores_a_raised_one(tmp_path):
    modules = _planted(
        tmp_path,
        "from app import errors, refusals\n"
        "from app import errors as bodies\n"
        "from app.errors import openai_error as refuse\n"
        "def route(request, fault):\n"
        "    if errors.from_project(request):\n"
        "        return errors.openai_error(400, 'no')\n"
        "    bodies.resource_not_found()\n"
        "    refuse(400, 'no')\n"
        "    errors.injected_fault(fault)\n"
        "    raise refusals.unauthorized(None)\n",
    )
    assert _lines(stray_refusals(modules)) == [6, 7, 8]
