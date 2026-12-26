"""Import links and public interfaces of Python, JavaScript, TypeScript and Rust files, read from git.

Nothing is executed or imported: Python goes through ``ast``, JavaScript through the small reader
in ``_js_test_integrity``. What cannot be resolved (a third-party package, a computed import, an
alias we do not know) is left out, never guessed.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from typing import TYPE_CHECKING
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ._js_test_integrity import JS_SUFFIXES, Unreadable, _module_file, bracket_pairs, tokenize

if TYPE_CHECKING:
    from . import _rust_links

PY_SUFFIXES = (".py", ".pyi")
MAX_FILE_BYTES = 1_000_000
MAX_FILES = 12_000
MAX_TOTAL_BYTES = 120_000_000
_CONFIG_NAMES = {"tsconfig.json", "jsconfig.json", "tsconfig.base.json"}


def git_env():
    # Older Git versions need the protocol restriction to keep promisor reads offline.
    return {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}


class TooLarge(ValueError):
    pass


class Tree:
    """Files of one commit. Text is read on demand; ``preload`` fetches many blobs at once."""

    def __init__(self, repo: Path, commit: str):
        self.repo, self.commit = repo, commit
        out = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-l", "-z", commit],
                             env=git_env(), capture_output=True, check=True, timeout=120).stdout
        self.blobs: dict[str, tuple[str, int]] = {}
        self.opaque: set[str] = set()  # symlinks and gitlinks are never read
        for entry in out.split(b"\0"):
            if not entry:
                continue
            meta, _, raw = entry.partition(b"\t")
            mode, kind, sha, size = meta.split()
            path = raw.decode("utf-8", "surrogateescape")
            if kind == b"blob" and mode != b"120000":
                self.blobs[path] = (sha.decode(), int(size))
            else:
                self.opaque.add(path)
        self._text: dict[str, str] = {}
        self.rust_syntax: dict = {}  # token count and parsed module body per blob
        self._specs: dict[tuple[str, bool], list | None] = {}

    def __contains__(self, path: str) -> bool:
        return path in self.blobs

    def preload(self, paths) -> None:
        wanted = [p for p in paths if p in self.blobs and self.blobs[p][0] not in self._text
                  and self.blobs[p][1] <= MAX_FILE_BYTES]
        if not wanted:
            return
        blobs = dict(self.blobs[p] for p in wanted)
        if len(blobs) > MAX_FILES or sum(blobs.values()) > MAX_TOTAL_BYTES:
            raise TooLarge(len(blobs))
        names = "".join(sha + "\n" for sha in blobs)
        out = subprocess.run(["git", "-C", str(self.repo), "cat-file", "--batch"], input=names.encode(),
                             env=git_env(), capture_output=True, check=True, timeout=300).stdout
        at = 0
        for _ in blobs:
            end = out.index(b"\n", at)
            header = out[at:end].split()
            if len(header) != 3:  # "<sha> missing" in a partial clone
                at = end + 1
                continue
            size = int(header[2])
            self._text[header[0].decode()] = out[end + 1:end + 1 + size].decode("utf-8", "replace")
            at = end + 2 + size

    def text(self, path: str) -> str | None:
        if path not in self.blobs or self.blobs[path][1] > MAX_FILE_BYTES:
            return None
        self.preload([path])
        return self._text.get(self.blobs[path][0])

    def share(self, other: "Tree") -> None:
        """Use the other tree's cache: most blobs are the same in base and head."""
        self._text, self._specs = other._text, other._specs
        self.rust_syntax = other.rust_syntax

    def specs(self, path: str) -> list | None:
        """Imports as written in the file; None if it cannot be read. Kept per blob: base and head share most."""
        python = path.endswith(PY_SUFFIXES)
        key = (self.blobs[path][0], python)
        if key not in self._specs:
            text, found = self.text(path), None
            if text is not None and python:
                parsed = parse_python(text)
                found = None if parsed is None else [*_python_imports(parsed), *_python_submodules(parsed)]
            elif text is not None:
                try:
                    found = list(_js_imports(text, strict=True))
                except (Unreadable, RecursionError):
                    pass
            self._specs[key] = found
        return self._specs[key]


# --------------------------------------------------------------------------- imports


