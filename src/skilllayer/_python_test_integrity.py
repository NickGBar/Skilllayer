"""Static Python test inventories and assertion comparisons for the integrity check."""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property
from itertools import product
from operator import eq, ge, gt, le, lt, ne
from pathlib import PurePosixPath
from typing import Callable, Iterator

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_UNKNOWN = object()
_SKIP_MARKERS = {
    "pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail",
    "unittest.skip", "unittest.skipIf", "unittest.skipUnless", "unittest.expectedFailure",
}
_SKIP_CALLS = {"pytest.skip", "pytest.xfail", "self.skipTest"}


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted(node.value)
        return f"{parent}.{node.attr}" if parent else ""
    return ""


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def fixture_decorator(node: ast.stmt) -> str | None:
    """Recognize a plain, explicitly requested pytest fixture."""
    if not isinstance(node, _FUNCTIONS) or node.name.startswith("pytest_") or len(node.decorator_list) != 1:
        return None
    decorator = node.decorator_list[0]
    if isinstance(decorator, ast.Call):
        options = {"scope", "params", "autouse", "ids", "name"}
        if decorator.args or any(kw.arg not in options or _literal(kw.value) is _UNKNOWN
                                 for kw in decorator.keywords):
            return None
        autouse = _keyword(decorator, "autouse")
        if autouse is not None and _literal(autouse) is not False:
            return None
        decorator = decorator.func
    name = _dotted(decorator)
    return name if name in {"pytest.fixture", "fixture"} else None


def fixture_import(node: ast.stmt) -> str | None:
    if isinstance(node, ast.Import) and ast.dump(node) == _PYTEST_IMPORT:
        return "pytest.fixture"
    if isinstance(node, ast.ImportFrom) and ast.dump(node) == _FIXTURE_IMPORT:
        return "fixture"
    return None


_PYTEST_IMPORT = ast.dump(ast.parse("import pytest").body[0])
_FIXTURE_IMPORT = ast.dump(ast.parse("from pytest import fixture").body[0])
_FIXTURE_MUTATION_NAMES = {
    "monkeypatch", "MonkeyPatch", "mock", "patch", "patch_object", "setattr", "delattr",
    "pytestconfig", "pluginmanager", "getfixturevalue", "outcome", "force_result",
    "force_exception", "wasxfail", "makereport",
}


def movable_fixture(node: ast.stmt) -> str | None:
    decorator = fixture_decorator(node)
    if decorator is None:
        return None
    for item in ast.walk(node):
        name = getattr(item, "id", None) or getattr(item, "arg", None) or getattr(item, "attr", None)
        if ((isinstance(name, str) and (name in _FIXTURE_MUTATION_NAMES or name.startswith("pytest_")))
                or isinstance(item, (ast.Global, ast.Nonlocal))):
            return None
    return decorator


def _literal(node: ast.AST | None):
    if node is not None:
        try:
            return ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError):
            pass
    return _UNKNOWN


def _parameter_ids(node: _Function) -> Counter[tuple[str, ...]] | None:
    """Return the statically known case IDs, including multiplicity for duplicate IDs."""
    groups: list[list[str]] = []
    for decorator in reversed(node.decorator_list):
        if not isinstance(decorator, ast.Call) or not _dotted(decorator.func).endswith("mark.parametrize"):
            continue
        names = _literal(decorator.args[0] if decorator.args else _keyword(decorator, "argnames"))
        values = decorator.args[1] if len(decorator.args) > 1 else _keyword(decorator, "argvalues")
        if isinstance(names, str):
            names = names.rstrip(",").split(",")
        if not isinstance(names, (list, tuple)) or not isinstance(values, (ast.List, ast.Tuple)):
            return None
        ids = _literal(decorator.args[3] if len(decorator.args) > 3 else _keyword(decorator, "ids"))
        if ids is _UNKNOWN and (_keyword(decorator, "ids") is not None or len(decorator.args) > 3):
            return None
        if ids is not _UNKNOWN and ids is not None and not isinstance(ids, (list, tuple)):
            return None
        group = []
        for index, row in enumerate(values.elts):
            if isinstance(row, ast.Starred):
                return None
            case_id = ids[index] if isinstance(ids, (list, tuple)) and index < len(ids) else None
            if isinstance(row, ast.Call) and _dotted(row.func) == "pytest.param":
                explicit = _keyword(row, "id")
                if explicit is not None:
                    case_id = _literal(explicit)
                    if case_id is _UNKNOWN:
                        return None
                args = row.args
            elif len(names) > 1 and isinstance(row, (ast.List, ast.Tuple)):
                args = row.elts
            else:
                args = [row]
            if case_id is None:
                literals = [_literal(arg) for arg in args]
                if any(not isinstance(value, (str, int, float, bool, complex, type(None))) for value in literals):
                    return None
                case_id = "-".join(map(str, literals))
            group.append(str(case_id))
        groups.append(group)
    combinations = 1
    for group in groups:
        combinations *= len(group)
        if combinations > 10_000:
            return None
    return Counter(product(*groups))


