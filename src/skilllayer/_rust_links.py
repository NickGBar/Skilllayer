"""Bounded, text-only Rust name resolution for the review map.

Read item boundaries before looking for paths. In particular, tokens inside a
macro invocation are input to that macro, not Rust items or calls.
"""
from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, replace

try:
    import tomllib
except ImportError:  # Python 3.10, already a project dependency
    import tomli as tomllib

from ._code_links import TooLarge

MAX_DEPTH = 48
MAX_TOKENS = 1_000_000  # per tree
MAX_MANIFEST_BYTES = 4_000_000
MAX_MODULES = 24_000
MAX_WORK = 750_000
_WORD = re.compile(r"(?:[^\W\d]|_)\w*")
_TOKEN = re.compile(r"""\s+|//[^\n]*|/\*|(?:br|cr|r)(\#{0,255})"|(?:b|c)?"|(?:r\#)?(?:[^\W\d]|_)\w*|::|->|=>|\.\.\.|\|\||.""", re.S)
_COMMENT = re.compile(r"/\*|\*/")
_CHAR = re.compile(r"'(?:[^'\\\n]|\\(?:u\{[0-9a-fA-F_]{1,8}\}|x[0-9a-fA-F]{2}|.))'")
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_CFG_NEVER = ["cfg", "(", "any", "(", ")", ")"]
_KINDS = {"fn", "struct", "enum", "trait", "const", "static", "type", "union", "macro_rules"}
_STANDARD_ATTR = {"cfg", "path", "allow", "warn", "deny", "forbid", "doc", "repr", "inline",
                  "must_use", "test", "ignore", "cold", "no_mangle", "macro_export", "deprecated",
                  "non_exhaustive", "automatically_derived", "should_panic", "cfg_attr", "macro_use", "derive",
                  "expect", "track_caller", "target_feature", "export_name", "link_section", "link", "used", "rustfmt",
                  "clippy", "default", "global_allocator", "panic_handler", "recursion_limit", "type_length_limit"}

_STANDARD_DERIVE = {"(", ")", ",", "Debug", "Clone", "Copy", "PartialEq", "Eq", "PartialOrd", "Ord", "Hash", "Default",
                    "Serialize", "Deserialize"}


class Unreadable(ValueError):
    pass


def _name(word):
    word = word.removeprefix("r#")
    if word.isidentifier():
        if len(word) > 512:
            raise Unreadable()
        return word
    return ""


class Tokens:
    def __init__(self, text, budget):
        self.words, self.lines, self.pairs = [], [], {}
        i, line, stack = 0, 1, []
        while i < len(text):
            m = _TOKEN.match(text, i)
            word, end = m[0], m.end()
            if word == "/*":
                depth = 1
                while depth:
                    comment = _COMMENT.search(text, end)
                    if not comment:
                        raise Unreadable()
                    depth += 1 if comment[0] == "/*" else -1
                    end = comment.end()
                word = ""
            elif word.isspace() or word.startswith("//"):
                word = ""
            elif m[1] is not None:
                close = '"' + m[1]
                stop = text.find(close, end)
                if stop < 0:
                    raise Unreadable()
                word = '"' + text[end:stop] + '"' if word.startswith("r") else '""'
                end = stop + len(close)
            elif word.endswith('"'):
                while end < len(text) and text[end] != '"':
                    end += 2 if text[end] == "\\" else 1
                if end >= len(text):
                    raise Unreadable()
                end += 1
                word = text[i:end]
            elif word == "'":
                char = _CHAR.match(text, i)
                if char:
                    word, end = "0", char.end()
                elif life := _WORD.match(text, end):
                    word, end = "'_", life.end()
            if len(word) == 1 and ord(word) > 127 and not word.isidentifier() and ("a" + word).isidentifier():
                raise Unreadable()  # an identifier continuation outside the supported word grammar
            if word:
                n = len(self.words)
                if n >= budget:
                    raise TooLarge(n)
                if word in _PAIRS:
                    stack.append((word, n))
                elif word in (")", "]", "}"):
                    if not stack or _PAIRS[stack[-1][0]] != word:
                        raise Unreadable()
                    self.pairs[stack.pop()[1]] = n
                self.words.append(word)
                self.lines.append(line)
            line += text.count("\n", i, end)
            i = end
        if stack:
            raise Unreadable()
        self.words.extend([""] * 4)

    def angle(self, i, end):
        depth = 1
        for _ in range(512):
            i = self.pairs.get(i, i) + 1
            if i >= end:
                break
            word = self.words[i]
            depth += (word == "<") - (word == ">")
            if not depth:
                return i + 1
        return None

    def count(self, start, params=False):
        """Count top-level arguments. Skip token trees, generics and closure parameters."""
        w, end = self.words, self.pairs[start]
        i = start + 1
        count = int(i < end)
        closure_start = True
        while i < end:
            word = w[i]
            if word in {"#", "..."}:
                return None
            if word == "<" and (params or w[i-1] == "::"):
                i = self.angle(i, end)
                if i is None:
                    return None
                closure_start = False
                continue
            if word == "<":
                return None  # comparison or a qualified path with generic arguments
            if word == "|" and closure_start:
                i += 1
                while i < end and w[i] != "|":
                    i = self.pairs.get(i, i) + 1
                if i == end:
                    return None
            elif word == "|" and not params:
                return None  # possible nested closure
            if word == ",":
                count += i + 1 < end
            closure_start = word == "," or (closure_start and word in {"async", "move"})
            i = self.pairs.get(i, i) + 1
        return count


