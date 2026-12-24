"""Import links and public interfaces of Python and JavaScript/TypeScript files, read from git.

Nothing is executed or imported: Python goes through ``ast``, JavaScript through the small reader
in ``_js_test_integrity``. What cannot be resolved (a third-party package, a computed import, an
alias we do not know) is left out, never guessed.
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ._js_test_integrity import JS_SUFFIXES, Unreadable, _module_file, bracket_pairs, tokenize

PY_SUFFIXES = (".py", ".pyi")
MAX_FILE_BYTES = 1_000_000
MAX_FILES = 12_000
MAX_TOTAL_BYTES = 120_000_000
_CONFIG_NAMES = {"tsconfig.json", "jsconfig.json", "tsconfig.base.json"}


class TooLarge(ValueError):
    pass


class Tree:
    """Files of one commit. Text is read on demand; ``preload`` fetches many blobs at once."""

    def __init__(self, repo: Path, commit: str):
        self.repo, self.commit = repo, commit
        out = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-l", "-z", commit],
                             capture_output=True, check=True, timeout=120).stdout
        self.blobs: dict[str, tuple[str, int]] = {}
        for entry in out.split(b"\0"):
            if not entry:
                continue
            meta, _, raw = entry.partition(b"\t")
            mode, kind, sha, size = meta.split()
            if kind == b"blob" and mode != b"120000":
                self.blobs[raw.decode("utf-8", "surrogateescape")] = (sha.decode(), int(size))
        self._text: dict[str, str] = {}

    def __contains__(self, path: str) -> bool:
        return path in self.blobs

    def preload(self, paths) -> None:
        wanted = [p for p in paths if p in self.blobs and self.blobs[p][0] not in self._text
                  and self.blobs[p][1] <= MAX_FILE_BYTES]
        if not wanted:
            return
        names = "".join(self.blobs[p][0] + "\n" for p in wanted)
        out = subprocess.run(["git", "-C", str(self.repo), "cat-file", "--batch"], input=names.encode(),
                             capture_output=True, check=True, timeout=300).stdout
        at = 0
        for _ in wanted:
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
        self._text = other._text


# --------------------------------------------------------------------------- imports


def _is_type_checking(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING"
            or isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _python_imports(tree: ast.AST):
    """(module, names, level, when) per import: "load", "call" (inside a function) or "type"."""
    stack = [(tree, "load")]
    while stack:
        node, when = stack.pop()
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, (), 0, when
        elif isinstance(node, ast.ImportFrom):
            yield node.module or "", tuple(a.name for a in node.names), node.level, when
        elif isinstance(node, ast.If) and _is_type_checking(node):
            stack += [(child, "type") for child in node.body] + [(child, when) for child in node.orelse]
        elif not isinstance(node, ast.expr):
            inner = "call" if when == "load" and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else when
            stack += [(child, inner) for child in ast.iter_child_nodes(node)]


_JS_FROM = re.compile(r"^[ \t]*(?:import|export)\b(?P<type>\s+type\b(?!\s+from\b))?(?:[\w$\s,*]|\{[^{}]*\}){0,300}?\bfrom\s*['\"](?P<module>[^'\"\n]+)['\"]", re.M)
_JS_BARE = re.compile(r"^[ \t]*import\s*['\"]([^'\"\n]+)['\"]", re.M)
_JS_CALL = re.compile(r"(?<![\w$.])(?:require|import)\s*\(\s*['\"]([^'\"\n]+)['\"]\s*\)")


def _js_imports(text: str):
    for match in _JS_FROM.finditer(text):
        yield match["module"], bool(match["type"])
    for pattern in (_JS_BARE, _JS_CALL):
        for match in pattern.finditer(text):
            yield match[1], False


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
    unreadable: set[str] = field(default_factory=set)

    def importers(self) -> dict[str, set[str]]:
        back: dict[str, set[str]] = {}
        for source, targets in self.all.items():
            for target in targets:
                back.setdefault(target, set()).add(source)
        return back


def is_source(path: str) -> bool:
    return path.endswith(PY_SUFFIXES + JS_SUFFIXES)


class Resolver:
    def __init__(self, tree: Tree):
        self.tree = tree
        self.modules: dict[str, str | None] = {}
        paths = [p for p in tree.blobs if p.endswith(PY_SUFFIXES)]
        packages = {str(PurePosixPath(p).parent) for p in paths if PurePosixPath(p).name in ("__init__.py", "__init__.pyi")}
        for path in sorted(paths, key=lambda p: (p.endswith(".pyi"), p)):
            pure = PurePosixPath(path)
            root = pure.parent
            while str(root) in packages:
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
        self.js_packages: dict[str, str] = {}
        configs = [p for p in tree.blobs if "node_modules/" not in p
                   and (PurePosixPath(p).name in _CONFIG_NAMES or PurePosixPath(p).name == "package.json")]
        tree.preload(configs)
        for path in configs:
            directory = str(PurePosixPath(path).parent)
            directory = "" if directory == "." else directory
            try:
                data = _json_with_comments(tree.text(path) or "{}")
                if path.endswith("package.json"):
                    if isinstance(data.get("name"), str) and data["name"]:
                        self.js_packages.setdefault(data["name"], directory)
                    continue
                options = data.get("compilerOptions") or {}
                base = _join(directory, options.get("baseUrl") or ".")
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
        exists = self.tree.__contains__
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
        for name in (module, "/".join(module.split("/")[:2]), module.split("/")[0]):
            if name in self.js_packages:
                directory, rest = self.js_packages[name], module[len(name):].lstrip("/")
                for inner in ("src/", ""):
                    if found := _module_file(_join(directory or ".", inner + (rest or "index")), exists):
                        return found
        return None


def read_links(tree: Tree, paths=None, resolver: Resolver | None = None) -> Links:
    """Links of ``paths`` (default: every Python and JavaScript file of the commit)."""
    paths = [p for p in (tree.blobs if paths is None else paths) if p in tree and is_source(p)
             and "node_modules/" not in p]
    if len(paths) > MAX_FILES or sum(tree.blobs[p][1] for p in paths) > MAX_TOTAL_BYTES:
        raise TooLarge(len(paths))
    resolver = resolver or Resolver(tree)
    tree.preload(paths)
    links = Links()
    for path in paths:
        text = tree.text(path)
        every: set[str] = set()
        runtime: set[str] = set()
        load: set[str] = set()
        if text is None:
            links.unreadable.add(path)
        elif path.endswith(PY_SUFFIXES):
            parsed = parse_python(text)
            if parsed is None:
                links.unreadable.add(path)
            else:
                for module, names, level, when in _python_imports(parsed):
                    targets = resolver.python(path, module, names, level)
                    every |= targets
                    if when != "type":
                        runtime |= targets
                    if when == "load":
                        load |= targets
        else:
            for module, typed in _js_imports(text):
                target = resolver.javascript(path, module)
                if target and target != path:
                    every.add(target)
                    if not typed:
                        runtime.add(target)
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


def python_interface(text: str) -> tuple[dict[str, Callable_], bool] | None:
    """Public names of a module: (name -> shape, whether the list is complete)."""
    tree = parse_python(text)
    if tree is None:
        return None
    found: dict[str, Callable_] = {}
    complete = True
    body = list(tree.body)
    while body:
        node = body.pop(0)
        if isinstance(node, (ast.If, ast.Try)):
            body = [*node.body, *node.orelse, *(getattr(node, "finalbody", [])),
                    *(s for h in getattr(node, "handlers", []) for s in h.body), *body]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = Callable_(_python_params(node, False), isinstance(node, ast.AsyncFunctionDef))
        elif isinstance(node, ast.ClassDef):
            found[node.name] = Callable_(None)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if any(isinstance(d, ast.Name) and d.id == "property" or isinstance(d, ast.Attribute)
                           for d in item.decorator_list):
                        found[f"{node.name}.{item.name}"] = Callable_(None)
                    else:
                        found[f"{node.name}.{item.name}"] = Callable_(
                            _python_params(item, True), isinstance(item, ast.AsyncFunctionDef))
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
    return found, complete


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
            if word == "*":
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
            elif default:
                found["default"] = Callable_(None)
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
    stars: set[str] = field(default_factory=set)  # files everything is re-exported from


def _python_bindings(path: str, tree: ast.Module, resolver: Resolver) -> Imports:
    found = Imports()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for target in resolver.python(path, alias.name, (), 0):
                    found.modules[alias.asname or alias.name] = target
        elif isinstance(node, ast.ImportFrom):
            whole = resolver.python(path, node.module or "", (), node.level)
            for alias in node.names:
                if alias.name == "*":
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
    found.exported = {k: v[:2] for k, v in found.exported.items()}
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
                    self._read[path] = (_python_bindings(path, parsed, self.resolver), parsed)
            elif text is not None:
                try:
                    toks = tokenize(text)
                    pairs = bracket_pairs(toks)
                    self._read[path] = (_js_bindings(path, toks, pairs, self.resolver), (toks, pairs))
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
                    if target in read[0].stars:
                        fresh.add((path, remote))
            edge = fresh - known
            known |= edge
        return known

    def find(self, path: str, offers: set[tuple[str, str]], method: str | None = None) -> list[Use]:
        read = self._file(path)
        if read is None:
            return []
        imports, body = read
        local = {name: line for name, (target, remote, line) in imports.names.items() if (target, remote) in offers}
        modules = {name: {r for t, r in offers if t == target} for name, target in imports.modules.items()
                   if any(t == target for t, _ in offers)}
        if not local and not modules:
            return []
        if isinstance(body, ast.Module):
            return _python_uses(body, local, modules, method)
        return _js_uses(*body, local, modules)


def _dotted(node) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


def _python_uses(tree: ast.Module, local: dict[str, int], modules: dict[str, set[str]], method: str | None) -> list[Use]:
    wanted = set(local) | {f"{name}.{remote}" for name, remotes in modules.items() for remote in remotes}

    def is_owner(node) -> bool:
        return _dotted(node) in wanted

    def annotated(node) -> bool:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value.strip() in wanted
        if isinstance(node, ast.BinOp):
            return annotated(node.left) or annotated(node.right)
        return node is not None and is_owner(node)

    # ``try: from x import a`` with ``except ImportError`` is ready for a missing name.
    optional = {inner.lineno for node in ast.walk(tree) if isinstance(node, ast.Try)
                and any(h.type is None or "Error" in ast.dump(h.type) for h in node.handlers)
                for statement in node.body for inner in ast.walk(statement) if isinstance(inner, ast.ImportFrom)}
    uses = [] if method else [Use(line) for line in local.values() if line not in optional]
    # A name that the file also binds itself (an argument, a variable) may be something else.
    wanted -= {n.arg for n in ast.walk(tree) if isinstance(n, ast.arg)}
    wanted -= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    wanted -= {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    if method:
        # Objects we can follow without types: ``x = Owner(...)``, ``x: Owner``.
        objects = set(wanted)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                made = isinstance(node.value, ast.Call) and is_owner(node.value.func)
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if made or isinstance(node, ast.AnnAssign) and annotated(node.annotation):
                    objects |= {_dotted(t) for t in targets} - {""}
            elif isinstance(node, ast.arg) and annotated(node.annotation):
                objects.add(node.arg)
        # A name that is also bound to something else is not followed.
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and not (isinstance(node.value, ast.Call) and is_owner(node.value.func)):
                objects -= {_dotted(t) for t in node.targets} - wanted
        wanted = {f"{name}.{method}" for name in objects}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _dotted(node.func) in wanted:
            spread = any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords)
            uses.append(Use(node.lineno, ANY if spread else len(node.args), tuple(k.arg or "" for k in node.keywords)))
        elif isinstance(node, ast.Attribute) and not method and _dotted(node) in wanted:
            uses.append(Use(node.lineno))
    return uses


def _js_uses(toks, pairs, local: dict[str, int], modules: dict[str, set[str]]) -> list[Use]:
    uses, n = [Use(line) for line in local.values()], len(toks)
    own = {toks[i + 1].text for i in range(n - 1) if toks[i].kind == "name" and toks[i].text in {"const", "let", "var", "function"}}
    local = {name: line for name, line in local.items() if name not in own}
    for i, tok in enumerate(toks):
        if tok.kind != "name":
            continue
        previous = toks[i - 1].text if i else ""
        after = i + 1
        if tok.text in modules and previous != "." and after + 1 < n and toks[after].text == "." and toks[after + 1].text in modules[tok.text]:
            uses.append(Use(tok.line))
            after += 2
        elif tok.text not in local or previous in {".", "function", "?."}:
            continue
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
    if any(k in given or k not in by_key and not keyrest for k in use.keys):
        return False
    return all(p.name in given or p.name in use.keys for p in shape.params if p.required and p.kind != "rest")