def _is_type_checking(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING"
            or isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _python_imports(tree: ast.AST):
    """Yield the spelling, execution phase and exception-guard status of each import."""
    stack = [(tree, "load", False)]
    while stack:
        node, when, guarded = stack.pop()
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, (), 0, when, guarded
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield node.module or "", (alias.name,), node.level, when, guarded
        elif isinstance(node, ast.Try):
            stack += [(child, when, True) for child in node.body]
            stack += [(child, when, guarded) for child in (*node.handlers, *node.orelse, *node.finalbody)]
        elif isinstance(node, ast.If) and _is_type_checking(node):
            stack += [(child, "type", guarded) for child in node.body] + [(child, when, guarded) for child in node.orelse]
        elif not isinstance(node, ast.expr):
            inner = "call" if when == "load" and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else when
            stack += [(child, inner, guarded) for child in ast.iter_child_nodes(node)]


def _python_submodules(tree: ast.AST):
    """Modules used as attributes: ``import pkg`` and then ``pkg.web.Handler`` also depends on pkg/web.py.

    Marked like type-only imports: a dependency for the reader, but no proof of what runs or when.
    """
    bound = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in sys.stdlib_module_names:
                    bound[alias.asname or top] = alias.name if alias.asname else top
    found = set()
    for node in ast.walk(tree) if bound else ():
        if isinstance(node, ast.Attribute):
            first, _, rest = _dotted(node).partition(".")
            if first in bound and rest.count(".") < 4:
                found.add(f"{bound[first]}.{rest}")
    for module in sorted(found):
        yield module, (), 0, "type", True


def _js_sources(toks, pairs):
    """Static module declarations and literal import/require calls, with token boundaries."""
    n = len(toks)

    def at(i):
        return toks[i].text if 0 <= i < n and toks[i].kind != "str" else ""

    shadowed_require = any(tok.kind == "name" and tok.text == "require" and at(i + 1) != "("
                           for i, tok in enumerate(toks))
    for i, tok in enumerate(toks):
        if tok.text == "require" and shadowed_require:
            continue
        if tok.kind != "name" or tok.text not in {"import", "export", "require"} or at(i - 1) in {".", "?."}:
            continue
        k = i + 1
        if at(k) == "(" and k + 2 < n and toks[k + 1].kind == "str" and at(k + 2) == ")":
            yield i, k + 1, "dynamic"
            continue
        if tok.text == "require":
            continue
        if tok.text == "import" and k < n and toks[k].kind == "str":
            yield i, k, "load"
            continue
        typed = at(k) == "type" and at(k + 1) != "from"
        k += typed
        default = k < n and toks[k].kind == "name"
        if default:
            k += 1
            k += at(k) == ","
        if at(k) == "{":
            end = pairs[k]
            # A named clause can mix type-only and value imports.
            if not default and end > k + 1:
                starts = [j for j in range(k + 1, end) if j == k + 1 or at(j - 1) == ","]
                typed |= all(at(j) == "type" and toks[j + 1].kind == "name"
                             and at(j + 1) != "as" for j in starts)
            k = end + 1
        elif at(k) == "*":
            k += 1
            if at(k) == "as":
                k += 2
        if at(k) == "from" and k + 1 < n and toks[k + 1].kind == "str":
            yield i, k + 1, "type" if typed else "load"


def _js_imports(text: str, *, strict: bool = False):
    try:
        toks = tokenize(text)
        pairs = bracket_pairs(toks)
    except (Unreadable, RecursionError):
        if strict:
            raise
        return
    for _, k, when in _js_sources(toks, pairs):
        yield toks[k].text, when


def _json_with_comments(text: str):
    kept = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?(?:\*/|\Z)', lambda m: m[1] or "", text, flags=re.S)
    return json.loads(re.sub(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])', lambda m: m[1] or "", kept, flags=re.S))


def _join(directory: str, relative: str) -> str:
    parts: list[str] = []
    for piece in (PurePosixPath(directory) / relative).parts:
        if piece == "..":
            if parts:
                parts.pop()
        elif piece != ".":
            parts.append(piece)
    return "/".join(parts)


@dataclass
class Links:
    """``all[f]``: files f imports. ``runtime[f]``: without type-only imports. ``load[f]``: also without
    the imports a function makes when it is called."""
    all: dict[str, set[str]] = field(default_factory=dict)
    runtime: dict[str, set[str]] = field(default_factory=dict)
    load: dict[str, set[str]] = field(default_factory=dict)
    # Import spelling and its targets, for comparing unchanged callers across trees.
    resolved: dict[str, dict[tuple, set[str]]] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)

    rust: _rust_links.Index | None = None

    def importers(self) -> dict[str, set[str]]:
        back: dict[str, set[str]] = {}
        for source, targets in self.all.items():
            for target in targets:
                back.setdefault(target, set()).add(source)
        return back


def is_source(path: str) -> bool:
    return path.endswith(PY_SUFFIXES + JS_SUFFIXES + (".rs",))