@dataclass(frozen=True)
class Reference:
    path: tuple[str, ...]
    pos: int
    line: int
    kind: str  # use, glob, call, path, macro
    count: int | None = None
    test: bool = False


@dataclass(frozen=True)
class Item:
    kind: str
    public: bool
    count: int | None


@dataclass
class Body:
    items: dict[str, list[Item]] = field(default_factory=lambda: defaultdict(list))
    conditional: set[str] = field(default_factory=set)
    mods: dict = field(default_factory=lambda: defaultdict(list))
    externs: dict = field(default_factory=dict)
    aliases: dict[str, list[tuple[str, ...]]] = field(default_factory=lambda: defaultdict(list))
    refs: list[Reference] = field(default_factory=list)
    open: bool = False  # a public glob or a rewritten module could supply further names
    macros: list[str] = field(default_factory=list)  # macro calls between the items: they can define names too
    includes: set[str] = field(default_factory=set)
    macro_rules: list[tuple[str, ...]] = field(default_factory=list)
    makers: Counter[str] = field(default_factory=Counter)  # attribute and derive macro invocations
    glob: bool = False  # a private glob: further names for this module and the ones inside it
    has_test: bool = False
    restricted: dict[str, str] = field(default_factory=dict)

    def visibility(self, name, access):
        # Keep the narrowest visibility across conditional alternatives.
        if access != "pub" and self.restricted.get(name) != "private":
            self.restricted[name] = access


def _imports(w, i, end, prefix=(), depth=0):
    """Flatten a use tree, retaining the local spelling of each leaf."""
    if depth >= MAX_DEPTH:
        raise Unreadable()
    if w[i] == "::":
        prefix += ("::",)
        i += 1
    while i < end:
        if len(prefix) > MAX_DEPTH:
            raise Unreadable()
        if w[i] == "{":
            i += 1
            while i < end and w[i] != "}":
                i = yield from _imports(w, i, end, prefix, depth + 1)
                if w[i] == ",":
                    i += 1
                elif w[i] != "}":
                    raise Unreadable()
            return i + 1
        word = _name(w[i]) or ("*" if w[i] == "*" else "")
        if not word:
            raise Unreadable()
        if word != "self" or not prefix:
            prefix += (word,)
        pos = i
        i += 1
        if w[i] != "::":
            alias = prefix[-1]
            if w[i] == "as":
                alias = _name(w[i+1])
                i += 2
            yield prefix, alias, pos
            return i
        i += 1
    raise Unreadable()


