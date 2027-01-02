"""Static Python test inventories and assertion comparisons for the integrity check."""
from __future__ import annotations

import ast
import copy
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import cached_property
from itertools import product
from operator import eq, ge, gt, le, lt, ne
from pathlib import PurePosixPath
from typing import Callable, Iterator

from ._snapshot_integrity import _classify as _classify_expected_output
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


@dataclass(frozen=True)
class _ParameterRow:
    values: tuple
    labels: tuple[str, ...] | None


def _parameter_cases(decorators, module, path):
    """Expand literal decorator axes in pytest order. IDs and values stay paired."""
    groups = []
    imports = _imports(path, module.body)
    axes = [d for d in reversed(decorators) if isinstance(d, ast.Call)
            and _qualified(d.func, imports).endswith("mark.parametrize")]
    if not axes:
        return [_ParameterRow((), ())]
    counts = Counter(node.id for node in _walk(module.body)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
    bindings = {item.targets[0].id: item.value for item in module.body
                if isinstance(item, ast.Assign) and len(item.targets) == 1
                and isinstance(item.targets[0], ast.Name) and counts[item.targets[0].id] == 1}

    def resolve(value):
        return bindings.get(value.id, value) if isinstance(value, ast.Name) else value

    for decorator in axes:
        names = _literal(resolve(decorator.args[0] if decorator.args else _keyword(decorator, "argnames")))
        values = resolve(decorator.args[1] if len(decorator.args) > 1 else _keyword(decorator, "argvalues"))
        if isinstance(names, str):
            names = [name.strip() for name in names.rstrip(",").split(",")]
        if (not isinstance(names, (list, tuple)) or not all(isinstance(name, str) for name in names)
                or not isinstance(values, (ast.List, ast.Tuple))):
            return None
        ids_node = decorator.args[3] if len(decorator.args) > 3 else _keyword(decorator, "ids")
        ids = _literal(resolve(ids_node)) if ids_node is not None else None
        group = []
        for index, row in enumerate(values.elts):
            if isinstance(row, ast.Starred):
                return None
            case_id = ids[index] if isinstance(ids, (list, tuple)) and index < len(ids) else None
            if ids is not None and not isinstance(ids, (list, tuple)):
                case_id = _UNKNOWN
            if isinstance(row, ast.Call) and _qualified(row.func, imports) == "pytest.param":
                explicit = _keyword(row, "id")
                if explicit is not None:
                    case_id = _literal(explicit)
                args = row.args
            elif len(names) > 1 and isinstance(row, (ast.List, ast.Tuple)):
                args = row.elts
            else:
                args = [row]
            if len(names) != len(args) or any(isinstance(arg, ast.Starred) for arg in args):
                return None
            values_row = tuple((name, resolve(arg)) for name, arg in zip(names, args))
            if case_id is None:
                labels = []
                for name, value in values_row:
                    literal = _literal(value)
                    if isinstance(literal, (str, int, float, complex, type(None))):
                        labels.append(str(literal))
                    elif isinstance(value, (ast.Tuple, ast.List, ast.Dict, ast.Set)):
                        labels.append(f"{name}{index}")
                    else:
                        break
                case_id = "-".join(labels) if len(labels) == len(args) else _UNKNOWN
            group.append((values_row, None if case_id is _UNKNOWN else str(case_id)))
        groups.append(group)
    combinations = 1
    for group in groups:
        combinations *= len(group)
        if combinations > 10_000:
            return None
    return [_ParameterRow(tuple(pair for row, _ in case for pair in row),
                          tuple(label for _, label in case) if all(label is not None for _, label in case) else None)
            for case in product(*groups)]


def _walk(nodes: list[ast.stmt], *, skip=(), heads=()) -> Iterator[ast.AST]:
    """Visit a body without attributing uncalled nested scopes to it. Nodes of a ``skip`` type are left
    out with everything under them; of a ``heads`` type (``with``), only the context expressions are
    visited, since they always run and the body may not."""
    excluded = (*_FUNCTIONS, ast.ClassDef, ast.Lambda, *skip)
    stack: list[ast.AST] = list(reversed(nodes))
    while stack:
        node = stack.pop()
        if heads and isinstance(node, heads):
            stack.extend(reversed([item.context_expr for item in node.items]))
            continue
        if not isinstance(node, excluded):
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
    def parameters(self):
        return _parameter_cases(self.decorators, self.module, self.path)

    @cached_property
    def ids(self):
        if self.parameters is None or any(row.labels is None for row in self.parameters):
            return None
        return Counter(row.labels for row in self.parameters)

    @cached_property
    def rows(self):
        if self.parameters is None:
            return None
        keys = {}
        result = []
        for row in self.parameters:
            for _, expr in row.values:
                if expr not in keys:
                    keys[expr] = _key(expr, {})
            values = tuple(sorted((name, keys[expr]) for name, expr in row.values))
            result.append((values, "-".join(row.labels) if row.labels is not None else None))
        return result

    @cached_property
    def explicit_ids(self) -> bool:
        """Whether parametrize cases carry author-given ids (``ids=`` or ``pytest.param(id=)``)."""
        for decorator in self.decorators:
            if not (isinstance(decorator, ast.Call) and _dotted(decorator.func).endswith("parametrize")):
                continue
            if len(decorator.args) > 3 or _keyword(decorator, "ids") is not None:
                return True
            values = decorator.args[1] if len(decorator.args) > 1 else _keyword(decorator, "argvalues")
            if isinstance(values, (ast.List, ast.Tuple)) and any(
                    isinstance(row, ast.Call) and _keyword(row, "id") is not None for row in values.elts):
                return True
        return False

    @cached_property
    def inputs(self):
        return Counter(key for key, _ in self.rows) if self.rows is not None else None

    @cached_property
    def import_bindings(self):
        return _import_bindings(self.path, self.module, self.node)

    @cached_property
    def expression_text(self):
        return {_key(expr, {}): ast.unparse(expr) for row in self.parameters for _, expr in row.values
                if _literal(expr) is not _UNKNOWN}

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


def _import_bindings(path, module, function):
    imports = _imports(path, module.body) | _imports(path, function.body)
    shadowed = {node.arg for node in ast.walk(function.args) if isinstance(node, ast.arg)}
    shadowed.update(node.id for node in _walk(module.body + function.body)
                    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
    result = {}
    for name, (package, symbol) in imports.items():
        qualified = ".".join(filter(None, (package, symbol)))
        if name not in shadowed and qualified and all(part.isidentifier() for part in qualified.split(".")):
            result[name] = _key(ast.parse(qualified, mode="eval").body, {})
    return result


def _retired_keyword(call, before_tree, after_tree, symbol):
    """Only a call bound to the changed definition can retire a keyword test."""
    def definition(tree):
        candidates = [node for node in tree.body if isinstance(node, _FUNCTIONS) and node.name == symbol]
        return candidates[0] if len(candidates) == 1 else None

    old, new = definition(before_tree), definition(after_tree)
    if not old or not new or new.args.kwarg is not None or any(k.arg is None for k in call.keywords):
        return False
    def keywords(fn):
        return {a.arg for a in fn.args.args + fn.args.kwonlyargs}

    if {kw.arg for kw in call.keywords} & (keywords(old) - keywords(new)):
        return True
    old_args = old.args.posonlyargs + old.args.args
    if (not new.args.vararg and len(new.args.posonlyargs + new.args.args) < len(call.args) <= len(old_args)
            and any(a.arg not in keywords(new) for a in old_args[:len(call.args)])):
        return True

    # An option value can retire while its parameter survives. Prove that
    # removing just the exercised literal branch yields the remaining body.
    arguments = {a.arg: v for a, v in zip(old_args, call.args)}
    arguments.update({kw.arg: kw.value for kw in call.keywords})
    for index, stmt in enumerate(old.body):
        if not isinstance(stmt, ast.If) or not isinstance(stmt.test, ast.Compare):
            continue
        comparison = stmt.test
        if len(comparison.ops) != 1 or not isinstance(comparison.ops[0], ast.Eq):
            continue
        left, right = comparison.left, comparison.comparators[0]
        if (isinstance(left, ast.Name) and left.id in arguments and isinstance(right, ast.Constant)
                and ast.dump(arguments[left.id]) == ast.dump(right)):
            remainder = old.body[:index] + stmt.orelse + old.body[index + 1:]
            if list(map(ast.dump, remainder)) == list(map(ast.dump, new.body)):
                return True
    return False


def _exports(tree: ast.Module) -> set[str]:
    exports = set(_imports("", tree.body))
    for node in tree.body:
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            exports.add(node.name)
    exports.update(node.id for node in _walk(tree.body) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))
    return exports


def _definition(tree: ast.Module, symbol: str) -> str | None:
    """A normalized dump of a module-level definition, or None if the module does not define it."""
    for node in tree.body:
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)) and node.name == symbol:
            return ast.dump(node, include_attributes=False)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == symbol for target in targets):
                return ast.dump(node, include_attributes=False)
    return None


