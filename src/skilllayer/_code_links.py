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
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ._js_test_integrity import JS_SUFFIXES, Unreadable, _module_file, bracket_pairs
from ._js_review_syntax import Declarations, review_tokens

if TYPE_CHECKING:
    from . import _rust_links

PY_SUFFIXES = (".py", ".pyi")
_JSX_SUFFIXES = (".jsx", ".tsx", ".js", ".mjs", ".cjs")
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
        self._specs: dict[tuple[str, bool, bool], list | None] = {}
        self._python_syntax: dict[str, _PythonSyntax | None] = {}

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
        self._python_syntax = other._python_syntax

    def python_syntax(self, path: str) -> _PythonSyntax | None:
        if path not in self.blobs:
            return None
        blob = self.blobs[path][0]
        if blob not in self._python_syntax:
            text = self.text(path)
            tree = parse_python(text) if text is not None else None
            self._python_syntax[blob] = _PythonSyntax(tree) if tree is not None else None
        return self._python_syntax[blob]

    def specs(self, path: str) -> list | None:
        """Imports as written in the file; None if it cannot be read. Kept per blob: base and head share most."""
        python = path.endswith(PY_SUFFIXES)
        jsx = path.endswith(_JSX_SUFFIXES)
        key = (self.blobs[path][0], python, jsx)
        if key not in self._specs:
            text, found = self.text(path), None
            if text is not None and python:
                parsed = parse_python(text)
                found = None if parsed is None else [*_python_imports(parsed), *_python_submodules(parsed)]
            elif text is not None:
                try:
                    found = list(_js_imports(text, strict=True, jsx=jsx))
                except (Unreadable, RecursionError):
                    pass
            self._specs[key] = found
        return self._specs[key]


# --------------------------------------------------------------------------- imports


def _is_type_checking(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING"
            or isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _reachable_children(node):
    if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
        return node.body if node.test.value else node.orelse
    return ast.iter_child_nodes(node)


def _reachable_nodes(tree):
    pending = deque([tree])
    while pending:
        node = pending.popleft()
        yield node
        pending.extend(_reachable_children(node))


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
            stack += [(child, inner, guarded) for child in _reachable_children(node)]


def _python_submodules(tree: ast.AST):
    """Modules used as attributes: ``import pkg`` and then ``pkg.web.Handler`` also depends on pkg/web.py.

    Marked like type-only imports: a dependency for the reader, but no proof of what runs or when.
    """
    bound = {}
    for node in _reachable_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in sys.stdlib_module_names:
                    bound[alias.asname or top] = alias.name if alias.asname else top
    found = set()
    for node in _reachable_nodes(tree) if bound else ():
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


def _js_imports(text: str, *, strict: bool = False, jsx: bool = False):
    try:
        toks = review_tokens(text, jsx)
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
    # JS/TS: sources whose build output f seems to import. A guess: it can only join parts, never prove a link.
    built: dict[str, set[str]] = field(default_factory=dict)

    rust: _rust_links.Index | None = None

    def importers(self) -> dict[str, set[str]]:
        back: dict[str, set[str]] = {}
        for source, targets in self.all.items():
            for target in targets:
                back.setdefault(target, set()).add(source)
        return back


_BUILD_OUTPUTS = {"lib", "es", "esm", "cjs", "umd", "dist", "build", "out"}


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

    def python_star(self, path: str, module: str, level: int) -> str | None:
        """Resolve the source of a star import to an unambiguous runtime file."""
        if level:
            directory = PurePosixPath(path).parent
            if level - 1 >= len(directory.parts):
                return None
            for _ in range(level - 1):
                directory = directory.parent
            stem = _join(str(directory), module.replace(".", "/"))
        else:
            target = self.modules.get(module)
            if not target or module.split(".")[0] in sys.stdlib_module_names:
                return None
            stem = target.removesuffix("/__init__.py") if target.endswith("/__init__.py") else target.removesuffix(".py")
            suffix = module.replace(".", "/")
            if stem not in {suffix, f"src/{suffix}"}:
                if not stem.endswith(f"/{suffix}") or not path.startswith(stem[:-len(suffix)]):
                    return None
        def candidates_at(stem: str):
            return (f"{stem}.py", f"{stem}/__init__.py")

        if not level and any(candidate in self.tree.opaque
                             for root in ("", "src/") for candidate in candidates_at(f"{root}{suffix}")):
            return None
        candidates = [candidate for candidate in candidates_at(stem)
                      if candidate in self.tree or candidate in self.tree.opaque]
        return candidates[0] if len(candidates) == 1 and candidates[0] in self.tree else None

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

    def javascript_built(self, path: str, module: str) -> set[str]:
        """Sources that ``../lib/S3.js`` or ``package/es/lib/Base`` may be built from; the output itself is not in git."""
        module = module.split("?")[0]
        if module.startswith("."):
            root, target = "", _join(str(PurePosixPath(path).parent), module)
        else:
            name = next((n for n in ("/".join(module.split("/")[:2]), module.split("/")[0]) if n in self.js_packages), None)
            if name is None:
                return set()
            root, target = self.js_packages[name], module[len(name):].lstrip("/")
        parts, found = [p for p in target.split("/") if p], set()
        for start, part in enumerate(parts):
            if part not in _BUILD_OUTPUTS:
                continue
            end = start + 1
            while True:
                before, rest = "/".join([root, *parts[:start]]).strip("/"), "/".join(parts[end:]) or "index"
                for inner in ("src/", ""):
                    if source := _module_file(_join(before or ".", inner + rest), lambda c: c in self.tree):
                        found.add(source)
                if end >= len(parts) or parts[end] not in _BUILD_OUTPUTS:
                    break
                end += 1
        return found - {path}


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
                if not guarded and when != "type":
                    resolved[(module, names, level)] = targets
                if when != "type" and not path.endswith(".pyi"):
                    executable = {t for t in targets if not t.endswith(".pyi")}
                    runtime |= executable
                    if when == "load":
                        load |= executable
        else:
            for module, when in specs:
                target = resolver.javascript(path, module)
                if target is None and (sources := resolver.javascript_built(path, module)):
                    links.built.setdefault(path, set()).update(sources)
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


def _bound_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.alias):
        return node.asname or node.name.split(".")[0]
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return node.id
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler,
                         ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def _assignment(node: ast.AST):
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
        return [node.target], node.value
    if isinstance(node, ast.Assign):
        return node.targets, node.value
    return [], None