class Reader:
    def __init__(self, tokens):
        self.t = tokens
        self.w, self.pairs = tokens.words, tokens.pairs

    def refs(self, body, start, end, test, block=None):
        """Lexically explicit paths and calls. Suppress a bare head if the
        containing item also uses it as a possible pattern, parameter or local item."""
        w = self.w
        found, shadow = [], set()
        i = start
        local_glob = False
        local_aliases = {}
        block_depth = 0
        while i < end:
            if w[i] == "#" and w[i+1] == "[":
                close = self.pairs[i+1]
                disabled = w[i+2:close] == _CFG_NEVER
                i = close + 1
                if disabled:
                    i = self.end(i, end, {";", ",", "}", ")", "]"})
                continue
            if w[i] == "{":
                block_depth += 1
            elif w[i] == "}":
                block_depth -= 1
            if w[i] == "macro_rules" and w[i+1] == "!" and w[i+3] in _PAIRS:
                i = self.pairs[i+3] + 1
                continue
            if w[i] == "mod":
                stop = self.end(i, end, {";", "{"})
                shadow.add(_name(w[i+1]))
                i = self.pairs.get(stop, stop) + 1
                continue
            if w[i] == "use":
                stop = self.end(i, end, {";"})
                for path, alias, pos in _imports(w, i+1, stop):
                    if alias == "*":
                        local_glob = True
                    if path[0] not in {"crate", "self", "super", "::"}:
                        shadow.add(alias)
                        continue
                    self.use_ref(body, path, pos, test)
                    if block is not None and i > block and block_depth == 1 and alias not in local_aliases:
                        local_aliases[alias] = path
                    else:
                        shadow.add(alias)
                i = stop + 1
                continue
            first = i
            absolute = w[i] == "::"
            i += absolute
            name = _name(w[i])
            if not name:
                i += 1
                continue
            path = ("::", name) if absolute else (name,)
            i += 1
            while w[i] == "::":
                if w[i+1] == "<":
                    skip = self.t.angle(i+1, end)
                    if skip is None:
                        return
                    i = skip
                elif part := _name(w[i+1]):
                    path += (part,)
                    i += 2
                else:
                    break
                if len(path) > MAX_DEPTH:
                    raise Unreadable()
            macro = w[i] == "!" and w[i+1] in _PAIRS
            call = w[i] == "("
            prev = w[first-1] if first > start else ""
            if prev in {".", "fn", "mod", "struct", "enum", "trait", "type", "impl", "!", "$"}:
                shadow.add(name)
            elif macro or call or len(path) > 1:
                kind = "macro" if macro else "call" if call else "path"
                count = self.t.count(i) if call else None
                found.append(Reference(path, first, self.t.lines[first], kind, count, test))
            else:
                shadow.add(name)
            if macro:
                i = self.pairs[i+1] + 1
        for ref in found:
            if ref.path[0] in {"crate", "super", "self", "::"} or (
                    ref.path[0] not in shadow and not local_glob):
                alias = local_aliases.get(ref.path[0])
                if alias is not None:
                    if ref.pos <= block:
                        continue
                    ref = replace(ref, path=alias + ref.path[1:])
                body.refs.append(ref)

    def end(self, i, end, stops):
        while i < end and self.w[i] not in stops:
            i = self.pairs.get(i, i) + 1
        return i

    def use_ref(self, body, path, pos, test):
        glob = path[-1] == "*"
        body.refs.append(Reference(path[:-1] if glob else path, pos, self.t.lines[pos],
                                   "glob" if glob else "use", test=test))

    def read_use(self, body, i, end, test, access):
        for path, alias, pos in _imports(self.w, i, end):
            self.use_ref(body, path, pos, test)
            if path[-1] == "*":
                body.open |= access != "private"
                body.glob = True
            elif alias != "_":
                body.aliases[alias].append(path)
                body.visibility(alias, access)

    def read(self, start, end, depth=0, test=False, owner=""):
        if depth >= MAX_DEPTH:
            raise Unreadable()
        w, module, i = self.w, Body(), start
        while i < end:
            body = module
            attrs, item_test, path, opaque, conditional = set(), test, None, False, False
            while w[i] == "#":
                inner = w[i+1] == "!"
                j = i + 1 + inner
                if w[j] != "[":
                    raise Unreadable()
                close = self.pairs[j]
                attr = w[j+1]
                if attr == "cfg" and w[j+1:close] == _CFG_NEVER:
                    if inner:
                        return Body()
                    body = Body()  # consume this item without recording its names or callers
                conditional |= attr == "cfg" or attr == "cfg_attr" and "cfg" in w[j+2:close]
                if attr == "cfg_attr" and "path" in w[j+2:close]:
                    path = ""  # the active module may live in another file
                if attr == "path" and attr in attrs:
                    path = ""
                attrs.add(attr)
                if attr == "path" and not inner and path is None:
                    value = w[j+3]
                    path = value[1:-1] if (close == j+4 and w[j+2] == "=" and value.startswith('"')
                                           and "\\" not in value) else ""
                if attr == "cfg" and w[j+2:close] == ["(", "test", ")"]:
                    item_test = True
                # An attribute macro keeps the item and its name, but may rewrite its signature.
                opaque |= attr not in _STANDARD_ATTR and not inner
                if not inner and (attr not in _STANDARD_ATTR or attr == "cfg_attr"
                                  or attr == "derive" and not _STANDARD_DERIVE.issuperset(w[j+2:close])):
                    body.makers[" ".join(w[j:close])] += 1
                i = close + 1
            public = w[i] == "pub"
            access = "pub" if public else "private"
            if public:
                i += 1
                if w[i] == "(":
                    public = w[i+1:self.pairs[i]] == ["crate"]
                    access = "crate" if public else "private"
                    i = self.pairs[i] + 1
            if w[i:i+2] == ["extern", "crate"] and _name(w[i+2]):
                dep = _name(w[i+2])
                alias = _name(w[i+4]) if w[i+3] == "as" else dep
                body.visibility(alias, access)
                body.externs[alias] = None if alias in body.externs else dep
                i = self.end(i, end, {";"}) + 1
                continue
            while w[i] in {"unsafe", "async", "default", "extern"} or (w[i] == "const" and w[i+1] in {"unsafe", "fn", "extern"}):
                i += 1
                if w[i].startswith('"'):
                    i += 1
            kind = w[i]
            if kind == ";":
                i += 1
                continue
            if i >= end:
                break
            name_at = i + 1 + (kind == "static" and w[i+1] == "mut") + (kind == "macro_rules" and w[i+1] == "!")
            name = _name(w[name_at])
            if kind == "use":
                stop = self.end(i+1, end, {";"})
                self.read_use(body, i+1, stop, item_test, access)
            elif kind == "mod" and name and w[i+2] in {";", "{"}:
                sub = None
                if w[i+2] == "{":
                    sub = self.read(i+3, self.pairs[i+2], depth+1, item_test)
                    sub.open |= opaque
                body.visibility(name, access)
                body.mods[name].append((path, sub, item_test))
                stop = i+2
            elif kind in {"impl", "trait"}:
                stop = self.end(i+1, end, {"{", ";"})
                if kind == "trait" and name:
                    body.visibility(name, access)
                    body.items[name].append(Item(kind, public, None))
                if stop < end and w[stop] == "{":
                    simple = kind == "impl" and name and stop == i+2
                    impl = self.read(stop+1, self.pairs[stop], depth+1, item_test, name if simple else "")
                    # An impl's generic parameters can shadow an imported path head.
                    hidden = {_name(word) for word in w[i+1:stop]}
                    body.refs.extend(ref for ref in impl.refs if ref.path[0] not in hidden)
                    if simple:
                        for member, shapes in impl.items.items():
                            if opaque or "cfg" in attrs:
                                shapes = [replace(shape, count=None) for shape in shapes]
                            body.items[member].extend(shapes)
                            body.visibility(member, impl.restricted.get(member, "pub"))
                        if impl.open or impl.macros:
                            body.items[name + "::*"].append(Item("impl", False, None))
                    elif kind == "impl" and "for" not in w[i+1:stop]:
                        body.items["*::*"].append(Item("impl", False, None))
            elif kind in _KINDS and name:
                if kind == "macro_rules" and w[name_at+1] in _PAIRS:
                    stop = name_at+1
                else:
                    stops = {";"} if kind in {"type", "static", "const"} else {";", "{"}
                    stop = self.end(name_at+1, end, stops)
                count = None
                if kind == "fn":
                    j = name_at + 1
                    if w[j] == "<":
                        j = self.t.angle(j, stop) or stop
                    if w[j] == "(" and not opaque and not (owner and "cfg" in attrs):
                        count = self.t.count(j, params=True)
                    test_fn = "test" in attrs
                    body.has_test |= test_fn
                    self.refs(body, name_at+1, self.pairs.get(stop, stop), item_test or test_fn, stop)
                elif kind not in {"macro_rules", "trait", "enum"}:
                    self.refs(body, name_at+1, self.pairs.get(stop, stop), item_test)
                if kind == "macro_rules":
                    public = "macro_export" in attrs
                    body.macro_rules.append(tuple(w[i:self.pairs.get(stop, stop) + 1]))
                key = owner + "::" + name if owner else name
                if kind == "fn" and conditional:
                    body.conditional.add(key)
                body.visibility(key, "pub" if kind == "macro_rules" and public else access)
                body.items[key].append(Item(kind, public, count))
            else:
                # Unknown item-position syntax, including include! and proc macros.
                stop = self.end(i, end, {";", "{"})
                if kind == "include" and w[i+1] == "!":
                    value = w[i+3]
                    if self.pairs.get(i+2) == i+4 and value.startswith('"') and "\\" not in value:
                        body.includes.add(value[1:-1])
                    else:
                        body.open = True  # generated source, possibly from outside the tree
                body.macros.append(" ".join(w[i:self.pairs.get(stop, stop) + 1]))
            i = self.pairs.get(stop, stop) + 1
        return module