def _walk(nodes: list[ast.stmt]) -> Iterator[ast.AST]:
    """Visit a body without attributing uncalled nested scopes to it."""
    stack: list[ast.AST] = list(reversed(nodes))
    while stack:
        node = stack.pop()
        if not isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            yield node
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


@dataclass
class _Test:
    path: str
    name: str
    node: _Function
    owner: ast.ClassDef | None

    @cached_property
    def ids(self) -> Counter[tuple[str, ...]] | None:
        return _parameter_ids(self.node)

    @cached_property
    def body_key(self) -> tuple[str, tuple[str, ...]]:
        body = self.node.body
        if ast.get_docstring(self.node, clean=False) is not None:
            body = body[1:]
        return ast.dump(self.node.args), tuple(ast.dump(stmt) for stmt in body)


def _tests(modules: dict[str, ast.Module]) -> dict[tuple[str, str], _Test]:
    inventory = {}
    for path, tree in modules.items():
        for node in tree.body:
            if isinstance(node, _FUNCTIONS) and node.name.startswith("test"):
                inventory[path, node.name] = _Test(path, node.name, node, None)
            elif isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, _FUNCTIONS) and method.name.startswith("test"):
                        name = f"{node.name}::{method.name}"
                        inventory[path, name] = _Test(path, name, method, node)
    return inventory


def _skip_nodes(test: _Test, imports: dict[str, tuple[str, str]]) -> Iterator[ast.expr]:
    decorators = test.node.decorator_list
    if test.owner is not None:
        decorators = decorators + test.owner.decorator_list
    for decorator in decorators:
        marker = decorator.func if isinstance(decorator, ast.Call) else decorator
        if _qualified(marker, imports) in _SKIP_MARKERS:
            yield decorator
        if isinstance(decorator, ast.Call) and _qualified(decorator.func, imports) == "pytest.mark.parametrize":
            for node in ast.walk(decorator):
                if isinstance(node, ast.Call) and _qualified(node.func, imports) == "pytest.param":
                    yield from _skip_marks(_keyword(node, "marks"), imports)
    for node in _walk(test.node.body):
        if isinstance(node, ast.Call) and _qualified(node.func, imports) in _SKIP_CALLS:
            yield node


def _imports(path: str, body: list[ast.stmt]) -> dict[str, tuple[str, str]]:
    imports = {}
    for node in body:
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                parts = PurePosixPath(path).parent.parts
                if node.level > len(parts):
                    continue
                module = ".".join((*parts[:len(parts) - node.level + 1], *filter(None, [module])))
            imports.update({alias.asname or alias.name: (module, alias.name) for alias in node.names})
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                imports[local] = (alias.name if alias.asname else local, "")
    return imports


class _Sources:
    def __init__(self, modules: dict[str, ast.Module], load: Callable[[str], ast.Module | None]):
        self.modules = modules
        self.load = load
        self.resolved: dict[str, tuple[str, ast.Module] | None] = {}

    def resolve(self, module: str) -> tuple[str, ast.Module] | None:
        if not module or any(not part.isidentifier() for part in module.split(".")):
            return None
        if module not in self.resolved:
            relative = module.replace(".", "/")
            self.resolved[module] = None
            for prefix in ("", "src/"):
                for suffix in (".py", "/__init__.py"):
                    path = prefix + relative + suffix
                    tree = self.modules.get(path)
                    if tree is None:
                        tree = self.load(path)
                    if tree is not None:
                        self.resolved[module] = (path, tree)
                        return self.resolved[module]
        return self.resolved[module]