def _standard_names(tree: ast.Module, star_names: set[str], last_unknown_star: int,
                    local_modules: set[str]) -> dict[str, tuple[str, int]]:
    """Track plain imports and aliases that have no competing bindings in this module."""
    bound = Counter()
    patched = set()
    alias_sources: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if name := _bound_name(node):
            bound[name] += 1
        if isinstance(node, ast.Attribute) and (isinstance(node.ctx, (ast.Store, ast.Del)) or node.attr == "__dict__"):
            patched.add(_dotted(node.value).partition(".")[0])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"setattr", "delattr", "vars"}:
            if node.args:
                patched.add(_dotted(node.args[0]).partition(".")[0])
        targets, value = _assignment(node)
        if targets and (source := _dotted(value).partition(".")[0]):
            for target in targets:
                if isinstance(target, ast.Name):
                    alias_sources.setdefault(target.id, set()).add(source)
    known: dict[str, tuple[str, int]] = {}
    # A star with an unknown name list may rebind any earlier decorator import.
    for item in tree.body:
        bindings = []
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            for alias in item.names:
                if isinstance(item, ast.ImportFrom):
                    if item.level or not item.module:
                        continue
                    full = f"{item.module}.{alias.name}"
                else:
                    full = alias.name if alias.asname else alias.name.split(".")[0]
                bindings.append((_bound_name(alias), full))
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            targets, value = _assignment(item)
            full = _standard_reference(value, known, item.lineno)
            bindings.extend((t.id, full) for t in targets if isinstance(t, ast.Name))
        for name, full in bindings:
            if (full and full.partition(".")[0] not in local_modules and bound[name] == 1
                    and name not in star_names and item.lineno > last_unknown_star):
                known[name] = full, item.lineno
    # Mutations through an alias of the module can also replace a standard decorator.
    pending = list(patched)
    while pending:
        sources = alias_sources.get(pending.pop(), set()) - patched
        patched.update(sources)
        pending.extend(sources)
    unsafe = {full for name, (full, _) in known.items() if name in patched}
    return {name: value for name, value in known.items()
            if value[0] not in unsafe and value[0].partition(".")[0] not in unsafe}


def _standard_reference(node, standard: dict[str, tuple[str, int]], line: int) -> str:
    first, _, rest = _dotted(node).partition(".")
    full, bound_at = standard.get(first, ("", line))
    if bound_at >= line:
        return ""
    return f"{full}.{rest}" if rest else full