def _tested_code_changed(test: _Test, before: _Sources, after: _Sources, changed: set[str],
                         follow_reexports: bool = False) -> bool:
    """Whether code the removed test exercised was edited in the same diff.

    This is the agent pattern "change the behaviour, delete the test that pinned it". A test deleted
    while the code it checked is unchanged (cleanup, duplicate, superseded scenario) is not.
    ``follow_reexports`` follows one ``from .module import name`` in a package that re-exports a name."""
    imports = _imports(test.path, before.modules[test.path].body) | _imports(test.path, test.node.body)
    for node in _walk(test.node.body):
        if isinstance(node, (ast.Attribute, ast.Call)):
            name = _dotted(node.func if isinstance(node, ast.Call) else node)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            name = node.id
        else:
            continue
        reference = _reference(name, imports)
        if not reference or not (source := before.resolve(reference[0])) or source[0] in before.modules:
            continue
        if follow_reexports and _definition(source[1], reference[1]) is None:
            package = after.resolve(reference[0])
            if not package or not source[0].endswith("/__init__.py"):
                continue
            # An explicit re-export identifies the code under test only if both
            # package versions still have that binding. A star import is ambiguous.
            moved = _imports(source[0], source[1].body).get(reference[1])
            if (not moved or not moved[1] or _definition(package[1], reference[1]) is not None
                    or _imports(package[0], package[1].body).get(reference[1]) != moved
                    or any(isinstance(stmt, ast.ImportFrom) and any(alias.name == "*" for alias in stmt.names)
                           for tree in (source[1], package[1]) for stmt in tree.body)):
                continue
            if (inner := before.resolve(moved[0])) and inner[0] not in before.modules:
                reference, source = moved, inner
        if source[0] not in changed:
            continue
        target = after.resolve(reference[0])
        if target is None:
            continue  # the whole module went away: that is the removed-with-feature case
        old_definition = _definition(source[1], reference[1])
        new_definition = _definition(target[1], reference[1])
        if old_definition is not None and new_definition is not None and old_definition != new_definition:
            return True
    return False


_IMPORTED_BY_NAME = {".py", ".pyi", ".pyx", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"}
_PYTEST_FIXTURES = {"self", "cls", "tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory", "monkeypatch", "capsys",
                    "capfd", "capsysbinary", "capfdbinary", "caplog", "recwarn", "request", "subtests"}


class OldLine(int):
    """A line number of the file before the change; a report has to say so."""


def names_a_file(words: set[str], text: str, paths) -> bool:
    """Whether a test file mentions one of ``paths``: a file name in its text (``scripts/tool.py``), or the name
    of a module as a word (``import tool``, ``"scripts.tool.go"``, ``require("./tool")``)."""
    for path in map(PurePosixPath, paths):
        module = path.parent.name if path.stem in {"__init__", "index"} else path.stem
        if path.name in text or path.suffix in _IMPORTED_BY_NAME and module in words:
            return True
    return False


def _kept_code_kind(test: _Test, before: _Sources, touched) -> str:
    """How to word the removal of a test whose code was not seen to change. "Unchanged" is a claim: it needs
    code the test was seen to use, no changed file mentioned anywhere in the test file, and no fixture from
    another file that could bring one in."""
    module = before.modules[test.path]
    imports = _imports(test.path, module.body) | _imports(test.path, test.node.body)
    seen = False
    for node in _walk(test.node.body):
        name = (_dotted(node.func if isinstance(node, ast.Call) else node)
                if isinstance(node, (ast.Attribute, ast.Call)) else node.id if isinstance(node, ast.Name) else "")
        reference = _reference(name, imports)
        source = before.resolve(reference[0]) if reference else None
        seen = seen or bool(source) and source[0] not in before.modules
    if seen and touched:
        spelled = [value for node in ast.walk(module) for _, value in ast.iter_fields(node) if isinstance(value, str)]
        known = (_PYTEST_FIXTURES | {name for row in test.inputs or () for name, _ in row}
                 | {node.name for node in ast.walk(module) if isinstance(node, _FUNCTIONS)})
        arguments = test.node.args
        foreign = {arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)} - known
        seen = not foreign and not names_a_file(
            {word for value in spelled for word in re.findall(r"\w+", value)}, "\n".join(spelled), touched)
    return "test_removed_code_unchanged" if seen else "test_removed_code_unknown"


def _feature_removed(test: _Test, before: _Sources, after: _Sources, changed: set[str]) -> bool:
    imports = _imports(test.path, before.modules[test.path].body) | _imports(test.path, test.node.body)
    references = set()
    calls = defaultdict(list)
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
                if (isinstance(node, ast.Call) and name.split(".")[0] in test.import_bindings
                        and _qualified(node.func, imports) == ".".join(reference)):
                    calls[reference].append(node)
    if not references:
        return False
    retired_calls = []
    for module, symbol in references:
        source = before.resolve(module)
        target = after.resolve(module)
        if source[0] not in changed:
            return False
        if target is not None and symbol in _exports(target[1]):
            tested = calls[module, symbol]
            if tested and all(_retired_keyword(call, source[1], target[1], symbol) for call in tested):
                retired_calls.extend(tested)
                continue
            return False
        # A symbol reappearing in another edited module may have moved with the feature.
        if any(symbol in _exports(tree) for path in changed - {source[0]} if (tree := after.load(path))):
            return False
    if retired_calls:
        # An option-specific test can also check a still-live behavior. Only
        # waive checks which actually depend on a call exercising that option.
        rows = _scenario_rows(test)
        if not rows:
            return False
        for (row, _), (_, checks) in zip(test.rows, rows):
            keys = {_key(call, test.import_bindings | dict(row)) for call in retired_calls}
            if not checks or any(not _contains_expr(predicate, keys) for _, predicate in checks):
                return False
    return True


def _contains_expr(expr, targets):
    return expr in targets or any(_contains_expr(part, targets) for part in expr if isinstance(part, tuple))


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


_COMPARISONS = {"Eq": eq, "NotEq": ne, "Lt": lt, "LtE": le, "Gt": gt, "GtE": ge,
                "In": lambda a, b: a in b, "NotIn": lambda a, b: a not in b}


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
    elif name in {"pytest.raises", "pytest.warns", "pytest.RaisesGroup", "pytest.RaisesExc"}:
        yield _Assertion(name, tuple(_key(arg, bindings) for arg in call.args), line)


def _statement_key(stmt: ast.stmt) -> str:
    """A statement's dump with ``raise E()`` and ``raise E`` spelled the same."""
    if not any(isinstance(node, ast.Raise) for node in ast.walk(stmt)):
        return ast.dump(stmt)
    stmt = copy.deepcopy(stmt)
    for node in ast.walk(stmt):
        if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                and not node.exc.args and not node.exc.keywords):
            node.exc = node.exc.func
    return ast.dump(stmt)


_VISIT_BUDGET = 300  # helper visits per test; a safety net for very large call graphs


