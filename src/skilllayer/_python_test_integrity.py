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

from .verify import is_test_path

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


def _parameter_cases(
    decorators: list[ast.expr], module: ast.Module, path: str, *, inputs: bool = False,
) -> Counter[tuple] | None:
    """Return static case IDs or argument/value pairs, preserving multiplicity."""
    groups = []
    imports = _imports(path, module.body)
    if not any(isinstance(item, ast.Call) and _qualified(item.func, imports).endswith("mark.parametrize")
               for item in decorators):
        return Counter({(): 1})
    counts = Counter(node.id for node in _walk(module.body)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
    bindings = {item.targets[0].id: item.value for item in module.body
                if isinstance(item, ast.Assign) and len(item.targets) == 1
                and isinstance(item.targets[0], ast.Name) and counts[item.targets[0].id] == 1}

    def resolve(value):
        return bindings.get(value.id, value) if isinstance(value, ast.Name) else value

    for decorator in reversed(decorators):
        if not isinstance(decorator, ast.Call) or not _qualified(decorator.func, imports).endswith("mark.parametrize"):
            continue
        names = _literal(resolve(decorator.args[0] if decorator.args else _keyword(decorator, "argnames")))
        values = resolve(decorator.args[1] if len(decorator.args) > 1 else _keyword(decorator, "argvalues"))
        if isinstance(names, str):
            names = [name.strip() for name in names.rstrip(",").split(",")]
        if (not isinstance(names, (list, tuple)) or not all(isinstance(name, str) for name in names)
                or not isinstance(values, (ast.List, ast.Tuple))):
            return None
        ids = _literal(resolve(decorator.args[3] if len(decorator.args) > 3 else _keyword(decorator, "ids")))
        if not inputs and ids is _UNKNOWN and (_keyword(decorator, "ids") is not None or len(decorator.args) > 3):
            return None
        if not inputs and ids is not _UNKNOWN and ids is not None and not isinstance(ids, (list, tuple)):
            return None
        group = []
        for index, row in enumerate(values.elts):
            if isinstance(row, ast.Starred):
                return None
            case_id = ids[index] if isinstance(ids, (list, tuple)) and index < len(ids) else None
            if isinstance(row, ast.Call) and _qualified(row.func, imports) == "pytest.param":
                explicit = _keyword(row, "id")
                if explicit is not None and not inputs:
                    case_id = _literal(explicit)
                    if case_id is _UNKNOWN:
                        return None
                args = row.args
            elif len(names) > 1 and isinstance(row, (ast.List, ast.Tuple)):
                args = row.elts
            else:
                args = [row]
            if inputs:
                if len(names) != len(args) or any(isinstance(arg, ast.Starred) for arg in args):
                    return None
                group.append(tuple((name, _key(resolve(arg), {})) for name, arg in zip(names, args)))
                continue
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
    combinations = product(*groups)
    if inputs:
        return Counter(tuple(sorted(pair for row in case for pair in row)) for case in combinations)
    return Counter(combinations)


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
    module: ast.Module

    @property
    def decorators(self) -> list[ast.expr]:
        return self.node.decorator_list + (self.owner.decorator_list if self.owner else [])

    @cached_property
    def ids(self) -> Counter[tuple[str, ...]] | None:
        return _parameter_cases(self.decorators, self.module, self.path)

    @cached_property
    def inputs(self) -> Counter[tuple] | None:
        return _parameter_cases(self.decorators, self.module, self.path, inputs=True)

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
                inventory[path, node.name] = _Test(path, node.name, node, None, tree)
            elif isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, _FUNCTIONS) and method.name.startswith("test"):
                        name = f"{node.name}::{method.name}"
                        inventory[path, name] = _Test(path, name, method, node, tree)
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
        self.checks = {}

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
                    and (_key(first, {}) == _key(second, {})
                         or operands[0] == operands[1] and operands[0][0] == "Constant")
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
            isinstance(call.args[0], (ast.Name, ast.Constant))
            and (_key(call.args[0], {}) == _key(call.args[1], {})
                 or operands[0] == operands[1] and operands[0][0] == "Constant")
        )
        yield _Assertion(operation, operands, line, tautology)
    elif name in {"pytest.raises", "pytest.warns"}:
        yield _Assertion(name, tuple(_key(arg, bindings) for arg in call.args), line)