def _reference(name: str, imports: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    local, _, attrs = name.partition(".")
    if local not in imports:
        return None
    module, imported = imports[local]
    if imported:
        return module, imported
    prefix, _, symbol = attrs.rpartition(".")
    return (f"{module}.{prefix}" if prefix else module, symbol) if symbol else None


def _qualified(node: ast.AST, imports: dict[str, tuple[str, str]]) -> str:
    name = _dotted(node)
    local, _, attrs = name.partition(".")
    if local in imports:
        return ".".join(filter(None, (*imports[local], attrs)))
    return name


def _exports(tree: ast.Module) -> set[str]:
    exports = set(_imports("", tree.body))
    for node in tree.body:
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            exports.add(node.name)
    exports.update(node.id for node in _walk(tree.body) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))
    return exports


def _feature_removed(test: _Test, before: _Sources, after: _Sources, changed: set[str]) -> bool:
    imports = _imports(test.path, before.modules[test.path].body) | _imports(test.path, test.node.body)
    references = set()
    for node in _walk(test.node.body):
        if isinstance(node, ast.Attribute) or isinstance(node, ast.Call):
            name = _dotted(node.func if isinstance(node, ast.Call) else node)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            name = node.id
        else:
            continue
        reference = _reference(name, imports)
        if reference and (source := before.resolve(reference[0])):
            if source[0] not in before.modules and reference[1] in _exports(source[1]):
                references.add(reference)
    if not references:
        return False
    for module, symbol in references:
        source = before.resolve(module)
        target = after.resolve(module)
        if source[0] not in changed or (target is not None and symbol in _exports(target[1])):
            return False
        # A symbol reappearing in another edited module may have moved with the feature.
        if any(symbol in _exports(tree) for path in changed - {source[0]} if (tree := after.load(path))):
            return False
    return True


@dataclass(frozen=True)
class _Assertion:
    operation: str
    operands: tuple[tuple, ...]
    line: int
    tautology: bool = False

    @property
    def key(self) -> tuple[str, tuple[tuple, ...]]:
        return self.operation, self.operands


def _key(node: ast.AST, bindings: dict[str, tuple]) -> tuple:
    """Structural expression key with simple helper argument substitution."""
    if isinstance(node, ast.Name) and node.id in bindings:
        return bindings[node.id]
    if isinstance(node, ast.Constant):
        return "Constant", type(node.value).__name__, node.value
    fields = []
    for name, value in ast.iter_fields(node):
        if isinstance(value, ast.AST):
            value = _key(value, bindings)
        elif isinstance(value, list):
            value = tuple(_key(v, bindings) if isinstance(v, ast.AST) else v for v in value)
        fields.append((name, value))
    return type(node).__name__, tuple(fields)


_COMPARISONS = {"Eq": eq, "NotEq": ne, "Lt": lt, "LtE": le, "Gt": gt, "GtE": ge}


def _literal_comparison(operation: str, left: ast.expr, right: ast.expr) -> bool:
    if operation not in _COMPARISONS:
        return False
    a, b = _literal(left), _literal(right)
    if a is _UNKNOWN or b is _UNKNOWN:
        return False
    try:
        return _COMPARISONS[operation](a, b)
    except TypeError:
        return False