def _checks(test: _Test, sources: _Sources, *, local_bindings: bool = False,
            unconditional: bool = False) -> tuple[list[_Assertion], list[tuple[str, tuple[str, ...]]]]:
    cache_key = test.path, test.name, local_bindings, unconditional
    if cache_key in sources.checks:
        return sources.checks[cache_key]
    assertions: list[_Assertion] = []
    swallowed: list[tuple[str, tuple[str, ...]]] = []
    budget = [_VISIT_BUDGET]

    def visit(path: str, tree: ast.Module, function: _Function, owner: ast.ClassDef | None,
              bindings: dict[str, tuple], active: set[int], enclosing: dict[str, _Function]) -> None:
        if id(function) in active or len(active) >= 8 or budget[0] <= 0:
            return
        budget[0] -= 1
        active = active | {id(function)}
        # Calls are followed out of tests and test helpers. Code under test is read one level deep
        # (its own asserts and swallowed errors), not through everything it calls: on a large
        # project that walk is exponential.
        follow = path == test.path or is_test_path(path)
        local = {node.name: node for node in function.body if isinstance(node, _FUNCTIONS)}
        helpers = {node.name: node for node in tree.body if isinstance(node, _FUNCTIONS)} | enclosing | local
        methods = {node.name: node for node in owner.body if isinstance(node, _FUNCTIONS)} if owner else {}
        imports = _imports(path, tree.body) | _imports(path, function.body)
        bindings = _import_bindings(path, tree, function) | bindings
        if local_bindings:
            stores = Counter(node.id for node in _walk(function.body)
                             if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
            assignments = {stmt: stmt.targets[0].id for stmt in function.body
                           if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                           and isinstance(stmt.targets[0], ast.Name) and stores[stmt.targets[0].id] == 1}
            bindings = bindings.copy()
        duplicates = set()
        for parent in (function, *_walk(function.body)):
            for _, statements in ast.iter_fields(parent):
                if not isinstance(statements, list):
                    continue
                seen = set()
                for stmt in statements:
                    if isinstance(stmt, ast.Assert):
                        signature = ast.dump(stmt)
                        if signature in seen:
                            duplicates.add(stmt)
                        seen.add(signature)
                    else:
                        seen.clear()
        # Prune before following helpers: their source line alone cannot say
        # whether the call that reached them was unconditional. Code under test keeps
        # its own branches: its asserts are part of the behaviour, not the test's evidence.
        pruned = unconditional and follow
        for node in _walk(function.body, skip=_CONDITIONAL if pruned else (),
                          heads=(ast.With, ast.AsyncWith) if pruned else ()):
            if local_bindings and node in assignments:
                # Single, unconditional local definitions. The assigned value is
                # captured at this statement, so later definitions aren't visible.
                bindings[assignments[node]] = _key(node.value, bindings)
            if isinstance(node, ast.Assert) and node not in duplicates:
                line = node.lineno if path == test.path else test.node.lineno
                assertions.extend(_predicate(node.test, line, bindings, imports))
            elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                if any(isinstance(stmt, (ast.Assert, ast.Call)) for stmt in _walk(node.body)):
                    body = tuple(_statement_key(stmt) for stmt in node.body)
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
                if not follow:
                    continue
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


def _parametrize_cases(decorator: ast.Call, imports: dict[str, tuple[str, str]]):
    """(argument names, [(case values, case-level skip marks)]) of a literal parametrize decorator, or None."""
    names_node = decorator.args[0] if decorator.args else _keyword(decorator, "argnames")
    values_node = decorator.args[1] if len(decorator.args) > 1 else _keyword(decorator, "argvalues")
    if not isinstance(values_node, (ast.List, ast.Tuple)):
        return None
    if isinstance(names_node, ast.Constant) and isinstance(names_node.value, str):
        names = tuple(name.strip() for name in names_node.value.split(",") if name.strip())
    elif isinstance(names_node, (ast.List, ast.Tuple)) and all(
            isinstance(item, ast.Constant) and isinstance(item.value, str) for item in names_node.elts):
        names = tuple(item.value for item in names_node.elts)
    else:
        return None
    cases = []
    for element in values_node.elts:
        if isinstance(element, ast.Call) and _qualified(element.func, imports) == "pytest.param":
            values, marks = element.args, list(_skip_marks(_keyword(element, "marks"), imports))
        elif len(names) > 1 and isinstance(element, (ast.Tuple, ast.List)):
            values, marks = element.elts, []
        else:
            values, marks = [element], []
        cases.append((tuple(ast.dump(value) for value in values), marks))
    return names, cases


def _new_case_skip(old: "_Test", new: "_Test", marker: ast.expr) -> bool:
    """The skip sits on a parametrize case the change added, and every case the test ran before still runs
    without a skip: coverage added for some environments, not coverage lost. It needs a look, like a new
    test with a skip, but it does not skip a baseline case."""
    def parametrized(test):
        imports = _imports(test.path, test.module.body)
        decorators = test.node.decorator_list + (test.owner.decorator_list if test.owner is not None else [])
        found = []
        for decorator in decorators:
            if isinstance(decorator, ast.Call) and _qualified(decorator.func, imports) == "pytest.mark.parametrize":
                parsed = _parametrize_cases(decorator, imports)
                if parsed is None:
                    return None
                found.append(parsed)
        return found

    old_sets, new_sets = parametrized(old), parametrized(new)
    if old_sets is None or new_sets is None:
        return False
    for names, cases in new_sets:
        case = next((key for key, marks in cases if any(mark is marker for mark in marks)), None)
        if case is None:
            continue
        previous = [key_marks for old_names, old_cases in old_sets if old_names == names for key_marks in old_cases]
        if any(key == case for key, _ in previous):
            return False  # a case the test already had is now skipped
        running = Counter(key for key, marks in cases if not marks)
        needed = Counter(key for key, marks in previous if not marks)
        # Without an earlier decorator of these names the old test was one case of this dimension.
        return bool(running) and not needed - running
    return False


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


def _skip_reason(mark: ast.Call) -> str | None:
    for keyword in mark.keywords:
        if keyword.arg in {"reason", "msg"}:
            return ast.dump(keyword.value)
    if _dotted(mark.func).endswith(("skipIf", "skipUnless")) and len(mark.args) > 1:
        return ast.dump(mark.args[1])
    return None


def _always_true(condition: ast.expr) -> bool:
    """A literal that makes a conditional skip unconditional. Strings are pytest's old
    evaluated conditions, so only a literal "True" or "1" counts."""
    if not isinstance(condition, ast.Constant):
        return False
    if isinstance(condition.value, str):
        return condition.value.strip() in {"True", "1"}
    return bool(condition.value)


def _condition_rewritten(old_mark: ast.expr, new_mark: ast.expr) -> bool:
    """The same conditional skip with the same stated reason and a different condition, such as
    a check moved from ``escape.__module__`` to ``_escape_inner.__module__``. It still needs a
    look, but it does not add a skip. A condition rewritten to a literal true does."""
    if not (isinstance(old_mark, ast.Call) and isinstance(new_mark, ast.Call)
            and old_mark.args and new_mark.args):
        return False
    family = _dotted(old_mark.func).rsplit(".", 1)[-1]
    if family not in {"skipif", "skipIf", "skipUnless", "xfail"} or _dotted(new_mark.func).rsplit(".", 1)[-1] != family:
        return False
    if family == "xfail":  # strict, raises and run must stay as they were
        others = lambda mark: sorted(ast.dump(item) for item in mark.keywords if item.arg != "reason")
        if len(old_mark.args) != 1 or len(new_mark.args) != 1 or others(old_mark) != others(new_mark):
            return False
    reason = _skip_reason(old_mark)
    return reason is not None and reason == _skip_reason(new_mark) and not _always_true(new_mark.args[0])


def _version_bounds(condition: ast.expr):
    """The condition with every ``sys.version_info <op> (x, y)`` bound masked, and the bounds."""
    tree = copy.deepcopy(condition)
    bounds = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Compare) and len(node.ops) == 1 and _dotted(node.left) == "sys.version_info"
                and isinstance(node.comparators[0], ast.Tuple) and node.comparators[0].elts
                and all(isinstance(item, ast.Constant) and type(item.value) is int
                        for item in node.comparators[0].elts)):
            bounds.append((type(node.ops[0]), tuple(item.value for item in node.comparators[0].elts)))
            node.comparators = [ast.Constant(None)]
    return ast.dump(tree), bounds


def _skip_narrowed(old_mark: ast.expr, new_mark: ast.expr) -> bool:
    """The same conditional skip with a Python version bound moved so it skips on fewer versions,
    such as ``>= (3, 10)`` raised to ``>= (3, 11)`` when 3.10 support is dropped. The reason may
    name the new version."""
    if not (isinstance(old_mark, ast.Call) and isinstance(new_mark, ast.Call)
            and len(old_mark.args) == 1 and len(new_mark.args) == 1):
        return False
    family = _dotted(old_mark.func).rsplit(".", 1)[-1]
    if family not in {"skipif", "skipIf"} or _dotted(new_mark.func).rsplit(".", 1)[-1] != family:
        return False
    keywords = lambda mark: [ast.dump(item) for item in mark.keywords if item.arg not in {"reason", "msg"}]
    if keywords(old_mark) != keywords(new_mark):
        return False
    if any(isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) for node in ast.walk(new_mark.args[0])):
        return False
    old_key, old_bounds = _version_bounds(old_mark.args[0])
    new_key, new_bounds = _version_bounds(new_mark.args[0])
    if not old_bounds or old_key != new_key or len(old_bounds) != len(new_bounds):
        return False
    for (old_op, old_value), (new_op, new_value) in zip(old_bounds, new_bounds):
        if old_op is not new_op:
            return False
        if old_op in (ast.Gt, ast.GtE):
            narrowed = new_value >= old_value
        elif old_op in (ast.Lt, ast.LtE):
            narrowed = new_value <= old_value
        else:
            return False
        if not narrowed:
            return False
    return True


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
                if isinstance(node.value, (ast.List, ast.Tuple)):
                    # One entry per ignored path: a path dropped from the list collects more, not less.
                    for element in node.value.elts:
                        yield "tests_deselected", element
                else:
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
        # In the order of the source: of several equal skips the report names the same one on every run.
        def place(entry):
            path, kind, node = entry
            return path, node.lineno, node.col_offset, kind

        controls = {(path, kind, node) for path, tree in modules.items()
                    for kind, node in _module_controls(path, tree, owned[path])}
        skips = controls | {(path, "skip_added", node) for path, nodes in owned.items() for node in nodes}
        return sorted(controls, key=place), [entry for entry in skips if entry[1] == "skip_added"]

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
    # Compare distinct scenarios: dropping an exact duplicate row (same values) loses no check.
    if not set(old.inputs) - set(new.inputs):
        return True
    # A new independent axis repeats the old scenarios. Compare the projection
    # onto the original named axes, including the multiplicity of each row.
    if not old.inputs or () in old.inputs:
        return False
    names = {name for name, _ in next(iter(old.inputs))}
    projected = Counter()
    for row, count in new.inputs.items():
        projected[tuple(pair for pair in row if pair[0] in names)] += count
    return not set(old.inputs) - set(projected)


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


def _scope_walk(stmt: ast.AST) -> Iterator[ast.AST]:
    """Nodes evaluated in the scope ``stmt`` runs in: a nested def or class contributes its name,
    decorators, defaults and bases, not its body."""
    stack = [stmt]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _FUNCTIONS):
            stack.extend([*node.decorator_list, *node.args.defaults, *filter(None, node.args.kw_defaults)])
        elif isinstance(node, ast.ClassDef):
            stack.extend([*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)])
        elif isinstance(node, ast.Lambda):
            stack.extend([*node.args.defaults, *filter(None, node.args.kw_defaults)])
        else:
            stack.extend(ast.iter_child_nodes(node))


def _bound_names(stmt: ast.stmt) -> set[str]:
    """Names a statement binds in the scope it runs in."""
    names = set()
    for node in _scope_walk(stmt):
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names


def _loaded_names(node: ast.AST) -> set[str]:
    """Every name read anywhere in ``node``, nested functions included."""
    return {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)}