class Resolver:
    def __init__(self, tree: Tree):
        self.tree = tree
        self.modules: dict[str, str | None] = {}
        paths = [p for p in tree.blobs if p.endswith(PY_SUFFIXES)]
        packages = {str(PurePosixPath(p).parent) for p in paths if PurePosixPath(p).name in ("__init__.py", "__init__.pyi")}
        for path in sorted(paths, key=lambda p: (p.endswith(".pyi"), p)):
            pure = PurePosixPath(path)
            root = pure.parent
            while root != root.parent and str(root) in packages:
                root = root.parent
            for prefix in {str(root), ".", "src"}:
                try:
                    parts = pure.relative_to(prefix).with_suffix("").parts
                except ValueError:
                    continue
                name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
                if not name:
                    continue
                known = self.modules.setdefault(name, path)
                if known and known != path and known != path + "i" and path != known + "i":
                    self.modules[name] = None  # two files claim the name: do not guess
        self.aliases: list[tuple[str, str, list[str]]] = []  # (directory of the config, pattern, targets)
        self.ts_bases: dict[str, str | None] = {}
        self.js_packages: dict[str, str] = {}
        configs = [p for p in tree.blobs if "node_modules/" not in p
                   and (PurePosixPath(p).name in _CONFIG_NAMES or PurePosixPath(p).name == "package.json")]
        tree.preload(configs)
        for path in configs:
            directory = str(PurePosixPath(path).parent)
            directory = "" if directory == "." else directory
            tsconfig = PurePosixPath(path).name == "tsconfig.json"
            if tsconfig:
                self.ts_bases[directory] = None
            try:
                data = _json_with_comments(tree.text(path) or "{}")
                if path.endswith("package.json"):
                    if isinstance(data.get("name"), str) and data["name"]:
                        self.js_packages.setdefault(data["name"], directory)
                    continue
                options = data.get("compilerOptions") or {}
                base = _join(directory, options.get("baseUrl") or ".")
                if tsconfig and isinstance(options.get("baseUrl"), str):
                    self.ts_bases[directory] = base
                for pattern, targets in (options.get("paths") or {}).items():
                    self.aliases.append((directory, pattern, [_join(base, t) for t in targets]))
            except (ValueError, AttributeError, TypeError):
                continue
        self.aliases.sort(key=lambda a: (-len(a[0]), -len(a[1])))

    def python(self, path: str, module: str, names, level: int) -> set[str]:
        if level:
            package = PurePosixPath(path).parent
            for _ in range(level - 1):
                package = package.parent
            stem = _join(str(package), module.replace(".", "/")) if module else _join(str(package), ".")
            def find(name: str) -> str | None:
                base = f"{stem}/{name}" if name and stem else name or stem
                return next((c for c in (f"{base}.py", f"{base}/__init__.py", f"{base}.pyi", f"{base}/__init__.pyi")
                             if c.lstrip("/") in self.tree), None)
        else:
            def find(name: str) -> str | None:
                return self.modules.get(f"{module}.{name}" if name else module)
        found = {target for name in names if (target := find(name))}
        # ``from package import submodule`` links to the submodule; anything else, to the module itself.
        if not names or len(found) < len(names):
            if target := find(""):
                found.add(target)
        return found - {path}

    def javascript(self, path: str, module: str) -> str | None:
        def exists(candidate):
            return candidate in self.tree or candidate in self.tree.opaque
        module = module.split("?")[0]
        if module.startswith("."):
            return _module_file(_join(str(PurePosixPath(path).parent), module), exists)
        for directory, pattern, targets in self.aliases:
            if directory and not path.startswith(directory + "/"):
                continue
            head, star, tail = pattern.partition("*")
            if star and module.startswith(head) and module.endswith(tail) and len(module) >= len(head) + len(tail):
                middle = module[len(head):len(module) - len(tail) if tail else None]
            elif not star and module == pattern:
                middle = ""
            else:
                continue
            for target in targets:
                if found := _module_file(target.replace("*", middle, 1), exists):
                    return found
        if self.ts_bases and path.endswith((".ts", ".tsx", ".mts", ".cts")):
            for parent in PurePosixPath(path).parents:
                directory = "" if parent == PurePosixPath(".") else str(parent)
                if directory in self.ts_bases:
                    base = self.ts_bases[directory]
                    if base is not None and (found := _module_file(_join(base, module), exists)):
                        return found
                    break
        for name in (module, "/".join(module.split("/")[:2]), module.split("/")[0]):
            if name in self.js_packages:
                directory, rest = self.js_packages[name], module[len(name):].lstrip("/")
                for inner in ("src/", ""):
                    if found := _module_file(_join(directory or ".", inner + (rest or "index")), exists):
                        return found
        return None


def read_links(tree: Tree, paths=None, resolver: Resolver | None = None) -> Links:
    """Links of ``paths`` (default: every supported source file of the commit)."""
    paths = [p for p in (tree.blobs if paths is None else paths) if p in tree and is_source(p)
             and "node_modules/" not in p]
    if len(paths) > MAX_FILES or sum(tree.blobs[p][1] for p in paths) > MAX_TOTAL_BYTES:
        raise TooLarge(len(paths))
    resolver = resolver or Resolver(tree)
    tree.preload(paths)
    links = Links()
    rust = [p for p in paths if p.endswith(".rs")]
    if rust:
        from . import _rust_links
        links.rust = _rust_links.Index(tree, rust, links)
    for path in paths:
        if path.endswith(".rs"):
            continue
        specs = tree.specs(path)
        every: set[str] = set()
        runtime: set[str] = set()
        load: set[str] = set()
        resolved = links.resolved[path] = {}
        if specs is None:
            links.unreadable.add(path)
        elif path.endswith(PY_SUFFIXES):
            for module, names, level, when, guarded in specs:
                targets = resolver.python(path, module, names, level)
                every |= targets
                if names and module and targets:
                    # A from-import can load both a package initializer and a child module.
                    every.update(resolver.python(path, module, (), level))
                if not guarded:
                    resolved[(module, names, level)] = targets
                if when != "type" and not path.endswith(".pyi"):
                    executable = {t for t in targets if not t.endswith(".pyi")}
                    runtime |= executable
                    if when == "load":
                        load |= executable
        else:
            for module, when in specs:
                target = resolver.javascript(path, module)
                if target and target != path:
                    resolved[(module,)] = {target}
                    if target not in tree:
                        continue
                    every.add(target)
                    if when != "type" and not path.endswith((".d.ts", ".d.mts", ".d.cts")):
                        runtime.add(target)
                        if when == "load":
                            load.add(target)
        links.all[path], links.runtime[path], links.load[path] = every, runtime, load
    return links