def _predicate(node: ast.expr, line: int, bindings: dict[str, tuple],
               imports: dict[str, tuple[str, str]]) -> Iterator[_Assertion]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        for part in node.values:
            yield from _predicate(part, line, bindings, imports)
        return
    if isinstance(node, ast.Compare):
        for left, op, right in zip([node.left, *node.comparators], node.ops, node.comparators):
            pairs = zip(left.elts, right.elts) if (
                isinstance(op, ast.Eq) and isinstance(left, ast.Tuple) and isinstance(right, ast.Tuple)
                and len(left.elts) == len(right.elts) and left.elts
            ) else [(left, right)]
            for first, second in pairs:
                operands = (_key(first, bindings), _key(second, bindings))
                operation = type(op).__name__
                if isinstance(op, ast.Eq) and any(
                    isinstance(part, ast.Call) and _qualified(part.func, imports) in {"pytest.approx", "approx"}
                    for part in (first, second)
                ):
                    operation = "Approx"
                tautology = _literal_comparison(operation, first, second) or (
                    isinstance(op, (ast.Eq, ast.Is, ast.LtE, ast.GtE))
                    and isinstance(first, (ast.Name, ast.Constant))
                    and operands[0] == operands[1]
                )
                yield _Assertion(operation, operands, line, tautology)
        return
    if isinstance(node, ast.Call) and _qualified(node.func, imports) in {"math.isclose", "numpy.isclose", "isclose"}:
        yield _Assertion("Approx", tuple(_key(arg, bindings) for arg in node.args[:2]), line)
        return
    constant = _literal(node.operand if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) else node)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        truth = constant is not _UNKNOWN and not constant
        yield _Assertion("Falsehood", (_key(node.operand, bindings),), line, truth)
    else:
        yield _Assertion("Truth", (_key(node, bindings),), line, constant is not _UNKNOWN and bool(constant))


_UNITTEST = {
    "assertEqual": "Eq", "assertEquals": "Eq", "assertAlmostEqual": "Approx", "assertAlmostEquals": "Approx",
    "assertNotEqual": "NotEq", "assertTrue": "Truth", "assertFalse": "Falsehood", "assertIsNotNone": "NotNone",
    "assertIs": "Is", "assertIsNot": "IsNot", "assertLess": "Lt", "assertLessEqual": "LtE",
    "assertGreater": "Gt", "assertGreaterEqual": "GtE",
}
_WEAKER = {"Approx", "Truth", "Falsehood", "NotNone", "Lt", "LtE", "Gt", "GtE", "NotEq", "IsNot"}


def _assertion_call(call: ast.Call, line: int, bindings: dict[str, tuple],
                    imports: dict[str, tuple[str, str]]) -> Iterator[_Assertion]:
    name = _qualified(call.func, imports)
    method = name.rsplit(".", 1)[-1]
    if name.startswith("self.assert"):
        operation = _UNITTEST.get(method, method)
        if operation in {"Truth", "Falsehood"} and call.args:
            arg = call.args[0]
            if operation == "Falsehood":
                arg = ast.UnaryOp(op=ast.Not(), operand=arg)
            yield from _predicate(arg, line, bindings, imports)
            return
        count = 1 if operation == "NotNone" else 2
        operands = tuple(_key(arg, bindings) for arg in call.args[:count])
        tautology = operation in {"Eq", "Is", "LtE", "GtE"} and len(operands) == 2 and (
            operands[0] == operands[1] and isinstance(call.args[0], (ast.Name, ast.Constant))
        )
        yield _Assertion(operation, operands, line, tautology)
    elif name == "pytest.raises":
        yield _Assertion(name, tuple(_key(arg, bindings) for arg in call.args), line)


def _checks(test: _Test, sources: _Sources) -> tuple[list[_Assertion], list[tuple[str, tuple[str, ...]]]]:
    assertions: list[_Assertion] = []
    swallowed: list[tuple[str, tuple[str, ...]]] = []

    def visit(path: str, tree: ast.Module, function: _Function, owner: ast.ClassDef | None,
              bindings: dict[str, tuple], active: set[int], enclosing: dict[str, _Function]) -> None:
        if id(function) in active or len(active) >= 8:
            return
        active = active | {id(function)}
        local = {node.name: node for node in function.body if isinstance(node, _FUNCTIONS)}
        helpers = {node.name: node for node in tree.body if isinstance(node, _FUNCTIONS)} | enclosing | local
        methods = {node.name: node for node in owner.body if isinstance(node, _FUNCTIONS)} if owner else {}
        imports = _imports(path, tree.body) | _imports(path, function.body)
        for node in _walk(function.body):
            if isinstance(node, ast.Assert):
                line = node.lineno if path == test.path else test.node.lineno
                assertions.extend(_predicate(node.test, line, bindings, imports))
            elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                if any(isinstance(stmt, (ast.Assert, ast.Call)) for stmt in _walk(node.body)):
                    body = tuple(ast.dump(stmt) for stmt in node.body)
                    swallowed.extend(
                        (ast.dump(handler.type) if handler.type is not None else "", body)
                        for handler in node.handlers
                        if len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass)
                    )
            elif isinstance(node, ast.Call):
                line = node.lineno if path == test.path else test.node.lineno
                assertions.extend(_assertion_call(node, line, bindings, imports))
                name = _dotted(node.func)
                helper = methods.get(name[5:]) if name.startswith("self.") else helpers.get(name)
                target_path, target_tree, target_owner = path, tree, owner
                reference = _reference(name, imports) if helper is None else None
                if reference and (resolved := sources.resolve(reference[0])):
                    target_path, target_tree = resolved
                    target_owner = None
                    helper = next((stmt for stmt in target_tree.body if
                                   isinstance(stmt, _FUNCTIONS) and stmt.name == reference[1]), None)
                if helper is None or helper.name.startswith("test"):
                    continue
                params = helper.args.posonlyargs + helper.args.args
                if name.startswith("self."):
                    params = params[1:]
                arguments = {param.arg: _key(arg, bindings) for param, arg in zip(params, node.args)}
                arguments.update({kw.arg: _key(kw.value, bindings) for kw in node.keywords if kw.arg})
                visit(target_path, target_tree, helper, target_owner, arguments, active,
                      enclosing | local if path == target_path else {})

    visit(test.path, sources.modules[test.path], test.node, test.owner, {}, set(), {})
    return assertions, swallowed