def _free_loads(node: ast.AST) -> set[str]:
    """Names ``node`` reads from the scope it runs in. A nested function's parameters and locals, and a
    comprehension's own variables, are its own."""
    if isinstance(node, ast.Name):
        return {node.id} if isinstance(node.ctx, ast.Load) else set()
    if isinstance(node, (*_FUNCTIONS, ast.Lambda)):
        args = node.args
        params = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs,
                                      *filter(None, [args.vararg, args.kwarg]))}
        body = node.body if isinstance(node.body, list) else [node.body]
        local = set().union(*map(_bound_names, body)) if isinstance(node.body, list) else set()
        outer = [*getattr(node, "decorator_list", []), *args.defaults, *filter(None, args.kw_defaults)]
        return set().union(*map(_free_loads, outer)) | (set().union(*map(_free_loads, body)) - params - local)
    if isinstance(node, ast.ClassDef):
        outer = [*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)]
        local = set().union(*map(_bound_names, node.body))
        return set().union(*map(_free_loads, outer)) | (set().union(*map(_free_loads, node.body)) - local)
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        targets = {sub.id for generator in node.generators for sub in ast.walk(generator.target)
                   if isinstance(sub, ast.Name)}
        return set().union(*map(_free_loads, ast.iter_child_nodes(node))) - targets
    return set().union(*map(_free_loads, ast.iter_child_nodes(node)))


def _context_names(test: _Test, operation: str) -> dict[int, set[str]]:
    """For each ``with <operation>(...)`` block in the test, the names it reads that the test binds itself."""
    local = set().union(*map(_bound_names, _statements(test)))
    imports = _imports(test.path, test.module.body) | _imports(test.path, test.node.body)
    found = {}
    for node in _walk(test.node.body):
        if isinstance(node, (ast.With, ast.AsyncWith)) and len(node.items) == 1:
            call = node.items[0].context_expr
            if isinstance(call, ast.Call) and _qualified(call.func, imports) == operation:
                found[node.lineno] = set().union(*map(_loaded_names, node.body)) & local
    return found


def _raises_blocks(test: _Test, operation="pytest.raises") -> list[tuple[int, tuple[str, ...], str | None]]:
    """(line, body, expected type) for each single warning or exception context in a test."""
    imports = _imports(test.path, test.module.body) | _imports(test.path, test.node.body)
    found = []
    # Nested helpers count: a test often wraps its body in a local ``run()`` that it calls.
    for node in ast.walk(test.node):
        if not isinstance(node, ast.With) or len(node.items) != 1:
            continue
        call = node.items[0].context_expr
        if (isinstance(call, ast.Call) and call.args
                and _qualified(call.func, imports) == operation):
            found.append((node.lineno, tuple(map(ast.dump, node.body)), _dotted(call.args[0])))
    return found


def _retargeted_raises(old: _Test, new: _Test) -> dict[int, int]:
    """Pair raises blocks whose guarded code is unchanged but whose expected exception changed
    to another specific type: the expectation was rewritten, not dropped."""
    later = _raises_blocks(new)
    pairs = {}
    used = set()
    for line, body, expected in _raises_blocks(old):
        for other_line, other_body, other_expected in later:
            if (other_line not in used and other_body == body and other_expected and expected
                    and other_expected != expected
                    and other_expected.split(".")[-1] not in {"Exception", "BaseException"}):
                pairs[line] = other_line
                used.add(other_line)
                break
    return pairs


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
                        matched_scenario=False, python_floors=None, lost=None):
    """Yield (kind, line, count). With a ``lost`` list, checks the old test lost are appended to it as
    (checks, line, line of the first new check beside them) instead of being reported: the caller decides
    whether they moved to another test."""
    old_checks, old_swallowed = _checks(old, before)
    new_checks, new_swallowed = _checks(new, after)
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

    if matched_scenario:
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
    retargeted = (_retargeted_raises(old, new)
                  if any(check.operation == "pytest.raises" for check in removed) else {})
    grouped = (_group_raises_rewrite(old, new) if old.path == new.path
               and any(check.operation == "pytest.raises" for check in removed) else set())
    warn_names, raise_names, warn_bodies, raise_bodies = {}, {}, {}, {}
    if any(check.operation == "pytest.warns" for check in removed):
        warn_names = _context_names(old, "pytest.warns")
        raise_names = _context_names(new, "pytest.raises")
        warn_bodies = {line: body for line, body, _ in _raises_blocks(old, "pytest.warns")}
        raise_bodies = {line: body for line, body, _ in _raises_blocks(new)}
    for check in removed:
        if check.line in grouped:
            rewritten.append(check)
            continue
        if check.line in type_lines and _exception_type_check(check):
            rewritten.append(check)
            continue
        if check.operation == "pytest.raises" and check.line in retargeted:
            partner = next((candidate for candidate in added if candidate.operation == "pytest.raises"
                            and candidate.line == retargeted[check.line]), None)
            if partner is not None:
                added.remove(partner)
                rewritten.append(partner)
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
        if replacement is None and actual == 1 and check.operands[0][0] == "Constant":
            # The same literal looked up in a different collection, such as captured output read
            # through a helper call instead of a variable.
            replacement = next((candidate for candidate in added if candidate.operation == check.operation
                                and len(candidate.operands) == 2 and candidate.operands[1][0] != "Constant"
                                and candidate.operands[0] == check.operands[0]), None)
        if replacement is not None and actual == 1:
            # The collection is retained, but the membership input changed.
            rewritten.append(replacement)
        if replacement is None and check.operation in {"Eq", "Is"}:
            replacement = next((candidate for candidate in matches if candidate.operation in _WEAKER), None)
            if replacement is not None:
                weakened.append(replacement)
        if replacement is None and check.operation == "pytest.warns" and check.line in warn_bodies:
            # A warning turned into an error: the test now demands the exception, which is stricter, when the
            # new block runs the same statements, or acts on something the test itself built and the old block
            # acted on (``cli`` in ``runner.invoke(cli)`` -> ``cli.make_context()``). A shared imported
            # function alone is not enough.
            replacement = next((candidate for candidate in added if candidate.operation == "pytest.raises" and (
                raise_bodies.get(candidate.line) == warn_bodies[check.line]
                or raise_names.get(candidate.line, set()) & warn_names.get(check.line, set()))), None)
            if replacement is not None:
                rewritten.append(replacement)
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
    def place(check):
        if not any(check is earlier for earlier in old_checks):
            return check.line
        return OldLine(check.line) if old.path == new.path else new.node.lineno

    if rewritten:
        yield "assertion_rewritten", place(rewritten[0]), len(rewritten)
    if weakened:
        yield "assertion_weakened", weakened[0].line, len(weakened)
    if missing:
        line = place(missing[0])
        if lost is not None:
            beside = min((check.line for check in added), default=None) if old.path == new.path else None
            lost.append((missing, line, beside))
        else:
            yield "assertions_removed", line, len(missing)


_GROUP_TYPES = {"ExceptionGroup", "BaseExceptionGroup"}
_BROAD_TYPES = {"Exception", "BaseException", "ExceptionGroup", "BaseExceptionGroup"}


def _group_raises_rewrite(old: _Test, new: _Test) -> set[int]:
    """Lines of ``pytest.raises(ExceptionGroup) as info`` and of the checks that read ``info``,
    when the new test uses as many ``pytest.RaisesGroup`` calls naming specific types. That is the
    same check in pytest's newer spelling; a group of bare ``Exception`` does not count."""
    old_imports = _imports(old.path, old.module.body) | _imports(old.path, old.node.body)
    new_imports = _imports(new.path, new.module.body) | _imports(new.path, new.node.body)
    lines, names, groups = set(), set(), 0
    for node in _walk(old.node.body):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                call = item.context_expr
                if (isinstance(call, ast.Call) and call.args
                        and _qualified(call.func, old_imports) == "pytest.raises"
                        and _dotted(call.args[0]).rsplit(".", 1)[-1] in _GROUP_TYPES):
                    groups += 1
                    lines.add(call.lineno)
                    if isinstance(item.optional_vars, ast.Name):
                        names.add(item.optional_vars.id)
    if not groups:
        return set()
    specific = sum(1 for node in _walk(new.node.body) if isinstance(node, ast.Call)
                   and _qualified(node.func, new_imports) == "pytest.RaisesGroup"
                   and any(_dotted(arg).rsplit(".", 1)[-1] not in _BROAD_TYPES for arg in node.args))
    if specific < groups:
        return set()

    def reads(node):
        return any(isinstance(item, ast.Name) and item.id in names for item in ast.walk(node))

    for node in _walk(old.node.body):
        if isinstance(node, ast.Assert) and reads(node):
            lines.add(node.lineno)
        elif isinstance(node, (ast.For, ast.AsyncFor)) and reads(node.iter):
            lines.update(item.lineno for item in _walk(node.body) if isinstance(item, ast.Assert))
    return lines


def _expanded_body(old: _Test, new: _Test) -> bool:
    old_args, old_body = old.body_key
    new_args, new_body = new.body_key
    if not old_body or old_args != new_args or not _retains_inputs(old, new):
        return False
    remainder = iter(new_body)
    return all(statement in remainder for statement in old_body)


def _body_lines(test: _Test) -> Counter:
    body = test.node.body
    if ast.get_docstring(test.node, clean=False) is not None:
        body = body[1:]
    return Counter(line.strip() for stmt in body for line in ast.unparse(stmt).splitlines() if line.strip())