def _decorators(node, standard: dict[str, tuple[str, int]]) -> list[str]:
    """Full names of the decorators: "functools.cache"; "" for one that is not known."""
    names = []
    for decorator in node.decorator_list:
        called = isinstance(decorator, ast.Call)
        full = _standard_reference(decorator.func if called else decorator, standard, decorator.lineno)
        if called and full == "functools.cache":
            full = ""
        if called and full == "functools.lru_cache":
            # An lru_cache call can also wrap a function directly. Recognize only cache configuration.
            def size(value):
                if isinstance(value, ast.UnaryOp) and isinstance(value.op, (ast.UAdd, ast.USub)):
                    return isinstance(value.operand, ast.Constant) and type(value.operand.value) is int
                return isinstance(value, ast.Constant) and (value.value is None or type(value.value) is int)

            def flag(value):
                return isinstance(value, ast.Constant) and type(value.value) is bool

            args = decorator.args
            keywords = {k.arg: k.value for k in decorator.keywords}
            if (len(args) > 2 or len(keywords) != len(decorator.keywords)
                    or args and ("maxsize" in keywords or not size(args[0]))
                    or len(args) == 2 and ("typed" in keywords or not flag(args[1]))
                    or any(not (key == "maxsize" and size(value) or key == "typed" and flag(value))
                           for key, value in keywords.items())):
                full = ""
        names.append(full)
    return names


def _is_star(node: ast.AST) -> bool:
    return isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)


def _registry_can_bind(tree: ast.Module, path: str) -> bool:
    """Look for an escape of sys.modules or an access that may refer to this module."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    sys_names, table_names = {"sys"}, set()
    loads: dict[str, list[ast.Name]] = {}
    assigned: dict[str, set[str]] = {}
    keys: dict[str, set[str]] = {}
    parts = PurePosixPath(path).with_suffix("").parts if path else ()
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]

    def own_literal(node: ast.AST) -> bool:
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            return False
        key_parts = tuple(node.value.split("."))
        return not parts or node.value == "__main__" or parts[-len(key_parts):] == key_parts

    for node in parents:
        if isinstance(node, ast.Import):
            sys_names.update(alias.asname or "sys" for alias in node.names if alias.name == "sys")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "sys":
            table_names.update(alias.asname or "modules" for alias in node.names if alias.name == "modules")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loads.setdefault(node.id, []).append(node)
        targets, value = _assignment(node)
        destinations = {t.id for t in targets if isinstance(t, ast.Name)}
        key_targets = destinations | {name.partition(".")[0] for t in targets
                                      if isinstance(t, ast.Attribute) and (name := _dotted(t))}
        if not key_targets or value is None:
            continue
        if source := _dotted(value):
            if destinations:
                assigned.setdefault(source, set()).update(destinations)
            key = "__name__" if source.endswith(".__module__") else source.partition(".")[0]
            keys.setdefault(key, set()).update(key_targets)
        else:
            # For example, `spec = find_spec(__name__)` may select this module.
            references = (value, *value.args, *(k.value for k in value.keywords)) if isinstance(value, ast.Call) else (value,)
            for reference in references:
                if source := _dotted(reference):
                    keys.setdefault(source.partition(".")[0], set()).update(key_targets)
                elif own_literal(reference):
                    keys.setdefault("__name__", set()).update(key_targets)

    def follow(names: set[str], edges: dict[str, set[str]]) -> set[str]:
        aliases, pending = set(names), list(names)
        while pending:
            for alias in edges.get(pending.pop(), set()) - aliases:
                aliases.add(alias)
                pending.append(alias)
        return aliases

    tables = follow(table_names | {f"{name}.modules" for name in follow(sys_names, assigned)}, assigned)
    own = follow({"__name__", "__spec__", "__package__"}, keys)

    def own_key(key: ast.AST) -> bool:
        for node in ast.walk(key):
            name = _dotted(node)
            if name and (name.partition(".")[0] in own or name.endswith(".__module__")):
                return True
            if own_literal(node):
                return True
        return False

    def can_edit(value: ast.AST) -> bool:
        """An unproven lookup matters when the result is used as a writable namespace."""
        assignment = parents.get(value)
        targets, assigned_value = _assignment(assignment)
        if isinstance(assignment, ast.NamedExpr) and isinstance(assignment.target, ast.Name):
            # A loader can return a truthy cached module immediately. A falsy result
            # cannot provide that module to the remainder of the function.
            test = assignment
            condition = parents.get(test)
            while isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.And) and condition.values[-1] is test:
                test, condition = condition, parents.get(condition)
            if (isinstance(condition, ast.If) and condition.test is test and len(condition.body) == 1
                    and isinstance(condition.body[0], ast.Return)
                    and _dotted(condition.body[0].value) == assignment.target.id):
                return False
        aliases = (follow({t.id for t in targets if isinstance(t, ast.Name)}, assigned)
                   if assigned_value is value else set())
        uses = [value]
        for alias in aliases:
            uses.extend(loads.get(alias, ()))
        for use in uses:
            container = parents.get(use)
            while (isinstance(container, (ast.Attribute, ast.Subscript)) and container.value is use):
                if (isinstance(container.ctx, (ast.Store, ast.Del))
                        or isinstance(container, ast.Attribute) and container.attr == "__dict__"):
                    return True
                use, container = container, parents.get(container)
            if isinstance(container, ast.Call):
                return True
        return False

    for node, parent in parents.items():
        if not isinstance(node, (ast.Name, ast.Attribute)) or _dotted(node) not in tables:
            continue
        targets, value = _assignment(parent)
        if value is node and targets and all(isinstance(t, ast.Name) for t in targets):
            continue  # accesses through these aliases are checked below
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            continue
        if isinstance(parent, ast.Compare) and all(isinstance(op, (ast.In, ast.NotIn)) for op in parent.ops):
            if parent.left is not node:
                continue
        if isinstance(parent, ast.Subscript) and parent.value is node:
            key = parent.slice
            # A named module spec is the registry key used by import loaders.
            if not own_key(key):
                if isinstance(key, ast.Constant):
                    continue
                if isinstance(parent.ctx, ast.Store) and _dotted(key).endswith(".name"):
                    continue
        if isinstance(parent, ast.Attribute) and parent.attr in {"get", "keys", "__contains__"}:
            call = parents.get(parent)
            if isinstance(call, ast.Call) and call.func is parent:
                if parent.attr != "get":
                    continue
                if call.args and not own_key(call.args[0]):
                    if isinstance(call.args[0], ast.Constant) or not can_edit(call):
                        continue
        return True
    return False


def _namespace_edits(tree: ast.Module) -> tuple[set[str], bool]:
    """Names written through a literal namespace key, and whether other names may change.

    Reading is no sign of that: globals().get(name), vars(other), locals() inside a function.
    """
    names = set()
    open_namespace = False
    stack: list[tuple[ast.AST, bool, ast.AST | None]] = [(tree, False, None)]
    while stack:
        node, inside, parent = stack.pop()
        if isinstance(node, ast.Name) and node.id in {"globals", "locals", "vars", "exec"}:
            open_namespace = True
        children = list(ast.iter_child_nodes(node))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            other = name == "vars" and node.args and not any(isinstance(n, ast.Name) and n.id == "__name__"
                                                             for a in node.args for n in ast.walk(a))
            read = (isinstance(parent, ast.Subscript) and isinstance(parent.ctx, ast.Load)
                    or isinstance(parent, ast.Compare)
                    or isinstance(parent, ast.Attribute) and parent.attr in {"get", "items", "keys", "values", "copy"})
            literal_key = (isinstance(parent, ast.Subscript) and parent.value is node
                           and isinstance(parent.ctx, (ast.Store, ast.Del))
                           and isinstance(parent.slice, ast.Constant) and isinstance(parent.slice.value, str))
            if (literal_key and not node.args and not node.keywords
                    and (name == "globals" or name in {"locals", "vars"} and not inside)):
                names.add(parent.slice.value)
                children.remove(node.func)
            elif other or name == "globals" and read or name in {"locals", "vars"} and not node.args and inside:
                children.remove(node.func)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            # Defaults, annotations, bases and decorators use the surrounding scope.
            body = {node.body} if isinstance(node, ast.Lambda) else set(node.body)
            stack.extend((child, inside or child in body, node) for child in children)
        else:
            stack.extend((child, inside, node) for child in children)
    return names, open_namespace


def _module_members(statement: ast.stmt) -> tuple[set[str], list[ast.ImportFrom]]:
    """Names and star imports a statement may bind in the module's scope."""
    pending = [statement]
    names, stars = set(), []
    while pending:
        node = pending.pop()
        if (name := _bound_name(node)) and name != "*":
            names.add(name)
        if _is_star(node):
            stars.append(node)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            body = {node.body} if isinstance(node, ast.Lambda) else set(node.body)
            pending.extend(child for child in ast.iter_child_nodes(node) if child not in body)
        elif isinstance(node, ast.comprehension):
            # The iteration target stays local. Walrus targets in the expression can escape.
            pending.extend([node.iter, *node.ifs])
        else:
            pending.extend(ast.iter_child_nodes(node))
    return names, stars