def _join(directory, path, opaque=()):
    if not isinstance(path, str) or not path or path.startswith("/") or "\x00" in path:
        return None
    if len(path) > 4096 or path.count("/") > 128:
        return None
    if opaque and ".." in path.split("/"):
        cursor = directory
        for part in path.split("/"):
            cursor = posixpath.normpath(posixpath.join(cursor, part))
            if cursor in opaque:
                return None
    result = posixpath.normpath(posixpath.join(directory, path))
    if result == ".." or result.startswith("../"):
        return None
    return "" if result == "." else result


def _table(value):
    return value if isinstance(value, dict) else {}


@dataclass
class Crate:
    root: str
    edition: str
    deps: dict
    test: bool
    dev_deps: dict = field(default_factory=dict)


def _dependencies(doc, directory, workspace, ws, libs, tree):
    dep_sets = {}
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        deps = {}
        for alias, value in _table(doc.get(section)).items():
            dep = _table(value)
            base = directory
            if dep.get("workspace") is True:
                dep = _table(_table(ws.get("dependencies")).get(alias))
                base = workspace
            if base is None:
                continue
            info = libs.get(_join(base, dep.get("path"), tree.opaque))
            if info and dep.get("package", alias) == info[0]:
                key = alias.replace("-", "_") if "package" in dep and alias != info[0] else info[1]
                deps[key] = info[2]
        dep_sets[section] = deps
    return dep_sets