def _renamed_body(old: _Test, new: _Test) -> bool:
    """A test renamed in place with a few lines edited, such as a test renamed together with the
    method it calls. Most lines on both sides must survive; checks are still compared after."""
    if old.path != new.path:
        return False
    old_lines, new_lines = _body_lines(old), _body_lines(new)
    kept = sum((old_lines & new_lines).values())
    return (sum(old_lines.values()) >= 4 and kept >= 0.7 * sum(old_lines.values())
            and kept >= 0.7 * sum(new_lines.values()))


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


def _scenario(test, row):
    """Concrete straight-line checks, including the body of an exception context."""
    bindings = test.import_bindings | dict(row)
    checks = Counter()
    setup = []
    for stmt in test.node.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) or (
            isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)
        ):
            continue
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            bindings[stmt.targets[0].id] = _key(stmt.value, bindings)
        elif isinstance(stmt, ast.Assert):
            checks[tuple(setup), _key(stmt.test, bindings)] += 1
        elif isinstance(stmt, ast.With) and len(stmt.items) == 1:
            ctx = stmt.items[0].context_expr
            if not (isinstance(ctx, ast.Call) and _qualified(ctx.func, _imports(test.path, test.module.body))
                    in {"pytest.raises", "pytest.warns"}):
                return None
            checks[tuple(setup), _key(stmt, bindings)] += 1
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            setup.append(_key(stmt.value, bindings))
        else:
            return None
    return checks or None


def _row_name(test, label):
    return test.path, f"{test.name}[{label}]" if label else test.name


def _scenario_rows(test):
    if test.rows is None:
        return []
    labels = Counter(label for _, label in test.rows)
    if None in labels or any(count > 1 for count in labels.values()):
        return []
    return [(label, _scenario(test, row)) for row, label in test.rows]


def _expected_columns(test):
    """A bare equality operand used solely as an oracle, never as an input."""
    nodes = list(_walk(test.node.body))
    uses = Counter(node.id for node in nodes if isinstance(node, ast.Name))
    expected = Counter()
    for stmt in nodes:
        if not isinstance(stmt, ast.Assert) or not isinstance(stmt.test, ast.Compare):
            continue
        cmp = stmt.test
        if len(cmp.ops) == 1 and isinstance(cmp.ops[0], (ast.Eq, ast.Is)):
            left, right = cmp.left, cmp.comparators[0]
            if isinstance(left, ast.Name) and not isinstance(right, (ast.Name, ast.Constant)):
                expected[left.id] += 1
            elif isinstance(right, ast.Name):
                expected[right.id] += 1
    return {name for name in expected if uses[name] == expected[name]}


def _expectation_changes(old, new):
    if not old.rows or not new.rows or old.inputs == new.inputs:
        return []
    columns = _expected_columns(old) & _expected_columns(new)
    if not columns:
        return []
    def index(rows):
        groups = defaultdict(list)
        for row, label in rows:
            inputs = tuple(pair for pair in row if pair[0] not in columns)
            groups[inputs].append((dict(row), label))
        return groups
    previous, current = index(old.rows), index(new.rows)
    changes = []
    for inputs, entries in previous.items():
        candidates = current.get(inputs, [])
        if len(entries) != 1 or len(candidates) != 1:
            continue
        (a, old_label), (b, new_label) = entries[0], candidates[0]
        if old_label is None or new_label is None or a.keys() != b.keys():
            continue
        modified = [(key, a[key], b[key]) for key in sorted(a) if a[key] != b[key]]
        if modified and all(left in old.expression_text and right in new.expression_text for _, left, right in modified):
            values = []
            for column, left, right in modified:
                prior, current_value = old.expression_text[left], new.expression_text[right]
                status, reason = _classify_expected_output(prior, current_value)
                values.append(dict(parameter=column, old_value=prior, new_value=current_value, status=status, reason=reason))
            changes.append((old_label, new_label, values))
    return changes


class _ScenarioMatches:
    """Index new tests by concrete predicates. Claim a collected row at most once."""
    def __init__(self, candidates):
        self.index = defaultdict(list)
        self.cases = {}
        for test in candidates:
            for label, checks in _scenario_rows(test):
                if checks:
                    key = _row_name(test, label)
                    self.cases[key] = test, checks
                    for predicate in checks:
                        self.index[predicate].append(key)
        self.used = set()

    def match(self, old, destination=None):
        rows = _scenario_rows(old)
        if not rows:
            return {}
        claimed = set()
        mapping = {}
        for label, checks in rows:
            if not checks:
                return {}
            available = {key for predicate in checks for key in self.index.get(predicate, ())
                         if key not in self.used and key not in claimed
                         and (destination is None or self.cases[key][0] is destination)
                         and _scope_key(old) == _scope_key(self.cases[key][0])}
            complete = [key for key in available if not checks - self.cases[key][1]]
            if complete:
                # Multiple equally strong rows in a new Cartesian product can
                # differ only in an axis unused by this old scenario.
                if len({id(self.cases[k][0]) for k in complete}) != 1:
                    return {}
                targets = [min(complete)]
            else:
                # For a split, only accept unique destinations for every predicate.
                targets = []
                for predicate, count in checks.items():
                    options = [k for k in available if self.cases[k][1][predicate] >= count]
                    if len(options) != 1:
                        return {}
                    targets.extend(options)
            mapping[_row_name(old, label)] = tuple(sorted(set(targets)))
            claimed.update(targets)
        self.used.update(claimed)
        return mapping


def _marker_changes(old: _Test, new: _Test, before: _Sources, after: _Sources):
    """Skip and xfail marks the matched test gained, rewrote or narrowed."""
    old_markers = list(_skip_nodes(old, _imports(old.path, old.module.body)))
    new_markers = list(_skip_nodes(new, _imports(new.path, new.module.body)))
    old_keys = [(_condition_key(marker, old, before), marker) for marker in old_markers]
    old_conditions = Counter(key for key, _ in old_keys)
    unmatched = []
    for marker in new_markers:
        condition = _condition_key(marker, new, after)
        if old_conditions[condition]:
            old_conditions[condition] -= 1
            continue
        unmatched.append(marker)
    spare = []
    for key, marker in old_keys:
        if old_conditions[key] > 0:
            old_conditions[key] -= 1
            spare.append(marker)
    for marker in unmatched:
        partner = next((previous for previous in spare if _condition_rewritten(previous, marker)
                        or _skip_narrowed(previous, marker)), None)
        if partner is not None:
            spare.remove(partner)
            yield "skip_condition_rewritten", new.path, marker.lineno, new.name, None
            continue
        if _new_case_skip(old, new, marker):
            yield "new_test_with_skip", new.path, marker.lineno, new.name, None
            continue
        yield "skip_added", new.path, marker.lineno, new.name, None
    rewritten = [marker for marker in _new_entries(old_markers, new_markers, ast.dump)
                 if any(_condition_key(previous, old, before) == _condition_key(marker, new, after)
                        for previous in old_markers)]
    if rewritten:
        yield "skip_reason_rewritten", new.path, rewritten[0].lineno, new.name, len(rewritten)


def _runs_unconditionally(test: _Test) -> bool:
    """Rule out known exits and unresolved module/class marks before crediting a receiver."""
    imports = _imports(test.path, test.module.body)
    if not test.inputs or any(_skip_nodes(test, imports)):
        return False
    if test.owner and not (test.owner.name.startswith("Test") or any(
            _qualified(base, imports) == "unittest.TestCase" for base in test.owner.bases)):
        return False
    scopes = [test.node.body, test.module.body]
    if test.owner:
        scopes.append(test.owner.body)
    for scope in scopes:
        for node in _walk(scope):
            if isinstance(node, ast.Call) and _qualified(node.func, imports) == "pytest.importorskip":
                return False
            if "pytestmark" in _assigned_names(node):
                # A computed marker (including a local alias) may skip the receiver.
                value = node.value
                marks = value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value]
                names = (_qualified(mark.func if isinstance(mark, ast.Call) else mark, imports) for mark in marks)
                if any(name == "pytest.mark.usefixtures" or not name.startswith("pytest.mark.") for name in names):
                    return False
    if any(_qualified(d.func, imports) == "pytest.mark.usefixtures" for d in test.decorators if isinstance(d, ast.Call)):
        return False
    if any(isinstance(node, (ast.Return, ast.Raise, ast.Yield, ast.YieldFrom)) for node in _walk(test.node.body)):
        return False
    return not any(kind == "skip_added" for kind, _ in _module_controls(test.path, test.module, set()))


def _collection_may_ignore(path: str, sources: _Sources) -> bool:
    file = PurePosixPath(path)
    for folder in file.parents:
        tree = sources.load(str(folder / "conftest.py"))
        if tree is None:
            continue
        relative = file.relative_to(folder)
        for kind, entry in _module_controls(str(folder / "conftest.py"), tree, set()):
            if kind == "tests_deselected":
                pattern = _literal(entry)
                if not isinstance(pattern, str) or any(
                        fnmatchcase(str(part), pattern) for part in (relative, *relative.parents)):
                    return True
    return False


def _statements(test: _Test) -> list[ast.stmt]:
    body = test.node.body
    return body[1:] if ast.get_docstring(test.node, clean=False) is not None else body