def _namespace_exposes_all(tree: ast.Module) -> bool:
    """A mutable export list can escape through a namespace lookup or a values view."""
    namespaces, unrelated = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in {"globals", "locals", "vars"} and not node.args:
                namespaces.add(node)
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
                key = node.args[0]
                if isinstance(key, ast.Constant) and key.value != "__all__":
                    unrelated.add(node.func.value)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value != "__all__":
            unrelated.add(node.value)
    return bool(namespaces - unrelated)


def _literal_all(tree: ast.Module, names: set[str]) -> frozenset[str] | None:
    """A single literal __all__ with no other uses that could modify it."""
    literal = None
    binding = None
    mutable = False
    for node in tree.body:
        targets, value = _assignment(node)
        if (len(targets) == 1 and isinstance(targets[0], ast.Name) and targets[0].id == "__all__"
                and isinstance(value, (ast.Tuple, ast.List))
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in value.elts)):
            binding, literal = targets[0], frozenset(e.value for e in value.elts)
            mutable = isinstance(value, ast.List)
    if "__all__" not in names:
        return frozenset(name for name in names if not name.startswith("_"))
    if literal is None or any(n is not binding and (_bound_name(n) == "__all__"
                              or isinstance(n, ast.Name) and n.id == "__all__") for n in ast.walk(tree)):
        return None
    return None if mutable and _namespace_exposes_all(tree) else literal