def _targets(tree, directory, package, edition, doc, defaults):
    targets = {}
    kinds = {"src/bin": ("bin", "autobins"), "tests": ("test", "autotests"),
             "examples": ("example", "autoexamples"), "benches": ("bench", "autobenches")}
    manual = any(key in doc for key in ("lib", "bin", "test", "bench", "example"))
    auto = edition != "2015" or not manual
    claimed = set()
    for kind, _ in kinds.values():
        entries = doc.get(kind)
        if isinstance(entries, list):
            for entry in entries:
                entry = _table(entry)
                path = _join(directory, entry.get("path"), tree.opaque)
                if path in tree:
                    targets[path] = kind
                    if isinstance(entry.get("name"), str):
                        claimed.add((kind, entry["name"]))
    for folder, path in defaults:
        kind, flag = kinds[folder]
        parent, filename = posixpath.split(path)
        name = posixpath.basename(parent) if filename == "main.rs" else filename[:-3]
        if package.get(flag, auto) is True and (kind, name) not in claimed:
            targets.setdefault(path, kind)
    main = _join(directory, "src/main.rs")
    if main in tree and package.get("autobins", auto) is True and ("bin", package["name"]) not in claimed:
        targets.setdefault(main, "bin")
    build = _join(directory, package.get("build", "build.rs"), tree.opaque)
    if build in tree:
        targets[build] = "build"
    return targets


def _crates(tree, paths):
    """Cargo target roots are separate crates, even in the same package."""
    manifests = [p for p in tree.blobs if posixpath.basename(p) == "Cargo.toml"]
    if len(manifests) > 12_000 or sum(tree.blobs[p][1] for p in manifests) > MAX_MANIFEST_BYTES:
        raise TooLarge(len(manifests))
    tree.preload(manifests)
    data, libs = {}, {}
    owners = {posixpath.dirname(p) for p in manifests}
    owners.update(posixpath.dirname(p) for p in tree.opaque if posixpath.basename(p) == "Cargo.toml")
    for path in manifests:
        directory = posixpath.dirname(path)
        try:
            doc = tomllib.loads(tree.text(path) or "")
        except (ValueError, RecursionError, OverflowError):
            continue
        data[directory] = doc
        package, lib = _table(doc.get("package")), _table(doc.get("lib"))
        name = package.get("name")
        if isinstance(name, str) and ("lib" in doc or package.get("autolib") is not False):
            libpath = _join(directory, lib.get("path", "src/lib.rs"), tree.opaque)
            libname = lib.get("name", name.replace("-", "_"))
            if libpath in tree and isinstance(libname, str) and libname.isidentifier():
                libs[directory] = (name, libname, libpath)

    defaults = defaultdict(list)
    for path in paths:
        directory = posixpath.dirname(path)
        while directory not in owners and directory:
            directory = posixpath.dirname(directory)
        if directory not in owners:
            # Conventional rustc roots can also be checked without Cargo metadata.
            if posixpath.basename(path) in {"lib.rs", "main.rs"}:
                yield Crate(path, "unknown", {}, False)
            continue
        relative = posixpath.relpath(path, directory or ".")
        m = re.fullmatch(r"(src/bin|tests|examples|benches)/([^/]+\.rs|[^/]+/main\.rs)", relative)
        if m:
            defaults[directory].append((m[1], path))
    for directory, doc in data.items():
        package = _table(doc.get("package"))
        if not isinstance(package.get("name"), str):
            continue
        workspace = directory
        if isinstance(package.get("workspace"), str):
            workspace = _join(directory, package["workspace"])
        else:
            while workspace and "workspace" not in data.get(workspace, {}):
                workspace = posixpath.dirname(workspace)
        ws = _table(data.get(workspace, {}).get("workspace"))
        edition = package.get("edition", "2015")
        if _table(edition).get("workspace") is True:
            edition = _table(ws.get("package")).get("edition")
        if edition not in ("2015", "2018", "2021", "2024"):
            continue
        dep_sets = _dependencies(doc, directory, workspace, ws, libs, tree)
        targets = _targets(tree, directory, package, edition, doc, defaults[directory])
        if directory in libs:
            targets[libs[directory][2]] = "lib"
        binaries = dep_sets["dependencies"].copy()
        if directory in libs:
            _, name, path = libs[directory]
            binaries[name] = path
        development = {**binaries, **dep_sets["dev-dependencies"]}
        by_kind = {"lib": dep_sets["dependencies"], "bin": binaries, "build": dep_sets["build-dependencies"]}
        for root, kind in targets.items():
            yield Crate(root, edition, by_kind.get(kind, development), kind == "test",
                        {} if kind == "build" else dep_sets["dev-dependencies"])