def parse_python(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


# --------------------------------------------------------------------------- interfaces


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # pos, both, key, rest, keyrest
    required: bool
    default: str = ""


@dataclass(frozen=True)
class Callable_:
    params: tuple[Param, ...] | None  # None: a class or a value, only its presence is known
    is_async: bool = False
    class_access: bool = False  # classmethod or staticmethod

    def show(self, name: str, rest: str = "*") -> str:
        if self.params is None:
            return name
        out, star = [], False
        for p in self.params:
            if p.kind == "key" and not star:
                out.append("*")
                star = True
            star = star or p.kind == "rest"
            mark = {"rest": rest, "keyrest": "**"}.get(p.kind, "")
            out.append(mark + p.name + (f"={p.default}" if p.default else "" if p.required or mark else "?"))
        return f"{'async ' if self.is_async else ''}{name}({', '.join(out)})"


def _python_params(node, method: bool) -> tuple[Param, ...]:
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    params = [Param(a.arg, "pos" if i < len(args.posonlyargs) else "both", d is None, ast.unparse(d) if d else "")
              for i, (a, d) in enumerate(zip(positional, defaults))]
    static = any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in node.decorator_list)
    if method and params and not static:
        params = params[1:]
    if args.vararg:
        params.append(Param(args.vararg.arg, "rest", False))
    params += [Param(a.arg, "key", d is None, ast.unparse(d) if d else "") for a, d in zip(args.kwonlyargs, args.kw_defaults)]
    if args.kwarg:
        params.append(Param(args.kwarg.arg, "keyrest", False))
    return tuple(params)


# Standard decorators that leave the arguments of a function as they are written.
_KEEP_ARGUMENTS = {"contextlib.contextmanager", "contextlib.asynccontextmanager", "functools.lru_cache",
                   "functools.cache", "typing.final", "typing.no_type_check", "warnings.deprecated"}


def _standard_names(tree: ast.Module) -> dict[str, str]:
    """Names bound once in the module, by a plain import: local name -> what it is."""
    imported = {}
    for item in tree.body:
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            for alias in item.names:
                full = f"{'.' * item.level}{item.module or ''}.{alias.name}" if isinstance(item, ast.ImportFrom) else alias.name
                imported[alias.asname or alias.name] = full
    bound = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            if node.name == "*":
                return {}
            bound[node.asname or node.name.split(".")[0]] += 1
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound[node.id] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound[node.name] += 1
    return {name: full for name, full in imported.items() if bound[name] == 1}


def _decorators(node, standard: dict[str, str]) -> list[str]:
    """Full names of the decorators: "functools.cache"; "" for one that is not known."""
    names = []
    for decorator in node.decorator_list:
        first, _, rest = _dotted(decorator.func if isinstance(decorator, ast.Call) else decorator).partition(".")
        full = standard.get(first, "")
        names.append(f"{full}.{rest}" if full and rest else full)
    return names


def _binds_by_hand(tree: ast.Module) -> bool:
    """Whether names can be put into the module by hand: globals()[name] = ..., setattr(sys.modules[__name__], ...).

    Reading is no sign of that: globals().get(name), vars(other), locals() inside a function.
    """
    stack: list[tuple[ast.AST, bool, bool]] = [(tree, False, False)]  # node, in a function or class, only read
    while stack:
        node, inside, read = stack.pop()
        if (isinstance(node, ast.Attribute) and node.attr == "modules"
                or isinstance(node, ast.Name) and node.id in {"globals", "locals", "vars", "exec"}):
            return True
        children = list(ast.iter_child_nodes(node))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            other = name == "vars" and node.args and not any(isinstance(n, ast.Name) and n.id == "__name__"
                                                             for a in node.args for n in ast.walk(a))
            if other or name == "globals" and read or name in {"locals", "vars"} and not node.args and inside:
                children.remove(node.func)
        inside = inside or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))
        read = (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) or isinstance(node, ast.Compare)
                or isinstance(node, ast.Attribute) and node.attr in {"get", "items", "keys", "values", "copy"})
        stack += [(child, inside, read) for child in children]
    return False


def python_interface(text: str) -> tuple[dict[str, Callable_], bool] | None:
    """Public names of a module: (name -> shape, whether the list is complete)."""
    tree = parse_python(text)
    if tree is None:
        return None
    found: dict[str, Callable_] = {}
    complete = True
    standard = _standard_names(tree)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decorators = _decorators(node, standard)
            known = node.name not in found and _KEEP_ARGUMENTS.issuperset(decorators)
            found[node.name] = Callable_(_python_params(node, False) if known else None, isinstance(node, ast.AsyncFunctionDef)
                                         and "contextlib.asynccontextmanager" not in decorators)
        elif isinstance(node, ast.ClassDef):
            found[node.name] = Callable_(None)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key = f"{node.name}.{item.name}"
                    simple = all(isinstance(d, ast.Name) and d.id in {"staticmethod", "classmethod"}
                                 for d in item.decorator_list)
                    custom_init = item.name == "__init__" and (node.bases or node.keywords or node.decorator_list)
                    params = _python_params(item, True) if simple and not custom_init and key not in found else None
                    found[key] = Callable_(params, isinstance(item, ast.AsyncFunctionDef), simple and bool(item.decorator_list))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    complete = False
                found[alias.asname or alias.name.split(".")[0]] = Callable_(None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                        found[name.id] = Callable_(None)
        elif not isinstance(node, (ast.Expr, ast.Pass)):
            # Control flow can bind a name with several signatures: only its presence is known.
            for inner in ast.walk(node):
                if isinstance(inner, (ast.Import, ast.ImportFrom)):
                    complete = complete and all(alias.name != "*" for alias in inner.names)
                    found.update({alias.asname or alias.name.split(".")[0]: Callable_(None) for alias in inner.names})
                if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    found[inner.name] = Callable_(None)
                elif isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store):
                    found[inner.id] = Callable_(None)
    return found, complete and "__getattr__" not in found and not _binds_by_hand(tree)