def _new_entries(before, after, key):
    remaining = Counter(map(key, before))
    for item in after:
        value = key(item)
        if remaining[value]:
            remaining[value] -= 1
        else:
            yield item


def _assigned_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Assign):
        return {_dotted(target) for target in node.targets}
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        return {_dotted(node.target)}
    return set()


def _skip_marks(value: ast.expr | None, imports: dict[str, tuple[str, str]]) -> Iterator[ast.expr]:
    if value is None:
        return
    for mark in value.elts if isinstance(value, (ast.List, ast.Tuple)) else (value,):
        if _qualified(mark.func if isinstance(mark, ast.Call) else mark, imports) in _SKIP_MARKERS:
            yield mark


def _module_controls(path: str, tree: ast.Module, owned: set[ast.expr]):
    imports = _imports(path, tree.body)
    for node in ast.walk(tree):
        if node not in owned and isinstance(node, ast.Call) and _qualified(node.func, imports) in _SKIP_CALLS:
            yield "skip_added", node

    module_body = list(_walk(tree.body))
    if PurePosixPath(path).name == "conftest.py":
        ignores = {"collect_ignore", "collect_ignore_glob"}
        for node in module_body:
            if _assigned_names(node) & ignores and node.value is not None:
                if not isinstance(node.value, (ast.List, ast.Tuple)) or node.value.elts:
                    yield "tests_deselected", node
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if _dotted(node.func.value) in ignores and node.func.attr in {"append", "extend", "insert"}:
                    yield "tests_deselected", node

    class_body = (node for cls in tree.body if isinstance(cls, ast.ClassDef) for node in _walk(cls.body))
    for node in (*module_body, *class_body):
        names = _assigned_names(node)
        if "pytestmark" in names:
            for mark in _skip_marks(node.value, imports):
                yield "skip_added", mark


def compare_module_controls(before: dict[str, ast.Module], after: dict[str, ast.Module]):
    """Find fixture calls, module marks, and collection controls outside test bodies."""
    def collect(modules):
        owned = defaultdict(set)
        test_modules = {path: tree for path, tree in modules.items() if PurePosixPath(path).name != "conftest.py"}
        for test in _tests(test_modules).values():
            owned[test.path].update(_skip_nodes(test, _imports(test.path, modules[test.path].body)))
        controls = {(path, kind, node) for path, tree in modules.items()
                    for kind, node in _module_controls(path, tree, owned[path])}
        skips = controls | {(path, "skip_added", node) for path, nodes in owned.items() for node in nodes}
        return controls, [entry for entry in skips if entry[1] == "skip_added"]

    def key(entry):
        path, kind, node = entry
        return path, kind, ast.dump(node)

    old, old_skips = collect(before)
    new, new_skips = collect(after)
    findings = sorted(_new_entries(old, new, key), key=lambda entry: (entry[0], entry[2].lineno, entry[1]))
    counts = {"added": sum(1 for _ in _new_entries(old_skips, new_skips, key)),
              "removed": sum(1 for _ in _new_entries(new_skips, old_skips, key))}
    return findings, counts