@dataclass
class Module:
    key: tuple  # (target root, module name components)
    file: str
    body: Body
    test: bool
    crate: Crate
    inline_names: tuple[str, ...] = ()
    children: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Binding:
    key: tuple
    name: str = ""  # empty for the module itself
    missing: bool = False
    unsure: bool = False  # missing, unless a macro call of the module defines it


@dataclass
class Witness:
    ref: Reference
    binding: Binding


def _syntax(tree, file, budget):
    sha, size = tree.blobs[file]
    if sha not in tree.rust_syntax:
        source = tree.text(file)
        cost = size
        body = None
        try:
            if source is not None and "\ufffd" not in source and "\x00" not in source:
                tokens = Tokens(source, budget)
                cost = len(tokens.lines)
                body = Reader(tokens).read(0, cost)
        except Unreadable:
            pass
        tree.rust_syntax[sha] = (cost, body)
    cost, body = tree.rust_syntax[sha]
    if cost > budget:
        raise TooLarge(cost)
    return cost, body


class Index:
    def __init__(self, tree, paths, links):
        self.tree = tree
        self.modules, self.witnesses = {}, defaultdict(dict)
        self.tests = defaultdict(set)
        self.work, remaining = MAX_WORK, MAX_TOKENS
        roots = list(_crates(tree, paths))
        self.exports = {}
        self.open_crates = set()
        self.ambiguous_impls = set()
        parsed = {}
        pending = deque()
        files = set(paths)
        claims = Counter(crate.root for crate in roots)
        for crate in roots:
            if claims[crate.root] != 1:
                continue  # different Cargo packages give this root different environments
            pending.append((crate, (), crate.root, None, posixpath.dirname(crate.root), crate.test))
        while pending:
            crate, parts, file, body, directory, test = pending.popleft()
            self.spend()
            key = (crate.root, parts)
            if len(parts) > MAX_DEPTH or len(self.modules) + len(pending) > MAX_MODULES:
                raise TooLarge(len(parts))
            inline = body is not None
            if not inline and file in files:
                if file not in parsed:
                    cost, parsed[file] = _syntax(tree, file, remaining)
                    remaining -= cost
                body = parsed[file]
            if body is None:
                self.open_crates.add(crate.root)
                self.ambiguous_impls.add(crate.root)
                links.unreadable.add(file)
                body = Body(open=True)  # its module declaration still names this file
            self.spend(sum(map(len, body.items.values())) + len(body.mods) + len(body.refs))
            module = self.modules[key] = Module(key, file, body, test, crate)
            if inline:
                parent = self.modules[(crate.root, parts[:-1])]
                module.inline_names = parent.inline_names + (parts[-1],)
            if body.open or body.macros:
                self.open_crates.add(crate.root)
            imported_impl = any("::" in name and name.partition("::")[0] not in body.items for name in body.items)
            if imported_impl or body.open or body.macros:
                self.ambiguous_impls.add(crate.root)
            pending.extend(self.children(module, directory, inline))
        for module in self.modules.values():
            for name, shapes in module.body.items.items():
                if name not in module.body.mods and any(s.kind == "macro_rules" and s.public for s in shapes):
                    root = self.modules[(module.crate.root, ())]
                    if root is not module:
                        self.exports.setdefault((root.key, name), []).append(Binding(module.key, name))
        for module in self.modules.values():
            self.record(module, links)

    def children(self, module, directory, is_inline):
        tree, file, crate = self.tree, module.file, module.crate
        key = module.key
        _, parts = key
        for name, declarations in module.body.mods.items():
            if len(declarations) != 1:
                self.ambiguous_impls.add(crate.root)
                self.open_crates.add(crate.root)
                module.children[name] = None
                continue
            override, inline, cfg_test = declarations[0]
            child = (crate.root, parts + (name,))
            module.children[name] = None
            if inline is not None:
                child_dir = _join(directory, override if override is not None else name, tree.opaque)
                if child_dir is not None:
                    module.children[name] = Binding(child)
                    yield crate, child[1], file, inline, child_dir, module.test or cfg_test
                continue
            if override is not None:
                # Non-inline #[path] is relative to the containing source file.
                base = directory if is_inline else posixpath.dirname(file)
                candidates = [_join(base, override, tree.opaque)]
            else:
                candidates = [_join(directory, name + ".rs"), _join(directory, name + "/mod.rs")]
            if None in candidates or any(self.opaque(p) for p in candidates):
                continue
            existing = [p for p in candidates if p in tree]
            if not existing:
                if not module.body.open and not module.body.macros:
                    module.children[name] = Binding(key, name, missing=True)
            elif len(existing) == 1:
                target = existing[0]
                module.children[name] = Binding(child)
                child_dir = posixpath.dirname(target) if override is not None else _join(directory, name)
                yield crate, child[1], target, None, child_dir, module.test or cfg_test

    def spend(self, count=1):
        self.work -= count
        if self.work < 0:
            raise TooLarge(MAX_WORK)

    def opaque(self, path):
        while path:
            if path in self.tree.opaque:
                return True
            path = posixpath.dirname(path)
        return False

    def resolve(self, module, path, importing, depth=0, via=None, test=False):
        if not path or depth >= MAX_DEPTH:
            return None
        def dependency(name):
            if test or module.test:
                return module.crate.dev_deps.get(name) or module.crate.deps.get(name)
            return module.crate.deps.get(name)

        first, *rest = path
        root, parts = module.key
        if first == "crate":
            current = Binding((root, ()))
        elif first == "self":
            current = Binding(module.key)
        elif first == "super":
            current = Binding((root, parts[:-1])) if parts else None
        elif first == "::":
            if module.crate.edition == "2015":
                current = Binding((root, ()))
            elif rest and (dep := dependency(rest[0])):
                current, rest = Binding((dep, ())), rest[1:]
            else:
                return None
        else:
            if importing and module.crate.edition == "unknown" and parts:
                return None
            origin = self.modules[(root, ())] if importing and module.crate.edition == "2015" else module
            current = self.member(origin, first, depth, via, module)
            if current and current.missing and module.crate.edition != "2015":
                if dep := dependency(first):
                    current = Binding((dep, ()))
                else:
                    return None  # an unqualified first component can come from a prelude
        for name in rest:
            self.spend()
            if not current or current.missing:
                break
            scope = self.modules.get(current.key)
            if not scope:
                return None
            if name == "super" and not current.name and current.key[1]:
                current = Binding((root, current.key[1][:-1]))
            elif current.name:
                # No type inference or trait selection. Only a local inherent impl.
                owner = scope.body.items.get(current.name, ())
                member = current.name + "::" + name
                if (len(owner) != 1 or owner[0].kind not in {"struct", "enum"}
                        or scope.crate.root in self.ambiguous_impls or current.name + "::*" in scope.body.items
                        or member not in scope.body.items or not self.visible(scope, member, module)):
                    return None
                current = Binding(scope.key, member)
            else:
                current = self.member(scope, name, depth, via, module)
                if via is not None and (not current or current.missing or current.name):
                    via.add(scope.file)
        if current and current.name and not current.missing and current.key[0] != root:
            target = self.modules.get(current.key)
            if target and current.name in target.body.restricted:
                return None
        return current

    @staticmethod
    def visible(scope, name, requester):
        access = scope.body.restricted.get(name)
        if access is None:
            return True
        root, parts = scope.key
        return requester.key[0] == root and (access == "crate" or requester.key[1][:len(parts)] == parts)

    def member(self, module, name, depth, via=None, requester=None):
        self.spend()
        b = module.body
        if requester and not self.visible(module, name, requester):
            return None
        children = name in module.children
        items = name in b.items
        aliases = b.aliases.get(name, ())
        exports = self.exports.get((module.key, name), ())
        extern = name in b.externs
        if children + items + len(aliases) + len(exports) + extern > 1:
            return None
        if extern:
            dep = module.crate.deps.get(b.externs[name])
            return Binding((dep, ())) if dep else None
        if children:
            return module.children[name]
        if items:
            if module.key[1] and b.items[name][0].kind == "macro_rules":
                return None  # a macro_export in a submodule has a path at the root
            return Binding(module.key, name)
        if exports:
            return exports[0]
        if aliases:
            if via is not None:
                via.add(module.file)
            return self.resolve(module, aliases[0], True, depth+1, via)
        root, parts = module.key
        inside = requester is None or requester.key[0] == root and requester.key[1][:len(parts)] == parts
        return None if b.open or b.glob and inside else Binding(module.key, name, True, bool(b.macros))

    def record(self, module, links):
        file, key = module.file, module.key
        all_links = links.all.setdefault(file, set())
        runtime = links.runtime.setdefault(file, set())
        def edge(target, test):
            if test:
                self.tests[target].add(file)
            if target != file:
                all_links.add(target)
                if not test:
                    runtime.add(target)
        if module.body.has_test:
            self.tests[file].add(file)
        for name, child in module.children.items():
            if child:
                where = self.modules.get(child.key)
                if where and not child.missing:
                    edge(where.file, where.test)
                self.witnesses[file][(key, "mod", name)] = Witness(
                    Reference((name,), 0, 0, "mod"), child)
        for ref in module.body.refs:
            self.spend()
            importing = ref.kind in {"use", "glob"}
            via = set() if importing else None
            binding = self.resolve(module, ref.path, importing, via=via, test=ref.test)
            if via:
                for target in via:
                    edge(target, ref.test or module.test)
            if binding is None:
                continue
            target = self.modules.get(binding.key)
            if not target:
                continue
            if not binding.missing:
                edge(target.file, ref.test or module.test)
            self.witnesses[file][(key, ref.pos, ref.kind)] = Witness(ref, binding)