class _PythonSyntax:
    """Blob-local facts. A relative import is resolved only when used with a tree and path."""

    def __init__(self, tree: ast.Module):
        self.tree = tree
        self.members = {node: _module_members(node) for node in tree.body}
        namespace_names, self.open_namespace = _namespace_edits(tree)
        self.global_names = {name for node in ast.walk(tree) if isinstance(node, ast.Global)
                             for name in node.names} | namespace_names
        self.names = self.global_names.union(*(names for names, _ in self.members.values()))
        self.stars = [node for _, stars in self.members.values() for node in stars]
        self.exports = None if "__all__" in self.global_names else _literal_all(tree, self.names)


_STAR_DEPTH = 12
_MAX_STAR_IMPORTS = 128
_MAX_STAR_NAMES = 20_000


class PythonInterfaces:
    """Interfaces and possible star exports from one snapshot."""

    def __init__(self, tree: Tree, resolver: Resolver | None = None):
        self.tree, self.resolver = tree, resolver
        self._exports: dict[tuple[str, int], frozenset[str] | None] = {}
        self._dynamic: dict[str, bool] = {}
        self._children: dict[str, set[str]] = {}

    def _open(self, path: str, syntax: _PythonSyntax) -> bool:
        if path not in self._dynamic:
            self._dynamic[path] = syntax.open_namespace or _registry_can_bind(syntax.tree, path)
        return self._dynamic[path]

    def _stars(self, path: str, syntax: _PythonSyntax, depth: int, active: set[str]):
        if not syntax.stars:
            return {}
        if depth == 0 or len(syntax.stars) > _MAX_STAR_IMPORTS or path.endswith(".pyi"):
            return dict.fromkeys(syntax.stars)
        if self.resolver is None:
            self.resolver = Resolver(self.tree)
        found = {}
        for node in syntax.stars:
            target = self.resolver.python_star(path, node.module or "", node.level)
            found[node] = self._offered(target, depth - 1, active) if target else None
        return found

    def _offered(self, path: str, depth: int, active: set[str]) -> frozenset[str] | None:
        if path in active:
            return None
        key = (path, depth)
        if key not in self._exports:
            self._exports[key] = None
            syntax = self.tree.python_syntax(path)
            if (syntax is None or syntax.exports is None or "__getattr__" in syntax.names
                    or self._open(path, syntax)):
                return None
            names = set(syntax.exports)
            active.add(path)
            stars = self._stars(path, syntax, depth, active)
            active.remove(path)
            for offered in stars.values():
                if offered is None or "__all__" in offered or "__getattr__" in offered:
                    return None
                if "__all__" not in syntax.names:
                    names.update(name for name in offered if not name.startswith("_"))
                if len(names) > _MAX_STAR_NAMES:
                    return None
            if "__all__" not in syntax.names and path.endswith("/__init__.py"):
                # Imported submodules may be attached to the package under their own names.
                names.update(name for name in self._package_children(path) if not name.startswith("_"))
            self._exports[key] = frozenset(names)
        return self._exports[key]

    def _package_children(self, path: str) -> set[str]:
        if path not in self._children:
            prefix = path.removesuffix("__init__.py")
            self._children[path] = {
                child.split("/")[0].removesuffix(".py") for p in (self.tree.blobs.keys() | self.tree.opaque)
                if p.startswith(prefix) and (child := p[len(prefix):]) and ("/" in child or child.endswith(".py"))
            }
        return self._children[path]

    def exports(self, path: str) -> frozenset[str] | None:
        return self._offered(path, _STAR_DEPTH, set())

    def shadowed_by_stars(self, path: str, bindings: dict[str, int]) -> set[str]:
        """Imported names a later star may overwrite."""
        syntax = self.tree.python_syntax(path)
        if syntax is None:
            return set(bindings)
        shadowed = set()
        for star, offered in self._stars(path, syntax, _STAR_DEPTH, {path}).items():
            if offered is None:
                offered = bindings.keys()
            shadowed.update(name for name in offered & bindings.keys() if star.lineno >= bindings[name])
        return shadowed

    def forwards_star(self, path: str, target: str, name: str, *, removed: bool = False) -> bool:
        """Whether a sole, unconditional star would supply this name without a local override."""
        syntax = self.tree.python_syntax(path)
        if (syntax is None or path.endswith(".pyi") or len(syntax.stars) != 1
                or name in syntax.names or "__getattr__" in syntax.names or self._open(path, syntax)):
            return False
        star, = syntax.stars
        if star not in syntax.members:
            return False
        if self.resolver is None:
            self.resolver = Resolver(self.tree)
        if self.resolver.python_star(path, star.module or "", star.level) != target:
            return False
        names = self.exports(target)
        if names is None:
            return False
        # A package can acquire a child attribute by loading a submodule elsewhere.
        if path.endswith("/__init__.py") and name in self._package_children(path):
            return False
        return (name not in names) if removed else (name in names)

    def interface(self, path: str) -> tuple[dict[str, Callable_], bool] | None:
        syntax = self.tree.python_syntax(path)
        if syntax is None:
            return None
        stars = self._stars(path, syntax, _STAR_DEPTH, {path})
        roots = {"", "src/"} | {f"{parent}/" for parent in PurePosixPath(path).parents if str(parent) != "."}
        local_modules = {module for module in {name.partition(".")[0] for name in _KEEP_ARGUMENTS}
                         if any(p in self.tree or p in self.tree.opaque
                                for root in roots
                                for p in (f"{root}{module}.py", f"{root}{module}/__init__.py"))}
        return _python_interface(syntax, stars, self._open(path, syntax), local_modules)


