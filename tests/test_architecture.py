"""Ownership rules for app/, checked on the syntax tree.

Each rule names the one module allowed to do something, and a failure message
says which module to move the code into.

These are tripwires, not proofs: they read names, import aliases and local
variables, so they catch the direct ways to break a rule and the obvious ways
round it, and nothing that hides behind a function call. The behaviour itself
is pinned elsewhere: the generation guard in conftest.py fails any test whose
request reaches the engine, cache or safety counters outside ``generate``, and
tests/test_management_resources.py checks every kind refuses to delete a
resource that is in use.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterable, Iterator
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

    def tainted(self, attrs: set[str], within: ast.AST | None = None) -> set[str]:
        """Local names bound to an expression that reads one of ``attrs``."""
        names: set[str] = set()
        for _ in range(3):  # follow a short chain of re-assignments
            for node in ast.walk(within or self.tree):
                value, targets = None, []
                if isinstance(node, ast.Assign):
                    value, targets = node.value, node.targets
                elif isinstance(node, ast.AnnAssign | ast.NamedExpr):
                    value, targets = node.value, [node.target]
                if value is not None and _reads(value, attrs, names):
                    names |= {target.id for target in targets if isinstance(target, ast.Name)}
        return names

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


def _reads(node: ast.AST, attrs: set[str], tainted: Collection[str] = ()) -> bool:
    """True when ``node`` is reached through ``.<attr>`` or through a tainted local name."""
    return any(
        (isinstance(link, ast.Attribute) and link.attr in attrs) or (isinstance(link, ast.Name) and link.id in tainted)
        for link in _chain(node)
    )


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


def _mutable_classes(modules: Iterable[Module]) -> set[str]:
    """Classes defined in app/ whose instances can change: not frozen, not an exception, enum or protocol."""
    mutable = set()
    for module in modules:
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.ClassDef):
                continue
            frozen = any(
                isinstance(decorator, ast.Call)
                and any(k.arg == "frozen" and getattr(k.value, "value", False) is True for k in decorator.keywords)
                for decorator in node.decorator_list
            )
            bases = {getattr(base, "id", getattr(base, "attr", "")) for base in node.bases}
            inert = any(base.endswith(("Error", "Exception", "Enum", "Protocol", "NamedTuple")) for base in bases)
            if not frozen and not inert:
                mutable.add(node.name)
    return mutable


def _module_level(tree: ast.Module) -> Iterator[ast.AST]:
    """Statements that run at import: the module body, descending into if/try/with but not defs."""
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, Function | ast.ClassDef):
            continue
        yield node
        for name in ("body", "orelse", "finalbody", "handlers"):
            pending.extend(getattr(node, name, []))


EMPTY_CONTAINER_CALLS = {"dict", "list", "set", "defaultdict", "OrderedDict", "deque", "Counter"}


def stray_stores(modules: list[Module]) -> list[str]:
    state = next(module for module in modules if module.name == "app/state.py")
    stores = _store_classes(state)
    mutable = _mutable_classes(modules)
    stray = []
    for module in modules:
        if module.name != "app/state.py":
            stray += [module.at(call, f"{module.call_name(call)}()") for call in module.calls(stores)]
        if module.name != "app/main.py":
            stray += [module.at(call, "AppState()") for call in module.calls({"AppState"})]
        for statement in _module_level(module.tree):
            if not isinstance(statement, ast.Assign | ast.AnnAssign) or statement.value is None:
                continue
            value = statement.value
            if isinstance(value, ast.Call) and module.call_name(value) in mutable:
                stray.append(module.at(value, f"module-level {module.call_name(value)}()"))
            empty = (isinstance(value, ast.Dict) and not value.keys) or (
                isinstance(value, ast.List | ast.Set) and not value.elts
            )
            if empty or (isinstance(value, ast.Call) and module.call_name(value) in EMPTY_CONTAINER_CALLS):
                stray.append(module.at(value, "module-level mutable container"))
    return stray


def test_runtime_stores_are_created_per_app_instance():
    """Stores live on AppState, and only create_app builds one.

    A store built anywhere else, or any mutable object created at import, is
    shared between app instances, so tests and workers would leak cache
    entries, counters and blocklist edits into each other. The store classes
    are read from AppState, so a store added there is covered without
    touching this test.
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
ENGINE_PAYLOADS = {"chat_completion_payload", "responses_payload"}
WIRE_METHODS = {"build", "completion", "apply_filters"}
GENERATION_OWNERS = {"app/generation.py", "app/semantic_cache.py", "app/content_safety.py"}