@dataclass(frozen=True)
class Signature:
    kind: str
    count: int | None

    def show(self, name):
        if self.kind != "fn" or self.count is None:
            return self.kind + " " + name
        args = ", ".join(["_"] * self.count) if self.count <= 8 else f"{self.count} × _"
        return f"fn {name}({args})"


def _signature(body, name):
    """Read all cfg alternatives once, even when many files call this item."""
    items = body.items.get(name)
    if not items or not all(s.public and s.kind == items[0].kind for s in items):
        return None
    if name in body.conditional and (body.glob or body.macros):
        return Signature(items[0].kind, None)  # a fallback in another configuration may accept the call
    counts = {s.count for s in items}
    return Signature(items[0].kind, items[0].count if len(counts) == 1 else None)


def _uncertain_modules(before, after):
    """Modules where expansion could supply a name missing from the written items."""
    def macro_rules(index):
        return {key: module.body.macro_rules for key, module in index.modules.items() if module.body.macro_rules}

    def included(tree, file, path):
        return tree.blobs.get(_join(posixpath.dirname(file), path, tree.opaque))

    old_rules, new_rules = macro_rules(before), macro_rules(after)
    changed_rules = {key[0] for key in old_rules.keys() | new_rules.keys() if old_rules.get(key) != new_rules.get(key)}
    uncertain_modules = set()
    for key in before.modules.keys() & after.modules.keys():
        old_module, head = before.modules[key], after.modules[key]
        base = old_module.body
        if (head.body.open or head.body.macros != base.macros or not head.body.makers <= base.makers
                or any(not (blob := included(after.tree, head.file, p))
                       or blob != included(before.tree, old_module.file, p) for p in head.body.includes)
                or head.body.macros and (key[0] in changed_rules or changed_rules.intersection(head.crate.deps.values()))):
            uncertain_modules.add(key)
    return uncertain_modules