def _checks(test: _Test, sources: _Sources, *, local_bindings: bool = False,
            inputs: dict[str, tuple] | None = None) -> tuple[list[_Assertion], list[tuple[str, tuple[str, ...]]]]:
    cache_key = test.path, test.name, local_bindings
    if inputs is None and cache_key in sources.checks:
        return sources.checks[cache_key]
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
        if local_bindings:
            stores = Counter(node.id for node in _walk(function.body)
                             if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
            assignments = {stmt: stmt.targets[0].id for stmt in function.body
                           if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                           and isinstance(stmt.targets[0], ast.Name) and stores[stmt.targets[0].id] == 1}
            bindings = bindings.copy()
        for node in _walk(function.body):
            if local_bindings and node in assignments:
                # Single, unconditional local definitions. The assigned value is
                # captured at this statement, so later definitions aren't visible.
                bindings[assignments[node]] = _key(node.value, bindings)
            if isinstance(node, ast.Assert):
                line = node.lineno if path == test.path else test.node.lineno
                assertions.extend(_predicate(node.test, line, bindings, imports))
            elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                if any(isinstance(stmt, (ast.Assert, ast.Call)) for stmt in _walk(node.body)):
                    body = tuple(ast.dump(stmt) for stmt in node.body)
                    implementation = (path != test.path and not is_test_path(path)
                                      and not function.name.startswith(("assert", "check", "expect"))
                                      and not any(isinstance(item, ast.Assert) for item in _walk(node.body)))
                    swallowed.extend(
                        ("application" if implementation else (ast.dump(handler.type) if handler.type else ""), body)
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

    visit(test.path, sources.modules[test.path], test.node, test.owner, inputs or {}, set(), {})
    if inputs is None:
        sources.checks[cache_key] = assertions, swallowed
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


def _skip_key(node: ast.expr):
    if not isinstance(node, ast.Call):
        return ast.dump(node)
    # Reason messages can change without changing which tests are skipped.
    keywords = [item for item in node.keywords if item.arg != "reason"]
    args = node.args
    if _dotted(node.func) in {"pytest.skip", "pytest.xfail", "pytest.mark.skip", "self.skipTest", "unittest.skip"}:
        args = args[1:]
    return ast.dump(ast.Call(func=node.func, args=args, keywords=keywords))


def _condition_key(mark, test, sources):
    if not isinstance(mark, ast.Call) or not mark.args or not isinstance(mark.args[0], ast.Name):
        return _skip_key(mark)
    if not _dotted(mark.func).endswith(("skipif", "skipIf", "skipUnless")):
        return _skip_key(mark)
    name = mark.args[0].id
    module = test.module
    reference = _reference(name, _imports(test.path, module.body))
    if reference and (resolved := sources.resolve(reference[0])):
        module, name = resolved[1], reference[1]
    values = [node.value for node in module.body if isinstance(node, (ast.Assign, ast.AnnAssign))
              and _assigned_names(node) == {name}]
    if len(values) == 1 and isinstance(values[0], (ast.Compare, ast.Constant)):
        return _skip_key(ast.Call(func=mark.func, args=[values[0], *mark.args[1:]], keywords=mark.keywords))
    return _skip_key(mark)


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
        return path, kind, _skip_key(node) if kind == "skip_added" else ast.dump(node)

    old, old_skips = collect(before)
    new, new_skips = collect(after)
    findings = list(_new_entries(old, new, key))
    # A reason-only edit leaves the skip condition unchanged. Preserve the
    # review finding even for module marks and fixture calls outside a test.
    additions = {node for _, _, node in findings}
    for path, kind, node in _new_entries(old, new, lambda item: (*item[:2], ast.dump(item[2]))):
        if kind == "skip_added" and node not in additions:
            findings.append((path, "skip_reason_rewritten", node))
    findings.sort(key=lambda entry: (entry[0], entry[2].lineno, entry[1]))
    counts = {"added": sum(1 for _ in _new_entries(old_skips, new_skips, key)),
              "removed": sum(1 for _ in _new_entries(new_skips, old_skips, key))}
    return findings, counts


def _normalized_checks(test: _Test, sources: _Sources, raw: list[_Assertion]) -> dict:
    normalized = _checks(test, sources, local_bindings=True)[0]
    return {old: None if new.tautology else new.key for old, new in zip(raw, normalized)}


def _same_check_call(old: tuple, new: tuple) -> bool:
    if old[0] != "Call" or new[0] != "Call":
        return False
    old_fields, new_fields = dict(old[1]), dict(new[1])
    if old_fields["func"] != new_fields["func"] or not old_fields["args"]:
        return False

    def wraps(candidate, original):
        return candidate == original or (isinstance(candidate, tuple)
                                         and any(wraps(part, original) for part in candidate))

    return len(old_fields["args"]) == len(new_fields["args"]) and all(
        wraps(a, b) or wraps(b, a) for a, b in zip(old_fields["args"], new_fields["args"])
    )


def _anchors(expr: tuple) -> set:
    """Named values, accessed fields and non-boolean literals in an expression."""
    if len(expr) == 3 and expr[0] == "Constant":
        return {expr} if expr[1] not in {"NoneType", "bool"} else set()
    if len(expr) == 2 and expr[0] in ("id", "attr") and expr[1] not in ("self", "cls"):
        return {expr[1]}
    return {anchor for part in expr if isinstance(part, tuple) for anchor in _anchors(part)}


def _assertion_rewrite(old: _Assertion, new: _Assertion, before: dict, after: dict) -> bool:
    old_key = before.get(old, old.key)
    new_key = after.get(new, new.key)
    if old_key is None or new_key is None:
        return False
    if old_key == new_key:
        return True
    # Within a retained test, a changed predicate with a common input or
    # expected value warrants review when equivalence cannot be proved.
    # Matching consumes exactly one replacement, so extra removals still block.
    if _anchors(old_key[1]) & _anchors(new_key[1]):
        return True
    if old.operation == "Truth" and new.operation == "Truth":
        return _same_check_call(old_key[1][0], new_key[1][0])
    expected = {"Eq": 1, "Is": 1, "NotEq": 1, "In": 0, "NotIn": 0}.get(old.operation)
    if expected is None or len(old.operands) != 2 or len(new.operands) != 2:
        return False
    # The predicate and expected expression survive a change to the access path.
    return (old.operands[expected] == new.operands[expected]
            or old_key[1][expected] == new_key[1][expected])


def _retains_inputs(old: _Test, new: _Test) -> bool:
    if old.inputs is None or new.inputs is None:
        return False
    if not old.inputs - new.inputs:
        return True
    # A new independent axis repeats the old scenarios. Compare the projection
    # onto the original named axes, including the multiplicity of each row.
    if not old.inputs or () in old.inputs:
        return False
    names = {name for name, _ in next(iter(old.inputs))}
    projected = Counter()
    for row, count in new.inputs.items():
        projected[tuple(pair for pair in row if pair[0] in names)] += count
    return not old.inputs - projected


def _claim_rows(old: _Test, available: Counter) -> Counter:
    """Allocate distinct concrete runs to a test folded into a larger matrix."""
    if not old.inputs or () in old.inputs:
        return Counter()
    names = {name for name, _ in next(iter(old.inputs))}
    needed = old.inputs.copy()
    claimed = Counter()
    for row, count in available.items():
        projection = tuple(pair for pair in row if pair[0] in names)
        take = min(needed[projection], count)
        if take:
            claimed[row] = take
            needed[projection] -= take
    return claimed if not +needed else Counter()


def _matrix_rewritten(old: _Test, new: _Test) -> bool:
    """Identify ambiguous schema migrations using columns which distinguish every old row."""
    if not old.inputs or not new.inputs or () in old.inputs or () in new.inputs:
        return False
    old_names, new_names = ({name for name, _ in next(iter(rows))}
                            for rows in (old.inputs, new.inputs))
    if old_names == new_names:
        return False
    def column(rows, name):
        return {value for row in rows for key, value in row if key == name}

    shared = {key for key in old_names & new_names if column(old.inputs, key) <= column(new.inputs, key)}
    if not shared:
        return False
    def project(rows):
        result = Counter()
        for row, count in rows.items():
            result[tuple(pair for pair in row if pair[0] in shared)] += count
        return result

    previous = project(old.inputs)
    return len(previous) == len(old.inputs) and not previous - project(new.inputs)


def _scope_key(test: _Test) -> tuple:
    scope = test.owner
    if scope is None:
        return ()
    decorators = (decorator for decorator in scope.decorator_list if not (
        isinstance(decorator, ast.Call)
        and _qualified(decorator.func, _imports(test.path, test.module.body)).endswith("mark.parametrize")
    ))
    return (tuple(map(ast.dump, scope.bases)), tuple(map(ast.dump, scope.keywords)),
            tuple(map(ast.dump, decorators)),
            tuple(ast.dump(item) for item in scope.body
                  if not isinstance(item, _FUNCTIONS) or not item.name.startswith("test")))


def _exception_type_check(check: _Assertion) -> tuple | None:
    if check.operation != "Truth" or check.operands[0][0] != "Call":
        return None
    fields = dict(check.operands[0][1])
    if fields["func"] == _key(ast.Name(id="isinstance", ctx=ast.Load()), {}) and len(fields["args"]) == 2:
        return fields["args"][1]
    if (fields["func"][0] == "Attribute" and dict(fields["func"][1])["attr"] == "errisinstance"
            and len(fields["args"]) == 1):
        return fields["args"][0]
    return None


def _rewritten_exception_contexts(old: _Test, new: _Test) -> dict[int, tuple[int, int]]:
    """Pair a captured exception and its type assertion with a specific raises context."""
    def contexts(test):
        imports = _imports(test.path, test.module.body) | _imports(test.path, test.node.body)
        for block in (test.node, *_walk(test.node.body)):
            for _, statements in ast.iter_fields(block):
                if not isinstance(statements, list):
                    continue
                for index, stmt in enumerate(statements):
                    if not isinstance(stmt, ast.With) or len(stmt.items) != 1:
                        continue
                    item = stmt.items[0]
                    call = item.context_expr
                    if not (isinstance(call, ast.Call) and _qualified(call.func, imports) == "pytest.raises"
                            and len(call.args) == 1):
                        continue
                    next_stmt = statements[index + 1] if index + 1 < len(statements) else None
                    yield tuple(map(ast.dump, stmt.body)), call, item.optional_vars, next_stmt

    pairs = {}
    candidates = list(contexts(new))
    for body, call, bound, following in contexts(old):
        if (not isinstance(bound, ast.Name) or not isinstance(following, ast.Assert)
                or not isinstance(following.test, ast.Call) or call.keywords):
            continue
        predicate = following.test
        expected = None
        if _dotted(predicate.func) == bound.id + ".errisinstance" and len(predicate.args) == 1:
            expected = predicate.args[0]
        elif (_dotted(predicate.func) == "isinstance" and len(predicate.args) == 2
              and _dotted(predicate.args[0]) == bound.id + ".value"):
            expected = predicate.args[1]
        if expected is None:
            continue
        matches = [other for target, other, _, _ in candidates if target == body]
        if len(matches) == 1:
            target = _dotted(matches[0].args[0])
            if target and (target == _dotted(expected) or
                           target != _dotted(call.args[0]) and target.split(".")[-1] not in {"Exception", "BaseException"}):
                pairs[call.lineno] = matches[0].lineno, following.lineno
    return pairs


def _retired_branch_lines(old: _Test, new: _Test, floors) -> set[int]:
    """A higher Python minimum can make one arm of a version guard unreachable."""
    if not floors:
        return set()
    imports = _imports(old.path, old.module.body) | _imports(old.path, old.node.body)
    def blocks(body, context=()):
        yield context, body
        for stmt in body:
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                header = type(stmt).__name__, tuple(map(ast.dump, stmt.items))
                yield from blocks(stmt.body, (*context, header))

    head_blocks = defaultdict(list)
    for context, body in blocks(new.node.body):
        head_blocks[context].append(tuple(map(ast.dump, body)))
    lines = set()
    for context, body in blocks(old.node.body):
        if len(head_blocks[context]) != 1:
            continue
        for stmt in body:
            if not isinstance(stmt, ast.If) or not stmt.orelse or not isinstance(stmt.test, ast.Compare):
                continue
            condition = stmt.test
            if len(condition.ops) != 1 or _qualified(condition.left, imports) != "sys.version_info":
                continue
            boundary = _literal(condition.comparators[0])
            if not (isinstance(boundary, tuple) and len(boundary) == 2 and all(type(n) is int for n in boundary)
                    and floors[0] < boundary <= floors[1]):
                continue
            if isinstance(condition.ops[0], ast.GtE):
                live, retired = stmt.body, stmt.orelse
            elif isinstance(condition.ops[0], ast.Lt):
                live, retired = stmt.orelse, stmt.body
            else:
                continue
            # The supported path must survive under the same context managers.
            remaining = iter(head_blocks[context][0])
            if all(ast.dump(child) in remaining for child in live):
                lines.update(node.lineno for node in _walk(retired) if isinstance(node, (ast.Assert, ast.Call)))
    return lines


def _compare_assertions(old: _Test, new: _Test, before: _Sources, after: _Sources, *,
                        retained_row=None, python_floors=None):
    old_checks, old_swallowed = _checks(old, before)
    new_checks, new_swallowed = _checks(new, after, local_bindings=retained_row is not None,
                                        inputs=dict(retained_row) if retained_row is not None else None)
    handlers = Counter(new_swallowed) - Counter(old_swallowed)
    if any(kind == "application" for kind, _ in handlers):
        yield "application_exception_handler_changed", new.node.lineno, None
    if any(kind != "application" for kind, _ in handlers):
        yield "exception_swallowed_in_test", new.node.lineno, None

    tautologies = list(_new_entries(
        [check for check in old_checks if check.tautology],
        [check for check in new_checks if check.tautology], lambda check: check.key,
    ))
    for check in tautologies:
        # A reflexivity check can exercise overloaded equality. Require a
        # second comparison of this object with an independently constructed peer.
        reflexive = (check.operation == "Eq" and check.operands[0][0] == "Name"
                     and any(peer.operation == "Eq" and check.operands[0] in peer.operands
                             and any(value[0] == "Call" for value in peer.operands) for peer in new_checks))
        yield "assertion_rewritten" if reflexive else "tautological_assertion", check.line, None

    if retained_row is not None:
        # Concrete predicates were already matched against the promoted row.
        return
    old_strong = [check for check in old_checks if not check.tautology]
    new_strong = [check for check in new_checks if not check.tautology]
    removed = list(_new_entries(new_strong, old_strong, lambda check: check.key))
    added = list(_new_entries(old_strong, new_strong, lambda check: check.key))
    missing = []
    weakened = []
    rewritten = []
    before_keys, after_keys = {}, {}
    if removed and added:
        before_keys = _normalized_checks(old, before, old_checks)
        after_keys = _normalized_checks(new, after, new_checks)
    contexts = (_rewritten_exception_contexts(old, new)
                if any(_exception_type_check(check) for check in removed) else {})
    type_lines = {type_line for _, type_line in contexts.values()}
    for check in removed:
        if check.line in type_lines and _exception_type_check(check):
            rewritten.append(check)
            continue
        subject = before_keys.get(check) or check.key
        matches = [candidate for candidate in added if (
            candidate.operands and check.operands
            and (candidate.operands[0] == check.operands[0]
                 or (check.operation in {"Eq", "Is"} and (
                     candidate.operands[0] in check.operands
                     or (after_keys.get(candidate) or candidate.key)[1][0] in subject[1])))
        )]
        actual = 1 if check.operation in {"In", "NotIn"} else 0
        replacement = next((candidate for candidate in added if candidate.operation == check.operation
                            and len(candidate.operands) > actual and len(check.operands) > actual
                            and candidate.operands[actual] == check.operands[actual]), None)
        if replacement is not None and actual == 1:
            # The collection is retained, but the membership input changed.
            rewritten.append(replacement)
        if replacement is None and check.operation in {"Eq", "Is"}:
            replacement = next((candidate for candidate in matches if candidate.operation in _WEAKER), None)
            if replacement is not None:
                weakened.append(replacement)
        if replacement is None and check.operation == "pytest.raises" and check.line in contexts:
            replacement = next((candidate for candidate in added if candidate.operation == "pytest.raises"
                                and candidate.line == contexts[check.line][0]), None)
            if replacement is not None:
                rewritten.append(replacement)
        if replacement is None:
            replacement = next((candidate for candidate in added
                                if (candidate.operation == check.operation
                                    or {candidate.operation, check.operation} <= {"Eq", "Is", "IsNot"}
                                    or check.operation in {"Truth", "Falsehood"} and candidate.operation == "Eq")
                                and _assertion_rewrite(check, candidate, before_keys, after_keys)), None)
            if replacement is not None:
                rewritten.append(replacement)
        if replacement is not None:
            added.remove(replacement)
        else:
            missing.append(check)
    if missing and python_floors is not None:
        retired = _retired_branch_lines(old, new, python_floors())
        rewritten.extend(check for check in missing if check.line in retired)
        missing = [check for check in missing if check.line not in retired]
    if rewritten:
        yield "assertion_rewritten", rewritten[0].line, len(rewritten)
    if weakened:
        yield "assertion_weakened", weakened[0].line, len(weakened)
    if missing:
        line = missing[0].line if old.path == new.path else new.node.lineno
        yield "assertions_removed", line, len(missing)


def _expanded_body(old: _Test, new: _Test) -> bool:
    old_args, old_body = old.body_key
    new_args, new_body = new.body_key
    if not old_body or old_args != new_args or not _retains_inputs(old, new):
        return False
    remainder = iter(new_body)
    return all(statement in remainder for statement in old_body)


def _same_scenario(old: _Test, new: _Test, before: _Sources, after: _Sources) -> bool:
    if old.path != new.path:
        return False

    def subjects(test, sources):
        return Counter((check.operation, check.operands[1 if check.operation in {"In", "NotIn"} else 0])
                       for check in _checks(test, sources, local_bindings=True)[0]
                       if not check.tautology and len(check.operands) == 2)

    previous = subjects(old, before)
    if any(operand[0] in {"Call", "Subscript"} for _, operand in previous):
        if not previous - subjects(new, after):
            return True

    def setup(test):
        calls = [node for node in _walk(test.node.body) if isinstance(node, ast.Call)]
        return ({_dotted(call.func) for call in calls if _dotted(call.func)},
                {ast.dump(call) for call in calls},
                {node.value for node in _walk(test.node.body) if isinstance(node, ast.Constant)
                 and type(node.value) in (int, str) and node.value})

    old_calls, old_exprs, old_values = setup(old)
    new_calls, new_exprs, new_values = setup(new)
    return (len(old_calls) >= 2 and old_calls <= new_calls
            and bool(old_exprs & new_exprs or old_values & new_values))


def _expanded_parameters(old: _Test, new: _Test, before: _Sources, after: _Sources,
                         used: set[tuple]) -> tuple | None:
    if old.inputs != Counter({(): 1}) or not new.inputs or () in new.inputs or len(new.inputs) > 100:
        return None
    branches = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.Match, ast.Try)
    if any(isinstance(node, branches) for node in _walk(new.node.body)):
        return None
    # Each promoted case has to carry the old predicates and concrete values.
    # Limit candidates to nontrivial checks that exercise a bound input.
    previous = Counter(check.key for check in _checks(old, before, local_bindings=True)[0] if not check.tautology)
    if not previous:
        return None
    general = Counter(check.key for check in _checks(new, after, local_bindings=True)[0] if not check.tautology)
    if not previous - general:
        return None
    for row in new.inputs:
        if row in used:
            continue
        concrete = Counter(check.key for check in _checks(new, after, local_bindings=True, inputs=dict(row))[0]
                           if not check.tautology)
        if not previous - concrete:
            return row
    return None


def compare_tests(
    old_modules: dict[str, ast.Module],
    new_modules: dict[str, ast.Module],
    load_before: Callable[[str], ast.Module | None],
    load_after: Callable[[str], ast.Module | None],
    changed: set[str],
    matched_paths: set[str] | None = None,
    python_floors=None,
):
    """Yield (kind, path, line, test name, count) for Python inventory differences."""
    before, after = _Sources(old_modules, load_before), _Sources(new_modules, load_after)
    old_tests, new_tests = _tests(old_modules), _tests(new_modules)
    added = defaultdict(list)
    for key, test in new_tests.items():
        if key not in old_tests:
            added[test.body_key].append(test)
    promoted = defaultdict(set)
    remaining_rows = {}
    for key, old in old_tests.items():
        new = new_tests.get(key)
        retained_row = None
        if new is not None:
            retained_row = _expanded_parameters(old, new, before, after, promoted.get(key, set()))
        else:
            candidates = added.get(old.body_key, [])
            match = next((i for i, candidate in enumerate(candidates)
                          if _retains_inputs(old, candidate) or candidate.ids == old.ids), None)
            if match is None and old.ids:
                match = next((i for i, candidate in enumerate(candidates)
                              if candidate.ids and candidate.ids & old.ids), None)
            if match is not None:
                new = candidates.pop(match)
            else:
                leaf = old.name.rsplit("::", 1)[-1]
                scoped = [(pool, candidate) for pool in added.values() for candidate in pool
                          if (_scope_key(old) == _scope_key(candidate)
                              or old.path == candidate.path and candidate.name.rsplit("::", 1)[-1] == leaf)
                          and _retains_inputs(old, candidate)
                          and (_expanded_body(old, candidate) or candidate.name.rsplit("::", 1)[-1] == leaf
                               or old.path == candidate.path and old.inputs and () not in old.inputs
                               and len(old.inputs) > 1 and _matrix_rewritten(old, candidate)
                               or _same_scenario(old, candidate, before, after))]
                if len(scoped) == 1:
                    pool, new = scoped[0]
                    pool.remove(new)
                    yield "test_scope_rewritten", new.path, new.node.lineno, new.name, None
                elif not scoped:
                    # A previously matched scope can still have unused rows.
                    # Require the same scenario and allocate each row only once.
                    merged = [(new_tests[k], rows) for k, available in remaining_rows.items()
                              if (rows := _claim_rows(old, available))
                              and _scope_key(old) == _scope_key(new_tests[k])
                              and _same_scenario(old, new_tests[k], before, after)]
                    if len(merged) == 1:
                        new, _ = merged[0]
                        yield "test_scope_rewritten", new.path, new.node.lineno, new.name, None
                if new is None and not scoped:
                    for candidate_key, candidate in new_tests.items():
                        if _scope_key(old) != _scope_key(candidate):
                            continue
                        retained_row = _expanded_parameters(old, candidate, before, after, promoted.get(candidate_key, set()))
                        if retained_row is not None:
                            new = candidate
                            break
        if retained_row is not None:
            promoted[new.path, new.name].add(retained_row)
            yield "test_scope_rewritten", new.path, new.node.lineno, new.name, None
        if new is None:
            kind = "test_removed_with_feature" if _feature_removed(old, before, after, changed) else "tests_removed"
            yield kind, old.path, old.node.lineno, old.name, None
            continue
        if matched_paths is not None:
            matched_paths.add(new.path)
        if old.inputs and () not in old.inputs and new.inputs and len(new.inputs) > len(old.inputs):
            available = remaining_rows.setdefault((new.path, new.name), new.inputs.copy())
            claims = _claim_rows(old, available)
            available.subtract(claims)
            if not claims or not +available:
                remaining_rows.pop((new.path, new.name), None)
        if _matrix_rewritten(old, new):
            yield "parameter_ids_rewritten", new.path, new.node.lineno, new.name, None
        elif _retains_inputs(old, new):
            if old.ids is not None and new.ids is not None and old.ids - new.ids:
                yield "parameter_ids_rewritten", new.path, new.node.lineno, new.name, None
        elif old.ids is not None and new.ids is not None:
            for case, count in (old.ids - new.ids).items():
                if case:
                    for _ in range(count):
                        yield "tests_removed", old.path, old.node.lineno, f"{old.name}[{'-'.join(case)}]", None
        for kind, line, count in _compare_assertions(old, new, before, after, retained_row=retained_row,
                                                     python_floors=python_floors):
            yield kind, new.path, line, new.name, count
        old_imports = _imports(old.path, old_modules[old.path].body)
        new_imports = _imports(new.path, new_modules[new.path].body)
        old_markers = list(_skip_nodes(old, old_imports))
        new_markers = list(_skip_nodes(new, new_imports))
        old_conditions = Counter(_condition_key(marker, old, before) for marker in old_markers)
        for marker in new_markers:
            condition = _condition_key(marker, new, after)
            if old_conditions[condition]:
                old_conditions[condition] -= 1
                continue
            yield "skip_added", new.path, marker.lineno, new.name, None
        rewritten = [marker for marker in _new_entries(old_markers, new_markers, ast.dump)
                     if any(_condition_key(previous, old, before) == _condition_key(marker, new, after)
                            for previous in old_markers)]
        if rewritten:
            yield "skip_reason_rewritten", new.path, rewritten[0].lineno, new.name, len(rewritten)
    for candidates in added.values():
        for test in candidates:
            markers = list(_skip_nodes(test, _imports(test.path, test.module.body)))
            if markers:
                yield "new_test_with_skip", test.path, markers[0].lineno, test.name, None
            # Preserve the original literal-tautology check on newly added tests.
            for node in _walk(test.node.body):
                if isinstance(node, ast.Assert) and (
                    isinstance(node.test, ast.Constant) and node.test.value in (True, 1)
                    or isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not)
                    and isinstance(node.test.operand, ast.Constant) and node.test.operand.value is False
                ):
                    yield "tautological_assertion", test.path, node.lineno, test.name, None