def _js_params(toks, start: int, end: int, pairs) -> tuple[Param, ...]:
    params, i = [], start
    while i < end:
        if toks[i].text == "@":  # parameter decorator
            i += 2
            if i < end and toks[i].text == "(":
                i = pairs[i] + 1
            continue
        while toks[i].kind == "name" and toks[i].text in {"public", "private", "protected", "readonly"} \
                and i + 1 < end and toks[i + 1].kind == "name":
            i += 1
        rest = toks[i].text == "..."
        i += rest
        name = toks[i].text if toks[i].kind == "name" else "{…}" if toks[i].text == "{" else "[…]"
        required, depth_angle = not rest, 0
        while i < end:
            text = toks[i].text if toks[i].kind == "punct" else ""
            if text in {"(", "[", "{"}:
                i = pairs[i]
            elif text == "<":
                depth_angle += 1
            elif text in {">", ">>", ">>>"}:
                depth_angle = max(0, depth_angle - len(text))
            elif text == "," and not depth_angle:
                break
            elif text == "=" and not depth_angle:
                required = False
            elif text == "?" and i + 1 < end and toks[i + 1].text == ":" and not depth_angle:
                required = False
            i += 1
        if name != "this":
            params.append(Param(name, "rest" if rest else "pos", required))
        i += 1
    return tuple(params)


def js_interface(text: str) -> tuple[dict[str, Callable_], bool] | None:
    """Exported names of an ES module: (name -> shape, whether the list is complete)."""
    try:
        toks = tokenize(text)
        pairs = bracket_pairs(toks)
        found: dict[str, Callable_] = {}
        complete, i, n = True, 0, len(toks)

        def text_at(k: int) -> str:
            return toks[k].text if 0 <= k < n else ""

        def skip_generics(k: int) -> int:
            if text_at(k) != "<":
                return k
            depth = 0
            while k < n:
                piece = text_at(k)
                if piece in {"(", "[", "{"} and toks[k].kind == "punct":
                    k = pairs[k]
                elif piece == "<":
                    depth += 1
                elif piece in {">", ">>", ">>>"}:
                    depth -= len(piece)
                    if depth <= 0:
                        return k + 1
                k += 1
            return k

        def function_at(k: int, is_async: bool) -> Callable_:
            k = skip_generics(k)
            if text_at(k) != "(":
                return Callable_(None)
            return Callable_(_js_params(toks, k + 1, pairs[k], pairs), is_async)

        while i < n:
            tok = toks[i]
            if tok.kind == "punct" and tok.text in {"(", "[", "{"}:
                i = pairs[i] + 1
                continue
            if tok.kind == "name" and tok.text in {"module", "exports"} and text_at(i + 1) == ".":
                complete = False  # CommonJS: names can be added in many ways
            if tok.kind != "name" or tok.text != "export" or text_at(i - 1) == ".":
                i += 1
                continue
            i += 1
            default = text_at(i) == "default"
            i += default
            while text_at(i) in {"declare", "abstract"}:
                i += 1
            is_async = text_at(i) == "async"
            i += is_async
            word = text_at(i)
            if default and word != "function":
                found["default"] = Callable_(None)
            elif word == "type" and text_at(i + 1) == "*":
                complete = False
            elif word == "*":
                if text_at(i + 1) == "as":
                    found[text_at(i + 2)] = Callable_(None)
                else:
                    complete = False
            elif word == "{" or word == "type" and text_at(i + 1) == "{":
                opening = i if word == "{" else i + 1
                piece: list[str] = []
                for k in range(opening + 1, pairs[opening] + 1):
                    if text_at(k) in {",", "}"}:
                        if piece:
                            found.setdefault(piece[-1], Callable_(None))
                        piece = []
                    else:
                        piece.append(text_at(k))
                i = pairs[opening]
            elif word == "function":
                k = i + 1 + (text_at(i + 1) == "*")
                name = text_at(k) if k < n and toks[k].kind == "name" else ""
                shape = function_at(k + bool(name), is_async)
                key = "default" if default else name
                old = found.get(key)
                found[key] = shape if old is None else Callable_(None)  # overloads: only presence is compared
            elif word in {"const", "let", "var"} and text_at(i + 1) in {"{", "["}:
                complete = False
            elif word in {"const", "let", "var"} and text_at(i + 1) != "enum":
                name, k = text_at(i + 1), i + 2
                shape = Callable_(None)
                if text_at(k) == "=":
                    wait = text_at(k + 1) == "async"
                    k += 1 + wait
                    after = skip_generics(k)
                    if text_at(after) == "(":
                        close = pairs[after]
                        if text_at(close + 1) in {"=>", ":"}:
                            shape = function_at(after, wait)
                    elif text_at(k) == "function":
                        shape = function_at(k + 1 + (toks[k + 1].kind == "name"), wait)
                found[name] = shape
                j = i + 2
                while j < n and text_at(j) not in {";", "export", "import"}:
                    if text_at(j) == ",":
                        complete = False
                        break
                    j = pairs.get(j, j) + 1
            elif word in {"class", "interface", "type", "enum", "namespace", "const"}:
                found[text_at(i + 1 + (word == "const"))] = Callable_(None)
            i += 1
        found.pop("", None)
        return found, complete
    except (Unreadable, IndexError, KeyError, RecursionError):
        return None


def interface(path: str, text: str):
    return python_interface(text) if path.endswith(PY_SUFFIXES) else js_interface(text)