def compare(before, after, changes):
    """Join unchanged source occurrences, with exact evidence from both trees."""
    touched = {f.path for f in changes}
    moved = {f.old_path for f in changes if f.status in "DR" and f.old_path not in after.tree}
    changed = {f.old_path: f.path for f in changes if f.status in "MR"}
    places, lost = defaultdict(dict), defaultdict(set)
    uncertain_modules = _uncertain_modules(before, after)
    signatures = {}
    for file in sorted((before.witnesses.keys() & after.witnesses.keys()) - touched):
        old_refs = before.witnesses[file]
        for key, new in after.witnesses[file].items():
            old = old_refs.get(key)
            if not old or old.binding.missing:
                continue
            home = before.modules.get(old.binding.key)
            if home is None:
                continue
            name, ref = old.binding.name, old.ref
            if new.binding.missing and not new.binding.unsure and ref.kind in {"mod", "use", "glob"}:
                # Compare the first missing component. An old module can still
                # exist with its contents replaced, or have moved with an alias.
                parent = before.modules.get(new.binding.key)
                if parent:
                    was = before.member(parent, new.binding.name, 0)
                    old_module = before.modules.get(was.key) if was and not was.name else None
                    if old_module and old_module.file in moved:
                        lost[old_module.file].add(file)
            if not name or home.file not in changed:
                continue
            head_home = after.modules.get(old.binding.key)
            if not head_home or head_home.file != changed[home.file]:
                continue
            if old.binding not in signatures:
                signatures[old.binding] = (_signature(home.body, name), _signature(head_home.body, name))
            previous, current = signatures[old.binding]
            if previous is None or new.binding.name != name:
                continue
            label = "::".join((*home.inline_names, name)) if previous.kind != "macro_rules" else name
            macro_root = (previous.kind == "macro_rules" and new.binding.missing
                          and new.binding.key == (home.crate.root, ()) and home.crate.root not in after.open_crates)
            if new.binding.key != old.binding.key and not macro_root:
                continue
            if new.binding.missing:
                if previous.kind == "macro_rules" and home.crate.root in after.open_crates:
                    continue
                if head_home.key in uncertain_modules or "::" in name:
                    continue
                if ref.kind == "call" and previous.kind not in {"fn", "struct"}:
                    continue
                if ref.kind == "macro" and previous.kind != "macro_rules":
                    continue
                now = None
            elif (ref.kind == "call" and current and current.kind == previous.kind == "fn"
                  and ref.count is not None and previous.count == ref.count
                  and current.count is not None and current.count != ref.count):
                now = current.show(label)
            else:
                continue
            lines = places[(head_home.file, label, previous.show(label), now)]
            lines[file] = min(ref.line, lines.get(file, ref.line))
    return ([(path, name, old, new, [f"{f}:{lines[f]}" for f in sorted(lines)])
             for (path, name, old, new), lines in places.items()],
            [(path, sorted(files)) for path, files in sorted(lost.items())])