def python_interface(text: str) -> tuple[dict[str, Callable_], bool] | None:
    """Public names of a standalone module: (name -> shape, whether the list is complete)."""
    tree = parse_python(text)
    if tree is None:
        return None
    syntax = _PythonSyntax(tree)
    return _python_interface(syntax, dict.fromkeys(syntax.stars),
                             syntax.open_namespace or _registry_can_bind(tree, ""), set())


def _python_interface(syntax: _PythonSyntax, stars, dynamic: bool, local_modules: set[str]):
    found: dict[str, Callable_] = {}
    methods: dict[str, set[str]] = {}
    complete = all(names is not None for names in stars.values())
    public = set().union(*(frozenset() if names is None else names for names in stars.values()))
    last_unknown = max((star.lineno for star, names in stars.items() if names is None), default=0)
    standard = {} if dynamic else _standard_names(syntax.tree, public | syntax.global_names,
                                                  last_unknown, local_modules)
    value = Callable_(None)
    for node, (members, imports) in syntax.members.items():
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
                    methods.setdefault(node.name, set()).add(key)
                    builtin = [d for d in item.decorator_list
                               if isinstance(d, ast.Name) and d.id in {"staticmethod", "classmethod"}]
                    decorators = _decorators(item, standard)
                    simple = all(d in builtin or name in _KEEP_ARGUMENTS
                                 for d, name in zip(item.decorator_list, decorators))
                    custom_init = item.name == "__init__" and (node.bases or node.keywords or node.decorator_list)
                    params = _python_params(item, True) if simple and not custom_init and key not in found else None
                    found[key] = Callable_(params, isinstance(item, ast.AsyncFunctionDef), simple and bool(builtin))
        imported = members - {node.name} if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else set(members)
        if imported or imports:
            # Assignments and conditional definitions prove possible presence, with an unknown signature.
            for star in imports:
                if (names := stars[star]) is None:
                    imported.update(name.partition(".")[0] for name in found)
                else:
                    imported.update(names)
            if imported:
                for owner in imported:
                    for method in methods.pop(owner, ()):
                        found[method] = value
                found.update(dict.fromkeys(imported, value))
    for name in found.keys() | syntax.global_names:
        if name.partition(".")[0] in syntax.global_names:
            found[name] = value
    return found, complete and "__getattr__" not in found and not dynamic


def _js_params(decls, start: int, end: int) -> tuple[Param, ...] | None:
    toks, pairs = decls.toks, decls.pairs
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
        after = pairs.get(i, i) + 1
        stop, _ = decls.binding_end(after, end)
        default = decls.at(stop) in {"=", ">=", ">>="}
        required = not rest and not default and decls.at(after) != "?"
        if default:
            stop, certain = decls.separator(stop + 1, end)
            if not certain:
                return None
        if stop < end and decls.at(stop) != ",":
            return None  # unrecognized parameter: keep the export, omit its arity
        i = stop
        if name != "this":
            params.append(Param(name, "rest" if rest else "pos", required))
        i += 1
    return tuple(params)