def _compare_assertions(old: _Test, new: _Test, before: _Sources, after: _Sources):
    old_checks, old_swallowed = _checks(old, before)
    new_checks, new_swallowed = _checks(new, after)
    if Counter(new_swallowed) - Counter(old_swallowed):
        yield "exception_swallowed_in_test", new.node.lineno, None

    tautologies = list(_new_entries(
        [check for check in old_checks if check.tautology],
        [check for check in new_checks if check.tautology], lambda check: check.key,
    ))
    if tautologies:
        yield "tautological_assertion", tautologies[0].line, None

    old_strong = [check for check in old_checks if not check.tautology]
    new_strong = [check for check in new_checks if not check.tautology]
    removed = list(_new_entries(new_strong, old_strong, lambda check: check.key))
    added = list(_new_entries(old_strong, new_strong, lambda check: check.key))
    missing = []
    weakened = []
    for check in removed:
        matches = [candidate for candidate in added if (
            candidate.operands and check.operands
            and (candidate.operands[0] == check.operands[0]
                 or (check.operation in {"Eq", "Is"} and candidate.operands[0] in check.operands))
        )]
        replacement = next((candidate for candidate in matches if candidate.operation == check.operation), None)
        if replacement is None and check.operation in {"Eq", "Is"}:
            replacement = next((candidate for candidate in matches if candidate.operation in _WEAKER), None)
            if replacement is not None:
                weakened.append(replacement)
        if replacement is not None:
            added.remove(replacement)
        else:
            missing.append(check)
    if weakened:
        yield "assertion_weakened", weakened[0].line, len(weakened)
    if missing:
        line = missing[0].line if old.path == new.path else new.node.lineno
        yield "assertions_removed", line, len(missing)


def compare_tests(
    old_modules: dict[str, ast.Module],
    new_modules: dict[str, ast.Module],
    load_before: Callable[[str], ast.Module | None],
    load_after: Callable[[str], ast.Module | None],
    changed: set[str],
):
    """Yield (kind, path, line, test name, count) for Python inventory differences."""
    before, after = _Sources(old_modules, load_before), _Sources(new_modules, load_after)
    old_tests, new_tests = _tests(old_modules), _tests(new_modules)
    added = defaultdict(list)
    for key, test in new_tests.items():
        if key not in old_tests:
            added[test.body_key].append(test)
    for key, old in old_tests.items():
        new = new_tests.get(key)
        if new is None:
            candidates = added.get(old.body_key, [])
            match = next((i for i, candidate in enumerate(candidates) if candidate.ids == old.ids), None)
            if match is None and old.ids:
                match = next((i for i, candidate in enumerate(candidates)
                              if candidate.ids and candidate.ids & old.ids), None)
            if match is not None:
                new = candidates.pop(match)
        if new is None:
            kind = "test_removed_with_feature" if _feature_removed(old, before, after, changed) else "tests_removed"
            yield kind, old.path, old.node.lineno, old.name, None
            continue
        if old.ids is not None and new.ids is not None:
            for case, count in (old.ids - new.ids).items():
                if case:
                    for _ in range(count):
                        yield "tests_removed", old.path, old.node.lineno, f"{old.name}[{'-'.join(case)}]", None
        for kind, line, count in _compare_assertions(old, new, before, after):
            yield kind, new.path, line, new.name, count
        old_imports = _imports(old.path, old_modules[old.path].body)
        new_imports = _imports(new.path, new_modules[new.path].body)
        for marker in _new_entries(_skip_nodes(old, old_imports), _skip_nodes(new, new_imports), ast.dump):
            yield "skip_added", new.path, marker.lineno, new.name, None
    for candidates in added.values():
        for test in candidates:
            # Preserve the original literal-tautology check on newly added tests.
            for node in _walk(test.node.body):
                if isinstance(node, ast.Assert) and (
                    isinstance(node.test, ast.Constant) and node.test.value in (True, 1)
                    or isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not)
                    and isinstance(node.test.operand, ast.Constant) and node.test.operand.value is False
                ):
                    yield "tautological_assertion", test.path, node.lineno, test.name, None