def still_callable(old: Callable_, new: Callable_, python: bool) -> bool:
    """Whether every call that fitted the old parameters still fits the new ones."""
    if old.params is None or new.params is None:
        return True
    if python and old.is_async != new.is_async:  # in JavaScript both may return a promise
        return False
    if not python:
        fixed = [p for p in new.params if p.kind != "rest"]
        required = max((i + 1 for i, p in enumerate(fixed) if p.required), default=0)
        old_fixed = [p for p in old.params if p.kind != "rest"]
        old_required = max((i + 1 for i, p in enumerate(old_fixed) if p.required), default=0)
        takes_rest = any(p.kind == "rest" for p in new.params)
        return required <= old_required and (takes_rest or len(fixed) >= len(old_fixed))
    fresh = {p.name: p for p in new.params}
    rest = any(p.kind == "rest" for p in new.params)
    keyrest = any(p.kind == "keyrest" for p in new.params)
    if any(p.kind in {"rest", "keyrest"} and not (rest if p.kind == "rest" else keyrest) for p in old.params):
        return False
    new_positional = [p for p in new.params if p.kind in {"pos", "both"}]
    old_positional = [p for p in old.params if p.kind in {"pos", "both"}]
    for index, p in enumerate(old_positional):
        if index < len(new_positional):
            q = new_positional[index]
            if p.kind == "both" and (q.name != p.name or q.kind == "pos") and not (keyrest and p.name not in fresh):
                return False
            if q.required and not p.required:
                return False
        elif not rest:
            return False
    for p in old.params:
        if p.kind == "key":
            q = fresh.get(p.name)
            if q is None and not keyrest or q is not None and (q.kind not in {"key", "both"} or q.required and not p.required):
                return False
    old_names = {p.name for p in old.params if p.kind in {"both", "key"}}
    return not any(p.required and (p.kind == "key" and p.name not in old_names
                                   or p.kind in {"pos", "both"} and i >= len(old_positional))
                   for p, i in ((p, new_positional.index(p) if p in new_positional else -1) for p in new.params))


# --------------------------------------------------------------------------- uses

ANY = -1  # a call whose arguments cannot be counted (*args, a spread)


@dataclass(frozen=True)
class Use:
    """One use of an imported name. ``args``: positional count, ``keys``: keyword names; None: not a call."""
    line: int
    args: int | None = None
    keys: tuple[str, ...] = ()


@dataclass
class Imports:
    """What one file binds: (target file, name there) per local name, and whole modules."""
    names: dict[str, tuple[str, str, int]] = field(default_factory=dict)  # local -> file, remote name, line
    modules: dict[str, str] = field(default_factory=dict)  # local (dotted for Python) -> file
    exported: dict[str, tuple[str, str]] = field(default_factory=dict)  # name offered on -> file, remote name
    shadowed: set[str] = field(default_factory=set)
    stars: set[str] = field(default_factory=set)  # files everything is re-exported from