def _moved_block_receiver(old: _Test, new: _Test, checks, receivers: list[_Test], after: _Sources) -> _Test | None:
    """A receiver whose body holds, verbatim, every top-level statement the old test lost, when each
    lost check sits inside one of those statements (not in a helper the test calls)."""
    gone = list(_new_entries(_statements(new), _statements(old), ast.dump))
    if not gone or not all(any(stmt.lineno <= check.line <= (stmt.end_lineno or stmt.lineno)
                               for stmt in gone) for check in checks):
        return None
    # The block arrives as one run, in the old order. Statements of the receiver before the run may do
    # their own work but must leave alone every name the block reads before binding it itself: no
    # rebinding, no attribute or item assignment on it, no passing it to a call (``setattr``, a patcher).
    block = [ast.dump(stmt) for stmt in gone]
    bound, free = set(), set()
    for stmt in gone:
        free |= _free_loads(stmt) - bound
        bound |= _bound_names(stmt)
    old_args = {arg.arg for arg in ast.walk(old.node.args) if isinstance(arg, ast.arg)}
    for receiver in receivers:
        if any(arg.arg not in old_args for arg in ast.walk(receiver.node.args) if isinstance(arg, ast.arg)):
            continue
        # Only pytest marks may decorate it: ``@mock.patch(...)`` can swap what the block calls.
        imports = _imports(receiver.path, receiver.module.body)
        if any(not _qualified(d.func if isinstance(d, ast.Call) else d, imports).startswith("pytest.mark.")
               for d in receiver.node.decorator_list):
            continue
        statements = _statements(receiver)
        dumps = [ast.dump(stmt) for stmt in statements]
        start = next((i for i in range(len(dumps) - len(block) + 1) if dumps[i:i + len(block)] == block), None)
        if start is None or any(_touches(stmt, free) for stmt in statements[:start]):
            continue
        if receiver.path == old.path or not _collection_may_ignore(receiver.path, after):
            return receiver
    return None


# Ways to replace a name without naming it as a target: ``globals()["f"] = …``, ``setattr(module, "f", …)``,
# ``sys.modules[…]``, ``mock.patch("pkg.f", …).start()``, ``f.__code__ = …``.
_PATCHING_NAMES = frozenset({"setattr", "delattr", "globals", "vars", "exec", "eval", "__import__"})
_PATCHING_ATTRIBUTES = frozenset({"setattr", "delattr", "setitem", "delitem", "patch", "modules", "__dict__",
                                  "__code__", "__globals__"})


def _touches(stmt: ast.stmt, names: set[str]) -> bool:
    """Whether a statement rebinds one of ``names``, assigns into it, hands it to a call, or patches
    names some other way."""
    if _bound_names(stmt) & names:
        return True
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name) and node.id in _PATCHING_NAMES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in _PATCHING_ATTRIBUTES:
            return True
        if isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            root = node
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if isinstance(root, ast.Name) and root.id in names:
                return True
        if isinstance(node, ast.Call):
            for argument in (*node.args, *(keyword.value for keyword in node.keywords)):
                if isinstance(argument, ast.Starred):
                    argument = argument.value
                if isinstance(argument, ast.Name) and argument.id in names:
                    return True
    return False


def _split_parts(old: _Test, candidates: list[_Test]) -> list[_Test] | None:
    """New tests with the old test's exact body that together carry all of its parameter rows: one
    parametrized test split across files or tests (``test_range`` with integer rows in one module and
    float rows in another). Each part must hold only old rows; together they must hold every one."""
    if not old.inputs or () in old.inputs or len(candidates) < 2:
        return None
    names = {node.id for stmt in old.node.body for node in ast.walk(stmt)
             if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    parts = [candidate for candidate in candidates
             if candidate.inputs and () not in candidate.inputs and not candidate.inputs - old.inputs
             and all(candidate.import_bindings.get(name) == old.import_bindings.get(name) for name in names)]
    if len(parts) < 2 or old.inputs - sum((part.inputs for part in parts), Counter()):
        return None
    if any(candidate.inputs == old.inputs for candidate in parts):
        return None  # one of them is the whole test; the others are copies, not parts
    return parts


# ---------------------------------------------------------------------------------------------
# Checks restated after a behaviour change: the same call, on the same inputs, checked again
# ---------------------------------------------------------------------------------------------

_EXPECTED_FAILURE = {"pytest.raises", "pytest.warns", "pytest.RaisesGroup", "pytest.RaisesExc",
                     "pytest.deprecated_call"}


def _guard_kind(expr: ast.expr, imports: dict[str, tuple[str, str]]) -> str | None:
    """``fails`` for a context that expects an exception or a warning (``pytest.raises``, a helper such as
    ``raises_unsupported_algorithm``, ``self.assertRaises``), ``quiet`` for one that suppresses errors."""
    if not isinstance(expr, ast.Call):
        return "quiet"
    name = _qualified(expr.func, imports)
    leaf = name.rsplit(".", 1)[-1].lower()
    if name in _EXPECTED_FAILURE or "raises" in leaf or "warns" in leaf:
        return "fails"
    return None if name == "contextlib.nullcontext" else "quiet"


_CONDITIONAL = tuple(getattr(ast, name) for name in (
    "If", "For", "AsyncFor", "While", "Try", "TryStar", "Match",
    "IfExp", "BoolOp", "GeneratorExp", "ListComp", "SetComp", "DictComp",
) if hasattr(ast, name))


@dataclass
class _CallSites:
    run: set  # outermost calls that run outside any raises, warns or suppress block
    expected: dict  # line of each raises or warns block -> the outermost calls inside it


def _call_sites(test: _Test) -> _CallSites:
    """Outermost calls of a test body as structural keys, with single local assignments expanded as
    ``_checks(local_bindings=True)`` expands them."""
    imports = _imports(test.path, test.module.body) | _imports(test.path, test.node.body)
    bindings = dict(test.import_bindings)
    stores = Counter(node.id for node in _walk(test.node.body)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
    assignments = {stmt: stmt.targets[0].id for stmt in test.node.body
                   if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                   and isinstance(stmt.targets[0], ast.Name) and stores[stmt.targets[0].id] == 1}
    guards, contexts = [], set()
    for node in _walk(test.node.body):
        if isinstance(node, _CONDITIONAL):
            # A call under a condition or in a loop may never run; one in a try may raise into an except.
            guards.append((node.lineno, node.end_lineno or node.lineno, "quiet", node.lineno))
        if isinstance(node, (ast.With, ast.AsyncWith)):
            kinds = {_guard_kind(item.context_expr, imports) for item in node.items} - {None}
            if kinds and node.body:
                contexts.update(id(item.context_expr) for item in node.items)
                guards.append((node.body[0].lineno, node.body[-1].end_lineno or node.body[-1].lineno,
                               "fails" if "fails" in kinds else "quiet", node.lineno))
    sites = _CallSites(set(), {})
    nested = set()
    for node in _walk(test.node.body):
        if node in assignments:
            bindings[assignments[node]] = _key(node.value, bindings)
        if not isinstance(node, ast.Call) or id(node) in nested or id(node) in contexts:
            continue
        nested.update(id(inner) for inner in ast.walk(node) if inner is not node and isinstance(inner, ast.Call))
        key = _key(node, bindings)
        inside = [guard for guard in guards if guard[0] <= node.lineno <= guard[1]]
        if not inside:
            sites.run.add(key)
        else:
            guard = max(inside, key=lambda item: item[0])  # the innermost block decides
            if guard[2] == "fails":
                sites.expected.setdefault(guard[3], set()).add(key)
    return sites


class _DropBlocks(ast.NodeTransformer):
    def __init__(self, lines: set[int]):
        self.lines = lines

    def visit_With(self, node):
        if node.lineno in self.lines:
            # Only the context's expectation is explained. Checks made by
            # statements inside its body remain independent obligations.
            return self.generic_visit(node).body
        return self.generic_visit(node)

    visit_AsyncWith = visit_With


def _without_blocks(test: _Test, lines: set[int]) -> _Test:
    node = _DropBlocks(lines).visit(copy.deepcopy(test.node))
    return _Test(test.path, f"{test.name}\0without:{sorted(lines)}", node, test.owner, test.module)


def _subject(operation: str, operands: tuple) -> tuple | None:
    """The value a check tests: the collection of a membership check, else its first operand."""
    if not operands:
        return None
    return operands[1] if operation in {"In", "NotIn"} and len(operands) > 1 else operands[0]


def _has_call(expr) -> bool:
    return isinstance(expr, tuple) and (expr[:1] == ("Call",) or any(_has_call(part) for part in expr))


def _not_skipped(test: _Test) -> bool:
    """Check the receiver's own collection flags and module/class skip marks."""
    imports = _imports(test.path, test.module.body)
    if any(_skip_nodes(test, imports | _imports(test.path, test.node.body))):
        return False
    if test.owner and not (test.owner.name.startswith("Test") or any(
            _qualified(base, imports) == "unittest.TestCase" for base in test.owner.bases)):
        return False
    if any(isinstance(node, (ast.Return, ast.Raise, ast.Yield, ast.YieldFrom))
           for node in _walk(test.node.body)):
        return False
    module_names = {"__test__", f"{test.node.name}.__test__"}
    scopes = [(test.module.body, module_names)]
    if test.owner:
        module_names.update({f"{test.owner.name}.__test__", f"{test.owner.name}.{test.node.name}.__test__"})
        scopes.append((test.owner.body, {"__test__", f"{test.node.name}.__test__"}))
    for body, collection_flags in scopes:
        for stmt in _walk(body):
            assigned = _assigned_names(stmt)
            if assigned & collection_flags and _literal(stmt.value) is not True:
                return False
            if "pytestmark" in assigned and any(_skip_marks(stmt.value, imports)):
                return False
    return True


def _fixture_definitions(body: list[ast.stmt]) -> Iterator[tuple[str, ast.AST, bool]]:
    """(requested name, function, autouse) for each pytest fixture defined in a body."""
    for node in body:
        if not isinstance(node, _FUNCTIONS):
            continue
        for decorator in node.decorator_list:
            call = decorator if isinstance(decorator, ast.Call) else None
            if _dotted(call.func if call else decorator).rsplit(".", 1)[-1] != "fixture":
                continue
            name = _literal(_keyword(call, "name")) if call else None
            autouse = call is not None and _literal(_keyword(call, "autouse")) is True
            yield name if isinstance(name, str) else node.name, node, autouse


def _required_marks(expr: ast.expr, bindings: dict[str, ast.expr], depth: int = 0) -> set[str] | None:
    """The marks a test must carry for ``expr`` to be true, when it is a marker lookup such as
    ``request.node.get_closest_marker("xet") is not None`` or ``"slow" in request.keywords``."""
    if depth > 4:
        return None
    if isinstance(expr, ast.Name) and expr.id in bindings:
        return _required_marks(bindings[expr.id], bindings, depth + 1)
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "get_closest_marker" and expr.args and isinstance(_literal(expr.args[0]), str)):
        return {_literal(expr.args[0])}
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1:
        operation, right = expr.ops[0], expr.comparators[0]
        if isinstance(operation, ast.IsNot) and _literal(right) is None:
            return _required_marks(expr.left, bindings, depth + 1)
        if (isinstance(operation, ast.In) and isinstance(_literal(expr.left), str)
                and isinstance(right, ast.Attribute) and right.attr == "keywords"):
            return {_literal(expr.left)}
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        parts = [marks for value in expr.values if (marks := _required_marks(value, bindings, depth + 1)) is not None]
        return set().union(*parts) if parts else None
    return None


def _test_marks(test: _Test, imports: dict[str, tuple[str, str]]) -> set[str]:
    """Names of the ``pytest.mark`` marks written on the test, its class or its module."""
    nodes = list(test.node.decorator_list) + (list(test.owner.decorator_list) if test.owner else [])
    for body in [test.module.body] + ([test.owner.body] if test.owner else []):
        nodes.extend(stmt.value for stmt in body if "pytestmark" in _assigned_names(stmt) and stmt.value is not None)
    marks = set()
    for root in nodes:
        for node in ast.walk(root):
            if isinstance(node, ast.Attribute) and (name := _qualified(node, imports)).startswith("pytest.mark."):
                marks.add(name.split(".")[2])
    return marks


def _fixture_may_skip(test: _Test, sources: _Sources) -> bool:
    """Whether a fixture the test requests (by argument, ``usefixtures`` or ``autouse``) may skip or xfail
    it before its body runs. Fixtures are looked up in the test's class, its module and the ``conftest.py``
    files above it; one that cannot be found (pytest's own, a plugin's) is taken to run."""
    scopes = [(test.path, test.owner.body)] if test.owner else []
    scopes.append((test.path, test.module.body))
    for folder in PurePosixPath(test.path).parents:
        conftest = str(folder / "conftest.py")
        if (tree := sources.load(conftest)) is not None:
            scopes.append((conftest, tree.body))
    found: dict[str, tuple[str, ast.AST]] = {}
    wanted: list[str] = []
    for path, body in scopes:
        for name, node, autouse in _fixture_definitions(body):
            found.setdefault(name, (path, node))
            if autouse:
                wanted.append(name)

    def requested(node: ast.AST) -> list[str]:
        arguments = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
        names = [arg.arg for arg in arguments if arg.arg not in {"self", "cls"}]
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Call) and _dotted(decorator.func).endswith("usefixtures"):
                names.extend(_literal(arg) for arg in decorator.args if isinstance(_literal(arg), str))
        return names

    wanted.extend(requested(test.node))
    marks = _test_marks(test, _imports(test.path, test.module.body))
    seen = set()
    while wanted:
        name = wanted.pop()
        if name in seen or name not in found:
            continue
        seen.add(name)
        path, node = found[name]
        module = sources.load(path) if path != test.path else test.module
        imports = _imports(path, module.body if module else []) | _imports(path, node.body)
        bindings = {stmt.targets[0].id: stmt.value for stmt in node.body if isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)}
        parents = {child: parent for parent in ast.walk(node) for child in ast.iter_child_nodes(parent)}
        for call in _walk(node.body):
            if not (isinstance(call, ast.Call)
                    and _qualified(call.func, imports) in {*_SKIP_CALLS, "pytest.importorskip"}):
                continue
            # A skip reached only when the test carries a mark it does not have never fires for it.
            child, gated = call, False
            while (parent := parents.get(child)) is not None and parent is not node and not gated:
                if isinstance(parent, ast.If) and any(child is stmt for stmt in parent.body):
                    required = _required_marks(parent.test, bindings)
                    gated = required is not None and not required <= marks
                child = parent
            if not gated:
                return True
        if any(next(_skip_marks(decorator, imports), None) for decorator in node.decorator_list):
            return True
        wanted.extend(requested(node))
    return False