def stray_generation_steps(modules: list[Module]) -> list[str]:
    stray = []
    for module in modules:
        if module.name in GENERATION_OWNERS:
            continue
        stray += [module.at(call, f"{module.call_name(call)}()") for call in module.calls(FILTER_STEPS)]
        caches = module.tainted({"semantic_cache"})
        for call in module.calls(CACHE_STEPS):
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            if receiver is not None and _reads(receiver, {"semantic_cache"}, caches):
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
            for call in module.calls(ENGINE_PAYLOADS, within=method)
        }
        stray += [
            module.at(call, f"{module.call_name(call)}() outside a wire format's build()")
            for call in module.calls(ENGINE_PAYLOADS)
            if id(call) not in inside_build
        ]
        wires = {
            target.id
            for node in ast.walk(module.tree)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            if module.call_name(node.value) in wire_names
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        wires |= {
            argument.arg
            for function in module.functions()
            for argument in function.args.args + function.args.kwonlyargs
            if isinstance(argument.annotation, ast.Name) and argument.annotation.id == "WireFormat"
        }
        for call in module.calls(WIRE_METHODS):
            receiver = call.func.value if isinstance(call.func, ast.Attribute) else None
            direct = isinstance(receiver, ast.Call) and module.call_name(receiver) in wire_names
            if direct or (isinstance(receiver, ast.Name) and receiver.id in wires):
                stray.append(module.at(call, f"wire format .{module.call_name(call)}() called outside generate"))
    return stray


def test_engine_payloads_are_built_only_by_a_wire_format():
    """The engines are called from a wire format's ``build``, and only ``generate`` calls that.

    A wire format is any class with ``build``, ``completion`` and
    ``apply_filters``. Building one and calling it directly skips the prompt
    filter, the cache and the output filter.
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
        lists = module.tainted({"blocklists"})
        for node in ast.walk(module.tree):
            for target in _write_targets(node):
                rebinding = isinstance(target, ast.Attribute) and target.attr == "blocklists"
                if rebinding and module.name == "app/state.py":
                    continue  # AppState attaches the one Blocklists writer
                inside = isinstance(target, ast.Attribute | ast.Subscript) and _reads(
                    target.value, {"blocklists"}, lists
                )
                if rebinding or inside:
                    stray.append(module.at(target, "writes blocklist data"))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATORS
                and _reads(node.func.value, {"blocklists"}, lists)
            ):
                stray.append(module.at(node, f".{node.func.attr}() on blocklist data"))
    return stray


def test_blocklists_have_one_writer():
    """Only app/blocklists.py changes blocklists; app/config.py only parses them at load.

    Routes and the management API call ``state.blocklists`` so both surfaces
    apply the same rules. Data counts as blocklist data when it is read
    through a ``.blocklists`` attribute, directly or via a local variable.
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
            held = module.tainted(RESOURCES, within=function)
            ignored = {
                id(statement.value)
                for statement in ast.walk(function)
                if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
            }
            asked_at = [
                call.lineno
                for call in module.calls(guards, within=function)
                if not (module.call_name(call) == "referrers" and id(call) in ignored)
            ]
            for node in ast.walk(function):
                removes = isinstance(node, ast.Delete) and any(
                    isinstance(target, ast.Subscript) and _reads(target.value, RESOURCES, held)
                    for target in node.targets
                )
                removes = removes or (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in REMOVERS
                    and _reads(node.func.value, RESOURCES, held)
                )
                if not removes:
                    continue
                removals += 1
                if not any(line < getattr(node, "lineno", 0) for line in asked_at):
                    problems.append(
                        module.at(
                            node, f"{function.name}() removes a resource without first using app.config.referrers"
                        )
                    )
    return problems, removals


def test_every_delete_asks_for_referrers():
    """A function that removes a named resource asks app.config.referrers first, and uses the answer.

    Without it a delete leaves a dangling reference, a state no config file
    could have produced. Removal means ``del``, ``pop``, ``popitem`` or
    ``clear`` on a resource dict, reached directly or through a local name.
    """
    problems, removals = unguarded_removals(_modules())
    assert removals >= 3, "expected to find the deployment, content filter and blocklist deletes"
    assert not problems, problems


# --- The rules notice what they are meant to ------------------------------


def _planted(tmp_path: Path, files: dict[str, str]) -> list[Module]:
    """The real app/ copied aside with extra or replaced files, parsed."""
    root = tmp_path / "app"
    for path in APP.rglob("*.py"):
        target = root / path.relative_to(APP)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    for name, source in files.items():
        (root / name).write_text(source, encoding="utf-8")
    return _modules(root)


def test_store_rule_catches_aliases_new_stores_and_module_state(tmp_path):
    modules = _planted(
        tmp_path,
        {
            "routes/planted.py": (
                "from app.semantic_cache import SemanticCache as _SC\n"
                "class RateLimiterStore:\n    pass\n"
                "GLOBAL_CACHE = _SC()\n"
                "LIMITER = RateLimiterStore()\n"
                "SEEN = {}\n"
                "COUNTS: dict = defaultdict(int)\n"
                "CONSTANT = {'a': 1}\n"
                "NAMES = ('a', 'b')\n"
            )
        },
    )
    found = [line for line in stray_stores(modules) if "planted" in line]
    assert sorted(line.split(" ", 1)[1] for line in found) == sorted(
        [
            "SemanticCache()",
            "module-level SemanticCache()",
            "module-level RateLimiterStore()",
            "module-level mutable container",
            "module-level mutable container",
        ]
    )


def test_generation_rules_catch_a_bypass_and_ignore_unrelated_names(tmp_path):
    modules = _planted(
        tmp_path,
        {
            "routes/planted.py": (
                "from app import engine\n"
                "from app.content_safety import apply_filter_policy as check\n"
                "from app.pipeline import _ChatWire\n"
                "def build(model, messages):\n"
                "    return engine.chat_completion_payload(model=model, messages=messages, max_tokens=None)\n"
                "async def route(state, deployment, messages, upload, future, kind):\n"
                "    check('text', None, state.config)\n"
                "    state.semantic_cache.lookup('d', [])\n"
                "    cache = state.semantic_cache\n"
                "    cache.store('d', [], {})\n"
                "    _ChatWire(max_tokens=None, stop=None).build(deployment, messages)\n"
                "    wire = _ChatWire(max_tokens=None, stop=None)\n"
                "    wire.build(deployment, messages)\n"
                "    await upload.begin()\n"
                "    future.complete()\n"
                "    kind.store(state, (), {})\n"
                "    state.config.semantic_cache.enabled\n"
                "def make_wire():\n"
                "    class Wire:\n"
                "        def build(self, deployment, messages):\n"
                "            return engine.responses_payload(model='m', messages=messages, max_output_tokens=None)\n"
                "        def completion(self, payload):\n            return ''\n"
                "        def apply_filters(self, payload, prompt, output):\n            return None\n"
                "    return Wire()\n"
            )
        },
    )
    steps = sorted(line.split(":", 1)[1] for line in stray_generation_steps(modules) if "planted" in line)
    assert steps == ["10 semantic cache .store()", "7 apply_filter_policy()", "8 semantic cache .lookup()"]
    engine_calls = sorted(line.split(":", 1)[1] for line in stray_engine_calls(modules) if "planted" in line)
    assert engine_calls == [
        "11 wire format .build() called outside generate",
        "13 wire format .build() called outside generate",
        "5 chat_completion_payload() outside a wire format's build()",
    ]


def test_blocklist_rule_catches_aliases_and_ignores_other_items(tmp_path):
    modules = _planted(
        tmp_path,
        {
            "routes/planted.py": (
                "def route(state, name, item, page, row):\n"
                "    lists = state.config.blocklists\n"
                "    lists[name] = item\n"
                "    entries = state.config.blocklists[name].items\n"
                "    entries.append(item)\n"
                "    state.config.blocklists = {}\n"
                "    state.config.blocklists[name].items.clear()\n"
                "    page.items.append(row)\n"
                "    state.blocklists.put(name, 'description')\n"
            )
        },
    )
    found = sorted(
        int(line.split(":")[1].split(" ")[0]) for line in stray_blocklist_writes(modules) if "planted" in line
    )
    assert found == [3, 5, 6, 7]


def test_delete_rule_catches_pop_aliases_and_an_ignored_answer(tmp_path):
    modules = _planted(
        tmp_path,
        {
            "routes/planted.py": (
                "from app.config import referrers\n"
                "def pops(state, name):\n"
                "    state.config.deployments.pop(name)\n"
                "def clears(state):\n"
                "    state.config.content_filters.clear()\n"
                "def aliased(state, name):\n"
                "    deployments = state.config.deployments\n"
                "    del deployments[name]\n"
                "def ignores_the_answer(state, name):\n"
                "    referrers(state.config, 'deployment', name)\n"
                "    del state.config.deployments[name]\n"
                "def asks_too_late(state, name):\n"
                "    del state.config.deployments[name]\n"
                "    users = referrers(state.config, 'deployment', name)\n"
                "    return users\n"
                "def replaces(state):\n"
                "    state.config.deployments = {}\n"
                "def asks_first(state, name):\n"
                "    if referrers(state.config, 'deployment', name):\n"
                "        raise ValueError(name)\n"
                "    del state.config.deployments[name]\n"
                "def unrelated(headers, name):\n"
                "    headers.pop(name)\n"
            )
        },
    )
    problems, _ = unguarded_removals(modules)
    found = sorted(int(line.split(":")[1].split(" ")[0]) for line in problems if "planted" in line)
    assert found == [3, 5, 8, 11, 13, 17]