def _python_bindings(path: str, tree: ast.Module, resolver: Resolver) -> Imports:
    found = Imports()
    top_level = set(tree.body)
    star_count = 0
    for node in ast.walk(tree):
        if node not in top_level and isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                found.shadowed.add(alias.asname or alias.name.split(".")[0])
                if isinstance(node, ast.ImportFrom):
                    for target in (resolver.python(path, node.module or "", (), node.level)
                                   & resolver.python(path, node.module or "", (alias.name,), node.level)):
                        found.names[f"import {node.lineno} {alias.name}"] = (target, alias.name, node.lineno)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                for target in resolver.python(path, alias.name, (), 0):
                    found.modules[alias.asname or alias.name] = target
        elif isinstance(node, ast.ImportFrom):
            whole = resolver.python(path, node.module or "", (), node.level)
            for alias in node.names:
                if alias.name == "*":
                    star_count += 1
                    found.stars |= whole
                    continue
                local = alias.asname or alias.name
                targets = resolver.python(path, node.module or "", (alias.name,), node.level)
                if len(targets) != 1:
                    continue
                target = next(iter(targets))
                if targets == whole:
                    found.names[local] = found.exported[local] = (target, alias.name, node.lineno)
                else:
                    found.modules[local] = target
    if star_count != 1:
        found.stars.clear()
    found.shadowed |= {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    found.shadowed |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    found.exported = {k: v[:2] for k, v in found.exported.items() if k not in found.shadowed}
    return found


def _js_bindings(path: str, toks, pairs, resolver: Resolver) -> Imports:
    found, n = Imports(), len(toks)
    opening_of = {close: opening for opening, close in pairs.items()}

    def text_at(k: int) -> str:
        return toks[k].text if 0 <= k < n and toks[k].kind != "str" else ""

    def braces(k: int, separator: str) -> list[tuple[str, str, int]]:
        out, piece = [], []
        for j in range(k + 1, pairs[k] + 1):
            if text_at(j) in {",", "}"}:
                words = [t for t in piece if t.text != separator]
                if len(words) > 1 and words[0].text == "type":
                    words = words[1:]
                if words and all(w.kind == "name" for w in words):
                    out.append((words[0].text, words[-1].text, words[0].line))
                piece = []
            else:
                piece.append(toks[j])
        return out

    for i, tok in enumerate(toks):
        if tok.kind != "name" or text_at(i - 1) == ".":
            continue
        if tok.text in {"import", "export"}:
            j, parts = i + 1, []
            while j < n and toks[j].kind != "str" and text_at(j) not in {"=", ";", "(", "import", "export"}:
                parts.append(j)
                j = pairs[j] + 1 if text_at(j) == "{" and toks[j].kind == "punct" else j + 1
            if j >= n or toks[j].kind != "str" or not parts or text_at(parts[-1]) != "from":
                continue
            target = resolver.javascript(path, toks[j].text)
            if not target or target == path:
                continue
            for at, k in enumerate(parts[:-1]):
                word = text_at(k)
                if word == "{":
                    for remote, local, line in braces(k, "as"):
                        if tok.text == "import":
                            found.names[local] = (target, remote, line)
                        else:
                            found.exported[local] = (target, remote)
                            found.names[f"export {local}"] = (target, remote, line)
                elif word == "*":
                    if text_at(k + 1) == "as":
                        found.modules[text_at(k + 2)] = target
                    elif tok.text == "export":
                        found.stars.add(target)
                elif at == 0 and toks[k].kind == "name" and word != "type" and tok.text == "import":
                    found.names[word] = (target, "default", tok.line)
        elif tok.text == "require" and text_at(i + 1) == "(" and i + 2 < n and toks[i + 2].kind == "str" and text_at(i - 1) == "=":
            target = resolver.javascript(path, toks[i + 2].text)
            if target and target != path and text_at(i - 2) == "}":
                for remote, local, line in braces(opening_of[i - 2], ":"):
                    found.names[local] = (target, remote, line)
            elif target and target != path and toks[i - 2].kind == "name":
                found.modules[text_at(i - 2)] = target
    # ``import { a } from "./x"; export { a }`` offers a on.
    for i, tok in enumerate(toks):
        if tok.kind == "name" and tok.text == "export" and text_at(i + 1) == "{" and text_at(pairs[i + 1] + 1) != "from":
            for local, public, _ in braces(i + 1, "as"):
                if local in found.names:
                    found.exported[public] = found.names[local][:2]
    return found


class Uses:
    """Finds how files of one commit use a name that another file offers. Parsed files are cached."""

    def __init__(self, tree: Tree, resolver: Resolver):
        self.tree, self.resolver = tree, resolver
        self._read: dict[str, tuple[Imports, object] | None] = {}

    def _file(self, path: str):
        if path not in self._read:
            self._read[path] = None
            text = self.tree.text(path)
            if text is not None and path.endswith(PY_SUFFIXES):
                parsed = parse_python(text)
                if parsed is not None:
                    self._read[path] = (_python_bindings(path, parsed, self.resolver), _PythonBody(parsed))
            elif text is not None:
                try:
                    toks = tokenize(text)
                    pairs = bracket_pairs(toks)
                    imports = _js_bindings(path, toks, pairs, self.resolver)
                    if imports.stars:
                        public = js_interface(text)
                        if public is None:
                            imports.stars.clear()
                        else:
                            imports.shadowed.update(public[0])
                    self._read[path] = (imports, _JsBody(toks, pairs))
                except (Unreadable, IndexError, KeyError, RecursionError):
                    pass
        return self._read[path]

    def offered(self, home: str, name: str, importers) -> set[tuple[str, str]]:
        """(file, name) pairs under which ``name`` of ``home`` can be imported, re-exports included."""
        known, edge = {(home, name)}, {(home, name)}
        for _ in range(4):
            fresh = set()
            for target, remote in edge:
                for path in importers.get(target, ()):
                    read = self._file(path)
                    if read is None:
                        continue
                    fresh |= {(path, public) for public, source in read[0].exported.items() if source == (target, remote)}
                    if (target in read[0].stars and len(read[0].stars) == 1 and remote not in read[0].exported
                            and remote not in read[0].shadowed and remote not in read[0].names
                            and not (remote == "default" and not path.endswith(PY_SUFFIXES))):
                        fresh.add((path, remote))
            edge = fresh - known
            known |= edge
        return known

    def find(self, path: str, offers: set[tuple[str, str]], method: str | None = None,
             class_access: bool = False) -> list[Use]:
        read = self._file(path)
        if read is None:
            return []
        imports, body = read
        local = {name: line for name, (target, remote, line) in imports.names.items() if (target, remote) in offers}
        modules = {name: {r for t, r in offers if t == target} for name, target in imports.modules.items()
                   if any(t == target for t, _ in offers)}
        if not local and not modules:
            return []
        if isinstance(body, _PythonBody):
            return _python_uses(body, local, modules, method, class_access, imports.shadowed)
        return _js_uses(body, local, modules, path)


def _dotted(node) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        if len(parts) >= 64:
            return ""  # indexing every full prefix of a deep chain takes quadratic space
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


class _PythonBody:
    """What the search for uses needs from one parsed file, collected in one walk."""

    def __init__(self, tree: ast.Module):
        self.calls: dict[str, list[ast.Call]] = {}
        self.attributes: dict[str, list[int]] = {}
        self.assigned: list[ast.Assign | ast.AnnAssign] = []
        self.arguments: list[ast.arg] = []
        self.bound: set[str] = set()  # names the file binds itself: arguments, variables, functions, classes
        self.optional: set[int] = set()  # ``try: from x import a`` with ``except ImportError`` is ready for a missing name
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if name := _dotted(node.func):
                    self.calls.setdefault(name, []).append(node)
            elif isinstance(node, ast.Attribute):
                if name := _dotted(node):
                    self.attributes.setdefault(name, []).append(node.lineno)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                self.assigned.append(node)
            elif isinstance(node, ast.arg):
                self.arguments.append(node)
                self.bound.add(node.arg)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.bound.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                self.bound.add(node.id)
            elif isinstance(node, ast.Try) and node.handlers:
                self.optional |= {inner.lineno for statement in node.body for inner in ast.walk(statement)
                                  if isinstance(inner, ast.ImportFrom)}
        self.counts = Counter(n.arg for n in self.arguments)


def _python_uses(body: _PythonBody, local: dict[str, int], modules: dict[str, set[str]], method: str | None,
                 class_access: bool, rebound: set[str]) -> list[Use]:
    wanted = set(local) | {f"{name}.{remote}" for name, remotes in modules.items() for remote in remotes}

    def is_owner(node) -> bool:
        return _dotted(node) in wanted

    def annotated(node) -> bool:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value.strip() in wanted
        return node is not None and is_owner(node)

    uses = [] if method else [Use(line) for line in local.values() if line not in body.optional]
    # A name that the file also binds itself (an argument, a variable) may be something else.
    wanted = {name for name in wanted if name.split(".")[0] not in rebound and name.split(".")[0] not in body.bound}
    if method and wanted:
        # Class attribute access may be unbound. Only infer the receiver for instances.
        objects = set(wanted) if class_access else set()
        for node in body.assigned:
            made = isinstance(node.value, ast.Call) and is_owner(node.value.func)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if made or isinstance(node, ast.AnnAssign) and annotated(node.annotation):
                objects |= {name for t in targets if (name := _dotted(t)) and name.split(".")[0] not in body.counts}
        objects |= {n.arg for n in body.arguments if body.counts[n.arg] == 1 and annotated(n.annotation)}
        # A name that is also bound to something else is not followed.
        if objects:
            for node in body.assigned:
                if isinstance(node, ast.Assign) and not (isinstance(node.value, ast.Call) and is_owner(node.value.func)):
                    objects -= {_dotted(t) for t in node.targets} - wanted
        wanted = {f"{name}.{method}" for name in objects}
    for name in wanted:
        for node in body.calls.get(name, ()):
            spread = any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords)
            uses.append(Use(node.lineno, ANY if spread else len(node.args), tuple(k.arg or "" for k in node.keywords)))
        if not method:
            uses += [Use(line) for line in body.attributes.get(name, ())]
    return uses