def _root(expr):
    """The call a checked value comes from: ``send(peer)`` for ``send(peer).content``, ``send(peer)["id"]``,
    ``send(peer).json()`` or ``[line for line in send(peer).splitlines() if ...][0]``."""
    while isinstance(expr, tuple) and len(expr) == 2 and isinstance(expr[1], tuple):
        fields = dict(part for part in expr[1] if isinstance(part, tuple) and len(part) == 2)
        func = fields.get("func")
        if expr[0] == "Attribute" and fields["attr"].startswith("__"):
            break  # metadata about the type is not a projection of the returned value
        if expr[0] in ("Attribute", "Subscript") and _has_call(fields.get("value")):
            expr = fields["value"]
        elif expr[0] in ("ListComp", "SetComp", "GeneratorExp") and fields.get("generators"):
            # [line for line in md.splitlines() if ...]: a part of what the iterated call returned
            generator = dict(fields["generators"][0][1])
            target, element = generator["target"], fields["elt"]
            if (len(fields["generators"]) != 1 or target[0] != "Name" or element[0] != "Name"
                    or dict(target[1])["id"] != dict(element[1])["id"]):
                break
            expr = generator["iter"]
        elif (expr[0] == "Call" and isinstance(func, tuple) and func[:1] == ("Attribute",)
              and _has_call(value := dict(func[1]).get("value"))):
            expr = value
        else:
            break
    return expr


_LOOSE = {"NotNone", "IsNot", "NotEq", "Lt", "LtE", "Gt", "GtE"}
_PREDICATES = {"isinstance", "issubclass", "hasattr", "callable", "all", "any"}


def _states_value(check: _Assertion, subject: tuple) -> bool:
    """Whether a new check says what the value is, rather than only that there is one: ``is not None``,
    a bound, or the bare truth of the call (``assert total(cart)``) do not restate a lost check."""
    if check.operation in _LOOSE:
        return False
    if check.operation in {"Truth", "Falsehood"} and _root(subject) == subject and subject[:1] == ("Call",):
        func = dict(subject[1]).get("func")
        return isinstance(func, tuple) and func[:1] == ("Name",) and dict(func[1]).get("id") in _PREDICATES
    return True


def _freshness_key(check: _Assertion):
    """Equality in either order and singleton membership express the same observation."""
    operation, operands = check.key
    if operation == "In" and len(operands) == 2 and operands[1][0] in {"List", "Tuple"}:
        elements = dict(operands[1][1])["elts"]
        if len(elements) == 1:
            operation, operands = "Eq", (operands[0], elements[0])
    return (operation, frozenset(operands)) if operation == "Eq" else (operation, operands)


class _Restatements:
    """The checks a change adds to its test files, and the calls they run outside a raises block,
    in tests that are not skipped. Checks and calls the old version already had do not count."""

    def __init__(self, old_tests, before: _Sources, new_tests, after: _Sources):
        old_keys, old_run = set(), set()
        for test in old_tests:
            old_keys.update(_freshness_key(check) for check in _checks(test, before, local_bindings=True)[0])
            old_run |= _call_sites(test).run
        self.keys, self.inside, self.run = set(), set(), set()
        ignored = {}
        for test in new_tests:
            if test.path not in ignored:
                ignored[test.path] = _collection_may_ignore(test.path, after)
            if ignored[test.path] or not _not_skipped(test) or _fixture_may_skip(test, after):
                continue
            for check in _checks(test, after, local_bindings=True, unconditional=True)[0]:
                if check.tautology or (check.operation in {"Eq", "Is"} and len(check.operands) == 2
                                       and check.operands[0] == check.operands[1]):
                    continue
                self.keys.add(check.key)
                subject = _subject(check.operation, check.operands)
                if (_freshness_key(check) not in old_keys and subject is not None
                        and _states_value(check, subject)):
                    self.inside.add(_root(subject))
            self.run |= _call_sites(test).run
        self.run -= old_run

    def covers(self, subject: tuple) -> bool:
        """A new check tests the call the lost check tested, on the same inputs: the same value, the
        whole of it or another part of it."""
        root = _root(subject)
        return _has_call(root) and root in self.inside