def js_interface(text: str, *, jsx: bool = False) -> tuple[dict[str, Callable_ | None], bool] | None:
    """ES exports and list completeness. A None entry is only a possible binding."""
    try:
        toks = review_tokens(text, jsx)
        pairs = bracket_pairs(toks)
        found: dict[str, Callable_ | None] = {}
        complete = not toks or toks[-1].kind != "incomplete"
        i, n = 0, len(toks)
        decls = Declarations(toks, pairs)
        text_at = decls.at

        def skip_generics(k: int) -> int:
            return decls.angles[k] + 1 if k in decls.angles else k

        def function_at(k: int, is_async: bool) -> Callable_:
            k = skip_generics(k)
            if text_at(k) != "(":
                return Callable_(None)
            return Callable_(_js_params(decls, k + 1, pairs[k]), is_async)

        def function_expression(k: int, is_async: bool) -> Callable_:
            opening = skip_generics(k + (k < n and toks[k].kind == "name"))
            if text_at(opening) == "(":
                body = pairs[opening] + 1
                if text_at(body) == ":":
                    body += 1
                    while body < n and text_at(body) not in {"{", ";", ",", "export"}:
                        body = pairs.get(body, decls.angles.get(body, body)) + 1
                if text_at(body) == "{":
                    after = pairs[body] + 1
                    if after == n or text_at(after) in {",", ";", "export", "import", "const", "let", "var"}:
                        return function_at(opening, is_async)
            return Callable_(None)  # e.g. the exported value is the result of .bind(...)

        while i < n:
            tok = toks[i]
            if tok.kind == "punct" and tok.text in {"(", "[", "{"}:
                i = pairs[i] + 1
                continue
            if (tok.kind == "name" and tok.text in {"module", "exports"} and text_at(i + 1) == "."
                    and text_at(i - 1) not in {".", "?."}):
                complete = False  # CommonJS: names can be added in many ways
            if tok.kind != "name" or tok.text != "export" or text_at(i - 1) in {".", "?."}:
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
            elif word == "*" or word == "type" and text_at(i + 1) == "*":
                i += word == "type"
                if text_at(i + 1) == "as":
                    found[toks[i + 2].text] = Callable_(None)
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
                        piece.append(toks[k].text)
                i = pairs[opening]
            elif word == "function":
                k = i + 1 + (text_at(i + 1) == "*")
                name = text_at(k) if k < n and toks[k].kind == "name" else ""
                shape = function_at(k + bool(name), is_async)
                key = "default" if default else name
                old = found.get(key)
                found[key] = shape if old is None else Callable_(None)  # overloads: only presence is compared
            elif word in {"const", "let", "var"} and text_at(i + 1) != "enum":
                for name, init, certain in decls.variables(i + 1):
                    if not certain:
                        found.setdefault(name, None)
                        continue
                    shape = Callable_(None)
                    if init is not None:
                        wait = text_at(init) == "async"
                        k = init + wait
                        after = skip_generics(k)
                        if text_at(after) == "(" and text_at(pairs[after] + 1) in {"=>", ":"}:
                            shape = function_at(after, wait)
                        elif text_at(k) == "function":
                            shape = function_expression(k + 1, wait)
                    found[name] = shape
            elif word in {"class", "interface", "type", "enum", "namespace", "const", "import"}:
                found[text_at(i + 1 + (word == "const"))] = Callable_(None)
            i += 1
        found.pop("", None)
        return found, complete
    except (Unreadable, IndexError, KeyError, RecursionError):
        return None


def interface(path: str, text: str):
    return python_interface(text) if path.endswith(PY_SUFFIXES) else js_interface(text, jsx=path.endswith(_JSX_SUFFIXES))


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