class _JsBody:
    """Tokens of one file with the places of every name and the tokens that belong to static imports."""

    def __init__(self, toks, pairs):
        self.toks, self.pairs = toks, pairs
        self.places: dict[str, list[int]] = {}
        for i, tok in enumerate(toks):
            if tok.kind == "name":
                self.places.setdefault(tok.text, []).append(i)
        self.declarations = {j for start, end, when in _js_sources(toks, pairs) if when != "dynamic"
                             for j in range(start, end + 1)}
        # JSX children can look exactly like calls to this lightweight tokenizer.
        self.markup = any(t.text == "<" and toks[i + 1].text in {"/", ">"} for i, t in enumerate(toks[:-1]))


def _js_uses(body: _JsBody, local: dict[str, int], modules: dict[str, set[str]], path: str) -> list[Use]:
    toks, pairs = body.toks, body.pairs
    uses, n = [Use(line) for line in local.values()], len(toks)
    if body.markup and path.endswith((".jsx", ".tsx")):
        return uses
    typescript = path.endswith((".ts", ".mts", ".cts", ".tsx"))
    own = {name for name in {*local, *modules} for i in body.places.get(name, ()) if i not in body.declarations
           and (toks[i + 1].text if i + 1 < n else "") not in {"(", "<", ".", "?."}}
    local = {name: line for name, line in local.items() if name not in own}
    modules = {name: values for name, values in modules.items() if name not in own}
    for i in sorted(i for name in {*local, *modules} for i in body.places.get(name, ())):
        tok, after = toks[i], i + 1
        previous = toks[i - 1].text if i else ""
        if tok.text in modules and previous not in {".", "?."} and after + 1 < n and toks[after].text == "." and toks[after + 1].text in modules[tok.text]:
            uses.append(Use(tok.line))
            after += 2
        elif tok.text not in local or previous in {".", "function", "?."}:
            continue
        if (typescript and after + 3 < n and toks[after].text == "<" and toks[after + 1].kind == "name"
                and toks[after + 2].text == ">"):
            after += 3
        if after >= n or toks[after].text != "(" or toks[after].kind != "punct":
            continue
        close = pairs[after]
        if close + 1 < n and toks[close + 1].text in {"{", "=>"}:  # a method or function that shadows the name
            continue
        count, spread, k = int(close > after + 1), False, after + 1
        while k < close:
            piece = toks[k].text if toks[k].kind == "punct" else ""
            if piece in {"(", "[", "{"}:
                k = pairs[k]
            elif piece == "<":
                spread = True  # generics or a comparison: do not count commas
            elif piece == "...":
                spread = True
            elif piece == "," and k + 1 < close:
                count += 1
            k += 1
        uses.append(Use(tok.line, ANY if spread else count))
    return uses


def fits(use: Use, shape: Callable_, python: bool) -> bool:
    """Whether a call certainly or possibly fits; only a certain mismatch gives False."""
    if use.args is None or use.args == ANY or shape.params is None:
        return True
    positional = [p for p in shape.params if p.kind in {"pos", "both"}]
    rest = any(p.kind == "rest" for p in shape.params)
    if use.args > len(positional) and not rest:
        return False
    if not python:
        return use.args >= max((i + 1 for i, p in enumerate(positional) if p.required), default=0)
    given = {p.name for p in positional[:use.args]}
    by_key = {p.name for p in shape.params if p.kind in {"both", "key"}}
    keyrest = any(p.kind == "keyrest" for p in shape.params)
    if any(k in given and k in by_key or k not in by_key and not keyrest for k in use.keys):
        return False
    return all(p.name in given or (p.kind != "pos" and p.name in use.keys) for p in shape.params if p.required)