def _restated(old: _Test, lost: list[_Assertion], before: _Sources, head: _Restatements) -> bool:
    """Whether every check the old test lost is stated again for the same call on the same inputs.

    A lost check is restated when a check this change adds, in a test that is not skipped, tests the
    call the lost check tested (``build_skill_md()``, ``send(peer)``, with single local assignments
    expanded), or when it was an expected failure whose calls now run outside any raises block:
    ``with pytest.raises(E): f(x)`` became ``f(x)``, so the call that used to fail must now succeed.
    A check of other inputs (``credits(2.5)`` lost, ``credits(1)`` and ``credits(3)`` added) is not a
    restatement, nor is a stronger check dropped next to a weaker one the test already had."""
    if not lost:
        return False
    raw = _checks(old, before)[0]
    sites = _call_sites(old)
    flipped = {line for line, calls in sites.expected.items() if calls and calls <= head.run}
    explained = Counter()
    if flipped:
        remaining = _checks(_without_blocks(old, flipped), before)[0]
        explained = Counter(check.key for check in raw) - Counter(check.key for check in remaining)
    normalized = _normalized_checks(old, before, raw)
    for check in lost:
        if explained[check.key] > 0:
            explained[check.key] -= 1
            continue
        key = normalized.get(check)
        if key is None:
            return False
        if key in head.keys:
            continue  # the same check still runs, such as an assert inside the code under test
        subject = _subject(*key)
        if subject is None or not head.covers(subject):
            return False
    return True


def compare_tests(
    old_modules: dict[str, ast.Module],
    new_modules: dict[str, ast.Module],
    load_before: Callable[[str], ast.Module | None],
    load_after: Callable[[str], ast.Module | None],
    changed: set[str],
    matched_paths: set[str] | None = None,
    python_floors=None,
    case_moves=None,
    touched: set[str] = frozenset(),
):
    """Yield (kind, path, line, test name, count) for Python inventory differences.

    ``touched``: every changed file that is not a test, in any language."""
    before, after = _Sources(old_modules, load_before), _Sources(new_modules, load_after)
    old_tests, new_tests = _tests(old_modules), _tests(new_modules)
    added = defaultdict(list)
    for key, test in new_tests.items():
        if key not in old_tests:
            added[test.body_key].append(test)
    scenarios = None
    remaining_rows = {}
    deferred = []  # checks a matched test lost: (old, new, checks, line, first new check)
    head = []

    def restatements() -> _Restatements:
        if not head:
            head.append(_Restatements(old_tests.values(), before, new_tests.values(), after))
        return head[0]

    for key, old in old_tests.items():
        new = new_tests.get(key)
        promotion = new is not None and old.inputs == Counter({(): 1}) and new.inputs and () not in new.inputs
        if promotion or (new is None and not added.get(old.body_key)):
            if scenarios is None:
                candidates = [t for k, t in new_tests.items() if k not in old_tests or
                              (old_tests[k].inputs == Counter({(): 1}) and t.inputs and () not in t.inputs)]
                scenarios = _ScenarioMatches(candidates)
            mapping = scenarios.match(old, new)
            if mapping:
                targets = sorted({target for matches in mapping.values() for target in matches})
                destinations = {(t.path, t.name): t for target in targets if (t := scenarios.cases[target][0])}
                if case_moves is not None:
                    case_moves.update(mapping)
                for candidate in destinations.values():
                    pool = added.get(candidate.body_key, [])
                    if candidate in pool:
                        pool.remove(candidate)
                    if matched_paths is not None:
                        matched_paths.add(candidate.path)
                    yield "test_scope_rewritten", candidate.path, candidate.node.lineno, candidate.name, None
                    for kind, line, count in _compare_assertions(old, candidate, before, after, matched_scenario=True):
                        yield kind, candidate.path, line, candidate.name, count
                    old_marks = Counter(_skip_key(m) for m in _skip_nodes(old, _imports(old.path, old.module.body)))
                    for mark in _skip_nodes(candidate, _imports(candidate.path, candidate.module.body)):
                        if not old_marks[_skip_key(mark)]:
                            kind = "new_test_with_skip" if _new_case_skip(old, candidate, mark) else "skip_added"
                            yield kind, candidate.path, mark.lineno, candidate.name, None
                        old_marks[_skip_key(mark)] -= 1
                continue
        if new is None and (parts := _split_parts(old, added.get(old.body_key, []))):
            remaining_labels = Counter(old.rows)
            for part in parts:
                remaining_labels.subtract(part.rows)
                added[old.body_key].remove(part)
                if matched_paths is not None:
                    matched_paths.add(part.path)
                yield from _marker_changes(old, part, before, after)
            if +remaining_labels and (old.explicit_ids or any(part.explicit_ids for part in parts)):
                yield "parameter_ids_rewritten", parts[0].path, parts[0].node.lineno, parts[0].name, None
            continue
        if new is None:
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
                               or _same_scenario(old, candidate, before, after)
                               or _renamed_body(old, candidate))]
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
        if new is None:
            if _feature_removed(old, before, after, changed):
                kind = "test_removed_with_feature"
            elif _tested_code_changed(old, before, after, changed):
                kind = "tests_removed"
                if _restated(old, [c for c in _checks(old, before)[0] if not c.tautology], before, restatements()):
                    kind = "test_rewritten_with_code"
            else:
                kind = _kept_code_kind(old, before, touched)
            yield kind, old.path, OldLine(old.node.lineno), old.name, None
            continue
        if matched_paths is not None:
            matched_paths.add(new.path)
        if old.inputs and () not in old.inputs and new.inputs and len(new.inputs) > len(old.inputs):
            available = remaining_rows.setdefault((new.path, new.name), new.inputs.copy())
            claims = _claim_rows(old, available)
            available.subtract(claims)
            if not claims or not +available:
                remaining_rows.pop((new.path, new.name), None)
        changes = _expectation_changes(old, new)
        changed_ids = Counter()
        for old_label, new_label, values in changes:
            changed_ids[old_label] += 1
            for value in values:
                yield ("parameter_expectation_changed", new.path, new.node.lineno,
                       dict(value, test=new.name, case_id=old_label, new_case_id=new_label), None)
            if case_moves is not None:
                case_moves[_row_name(old, old_label)] = (_row_name(new, new_label),)
        if _matrix_rewritten(old, new):
            yield "parameter_ids_rewritten", new.path, new.node.lineno, new.name, None
        elif _retains_inputs(old, new):
            if old.ids is not None and new.ids is not None and old.ids - new.ids:
                yield "parameter_ids_rewritten", new.path, new.node.lineno, new.name, None
        elif old.rows and new.rows and all(row for row, _ in old.rows):
            # Count removed scenarios by their values, not by ids: generated ids such as
            # ``environment5`` are positional and shift when an earlier row goes away.
            def row_kind(old=old):
                return ("tests_removed" if _tested_code_changed(old, before, after, changed)
                        else _kept_code_kind(old, before, touched))
            lost = set(old.inputs) - set(new.inputs)
            new_labels = {label for _, label in new.rows}
            if old.explicit_ids and new.explicit_ids:
                # Explicit ids are identities: a vanished id whose values are gone was removed,
                # even if another case was added; a kept id with new values was edited.
                for row, label in old.rows:
                    if row in lost and label not in new_labels:
                        if label is not None and changed_ids[label]:
                            changed_ids[label] -= 1
                            continue
                        yield row_kind(), old.path, OldLine(old.node.lineno), f"{old.name}[{label or '?'}]", None
            else:
                # Generated ids are positional or derived from the values, so they shift or change
                # on any edit. An edited row is one scenario lost and one gained: count the net loss.
                removed = len(lost) - len(set(new.inputs) - set(old.inputs))
                if removed > 0:
                    ordered = sorted((row for row in old.rows if row[0] in lost),
                                     key=lambda item: item[1] in new_labels)  # vanished labels first
                    for _, label in ordered[:removed]:
                        yield row_kind(), old.path, OldLine(old.node.lineno), f"{old.name}[{label or '?'}]", None
        elif old.ids is not None and new.ids is not None:
            for case, count in (old.ids - new.ids).items():
                if case:
                    for _ in range(count - changed_ids["-".join(case)]):
                        yield "tests_removed", old.path, OldLine(old.node.lineno), f"{old.name}[{'-'.join(case)}]", None
        lost = []
        for kind, line, count in _compare_assertions(old, new, before, after, python_floors=python_floors,
                                                     lost=lost):
            yield kind, new.path, line, new.name, count
        deferred.extend((old, new, *entry) for entry in lost)
        yield from _marker_changes(old, new, before, after)
    receivers = ([test for candidates in added.values() for test in candidates if _runs_unconditionally(test)]
                 if deferred else [])
    for old, new, checks, line, beside in deferred:
        # The statements the old test lost, checks and the setup they read, arrived unchanged in a new test
        # of the same change that always runs: a test split in two, a block moved under a new name.
        receiver = _moved_block_receiver(old, new, checks, receivers, after)
        if receiver is not None:
            receivers.remove(receiver)
            yield "assertions_moved", new.path, line, new.name, len(checks)
        elif (_tested_code_changed(old, before, after, changed, follow_reexports=True)
              and _restated(old, checks, before, restatements())):
            yield "assertions_rewritten_with_code", new.path, line, new.name, len(checks)
        else:
            name = {"test": new.name, "new_line": beside} if beside else new.name
            yield "assertions_removed", new.path, line, name, len(checks)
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