def _python_bindings(path: str, tree: ast.Module, resolver: Resolver, interfaces: PythonInterfaces) -> Imports:
    found = Imports()
    top_level = set(tree.body)
    module_lines = {}
    star_count = 0
    has_star = False
    for node in _reachable_nodes(tree):
        has_star |= _is_star(node)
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
                    local = alias.asname or alias.name
                    found.modules[local] = target
                    module_lines[local] = node.lineno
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
                    module_lines[local] = node.lineno
    if star_count != 1:
        found.stars.clear()
    found.shadowed |= {name for n in ast.walk(tree) if not isinstance(n, ast.alias) and (name := _bound_name(n))}
    if has_star:
        lines = {**module_lines, **{name: line for name, (_, _, line) in found.exported.items()}}
        bindings: dict[str, int] = {}
        for name, line in lines.items():
            root = name.partition(".")[0]
            bindings[root] = min(line, bindings.get(root, line))
        found.shadowed.update(interfaces.shadowed_by_stars(path, bindings))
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
        self.python = PythonInterfaces(tree, resolver)
        self._read: dict[str, tuple[Imports, object] | None] = {}

    def _file(self, path: str):
        if path not in self._read:
            self._read[path] = None
            text = self.tree.text(path)
            if text is not None and path.endswith(PY_SUFFIXES):
                parsed = parse_python(text)
                if parsed is not None:
                    self._read[path] = (_python_bindings(path, parsed, self.resolver, self.python), _PythonBody(parsed))
            elif text is not None:
                try:
                    jsx = path.endswith(_JSX_SUFFIXES)
                    toks = review_tokens(text, jsx)
                    pairs = bracket_pairs(toks)
                    imports = _js_bindings(path, toks, pairs, self.resolver)
                    if imports.stars:
                        public = js_interface(text, jsx=jsx)
                        if public is None:
                            imports.stars.clear()
                        else:
                            imports.shadowed.update(public[0])
                    self._read[path] = (imports, _JsBody(toks, pairs, path))
                except (Unreadable, IndexError, KeyError, RecursionError):
                    pass
        return self._read[path]

    def offered(self, home: str, name: str, importers, old_python: PythonInterfaces | None = None,
                new_python: PythonInterfaces | None = None, *, removed: bool = False) -> set[tuple[str, str]]:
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
                    if target not in read[0].stars or len(read[0].stars) != 1:
                        continue
                    if path.endswith(PY_SUFFIXES):
                        if (old_python is not None and new_python is not None
                                and old_python.tree.blobs.get(path) == new_python.tree.blobs.get(path)
                                and old_python.forwards_star(path, target, remote)
                                and new_python.forwards_star(path, target, remote, removed=removed)):
                            fresh.add((path, remote))
                    elif (remote != "default" and remote not in read[0].exported
                          and remote not in read[0].shadowed and remote not in read[0].names):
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
        for node in _reachable_nodes(tree):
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
            elif isinstance(node, ast.If) and _is_type_checking(node):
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

    def __init__(self, toks, pairs, path):
        self.toks, self.pairs = toks, pairs
        self.places: dict[str, list[int]] = {}
        typescript = path.endswith((".ts", ".mts", ".cts", ".tsx"))
        decls, i = None, 0
        signatures = set()
        while i < len(toks):
            tok = toks[i]
            if (typescript and tok.kind == "punct" and tok.text == "{" and i
                    and toks[i - 1].text in {":", "&", "|", "<"}):
                # Inline object types can declare methods without a return annotation.
                # Inspect only direct members. A property's value can still contain calls.
                j = i + 1
                while j < pairs[i]:
                    if (toks[j].kind == "name" and toks[j + 1].text in {"(", "<"}
                            and (toks[j - 1].text in {"{", ",", ";"} or
                                 toks[j].line > toks[j - 1].line and toks[j - 1].text != ":")):
                        signatures.add(j)
                    j = pairs.get(j, j) + 1
            elif tok.kind == "name" and i not in signatures:
                if typescript and tok.text in {"interface", "type"}:
                    decls = decls or Declarations(toks, pairs)
                    opening = decls.type_body(i)
                    if opening is not None:
                        i = pairs[opening] + 1
                        continue  # interface methods are declarations
                self.places.setdefault(tok.text, []).append(i)
            i += 1
        self.declarations = {j for start, end, when in _js_sources(toks, pairs) if when != "dynamic"
                             for j in range(start, end + 1)}


def _js_uses(body: _JsBody, local: dict[str, int], modules: dict[str, set[str]], path: str) -> list[Use]:
    toks, pairs = body.toks, body.pairs
    uses, n = [Use(line) for line in local.values()], len(toks)
    typescript = path.endswith((".ts", ".mts", ".cts", ".tsx"))
    own = {name for name in {*local, *modules} for i in body.places.get(name, ())
           if i not in body.declarations and (i == 0 or toks[i - 1].text not in {".", "?.", "#"})
           and ((toks[i + 1].text if i + 1 < n else "") not in {"(", "<", ".", "?."}
                or i and toks[i - 1].text == "function"
                or i >= 2 and toks[i - 2].text == "function" and toks[i - 1].text == "*")}
    local = {name: line for name, line in local.items() if name not in own}
    modules = {name: values for name, values in modules.items() if name not in own}
    for i in sorted(i for name in {*local, *modules} for i in body.places.get(name, ())):
        tok, after = toks[i], i + 1
        previous = toks[i - 1].text if i else ""
        if tok.text in modules and previous not in {".", "?.", "#"} and after + 1 < n and toks[after].text == "." and toks[after + 1].text in modules[tok.text]:
            uses.append(Use(tok.line))
            after += 2
        elif tok.text not in local or previous in {".", "function", "?.", "#"}:
            continue
        if (typescript and after + 3 < n and toks[after].text == "<" and toks[after + 1].kind == "name"
                and toks[after + 2].text == ">"):
            after += 3
        if after >= n or toks[after].text != "(" or toks[after].kind != "punct":
            continue
        close = pairs[after]
        following = toks[close + 1].text if close + 1 < n else ""
        if following in {"{", "=>"} or following == ":" and previous != "?":
            continue  # a possible method signature, including a TS return annotation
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
