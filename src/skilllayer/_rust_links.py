"""Bounded, text-only Rust name resolution for the review map.

Read item boundaries before looking for paths. In particular, tokens inside a
macro invocation remain opaque unless its lexical definition proves item forwarding.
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
MAX_TOKENS = 10_000_000  # per tree; the largest of 11 real projects needs 6.5M: 13 s and 510 MB
MAX_MANIFEST_BYTES = 4_000_000
MAX_MODULES = 24_000
MAX_WORK = 4_000_000
_WORD = re.compile(r"(?:[^\W\d]|_)\w*")
_TOKEN = re.compile(r"""\s+|//[^\n]*|/\*|(?:br|cr|r)(\#{0,255})"|(?:b|c)?"|(?:r\#)?(?:[^\W\d]|_)\w*|::|->|=>|\.\.\.|\|\||.""", re.S)
_COMMENT = re.compile(r"/\*|\*/")
_CHAR = re.compile(r"'(?:[^'\\\n]|\\(?:u\{[0-9a-fA-F_]{1,8}\}|x[0-9a-fA-F]{2}|.))'")
_PAIRS = {"(": ")", "[": "]", "{": "}"}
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

    # Interleave definitions, child module declarations and calls in Rust textual scope order.
    events: list = field(default_factory=list)
    # Scan these item token ranges only for changed files considered for grouping.
    group_ranges: list = field(default_factory=list)
    inner_macro_use: bool = False
    inner_cfg: bool = False
    item_proofs: dict = field(default_factory=dict)
    alias_proofs: dict = field(default_factory=dict)
    ref_proofs: dict = field(default_factory=dict)

    def absorb(self, other):
        for table in ("items", "aliases", "mods"):
            dest = getattr(self, table)
            for key, values in getattr(other, table).items():
                dest[key].extend(values)
        for name, dep in other.externs.items():
            self.externs[name] = None if name in self.externs else dep
        for name, access in other.restricted.items():
            self.visibility(name, access)
        self.group_ranges.extend(other.group_ranges)
        self.refs.extend(other.refs)
        self.macros.extend(other.macros)
        self.macro_rules.extend(other.macro_rules)
        self.makers.update(other.makers)
        self.includes.update(other.includes)
        self.conditional.update(other.conditional)
        for name, guards in other.item_proofs.items():
            self.item_proofs.setdefault(name, set()).update(guards)
        self.alias_proofs.update(other.alias_proofs)
        self.ref_proofs.update(other.ref_proofs)
        self.glob |= other.glob
        self.open |= other.open
        self.has_test |= other.has_test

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


@dataclass(frozen=True)
class Arm:
    takes_meta: bool
    attributes: frozenset[str]
    delegate: tuple | None
    per_item: bool


@dataclass(frozen=True)
class Rule:
    arms: tuple[Arm, ...]
    tokens: str


def _disabled_cfg(words):
    """cfg(any()) and cfg(all()) have constant values, including under not()."""
    if len(words) < 6 or words[0] != "cfg" or words[1] != "(" or words[-1] != ")":
        return False
    start, end, negated = 2, len(words) - 1, False
    while end - start > 3 and words[start] == "not" and words[start + 1] == "(" and words[end - 1] == ")":
        start, end, negated = start + 2, end - 1, not negated
    return (end - start == 3 and words[start] == ("all" if negated else "any")
            and words[start + 1] == "(" and words[start + 2] == ")")


def _attributes(t, i, end, *, single=False, variable=None):
    """Only built-in annotations which leave the item's name, path and signature alone."""
    w = t.words
    while i < end and w[i:i+2] == ["#", "["]:
        close = t.pairs[i+1]
        name = w[i+2]
        if name == "$" and variable and w[i+2:close] == ["$", variable]:
            i = close+1
            continue
        if w[i+3] == "::":
            return None
        if name == "cfg_attr":
            comma = i+4
            while comma < close and w[comma] != ",":
                comma = t.pairs.get(comma, comma) + 1
            # A conditional doc or lint annotation preserves identity. A path
            # override or procedural attribute can replace the entire item.
            if (w[i+3] != "(" or comma >= close or w[comma+1] not in {"doc", "allow", "warn", "deny", "forbid"}
                    or w[comma+2] != "(" or t.pairs[comma+2] + 1 != t.pairs[i+3]):
                return None
        elif name not in {"cfg", "doc", "allow", "warn", "deny", "forbid"} and not (single and name == "macro_export"):
            return None
        if _disabled_cfg(w[i+2:close]):
            return None
        i = close + 1
    return i


def _conditions(t, start, end):
    """Collect only attributes affecting configuration or textual scope."""
    conditions = set()
    while start < end:
        close = t.pairs[start+1]
        attr = t.words[start+2]
        if attr in {"cfg", "$"}:
            conditions.add(attr)
            if t.words[start+2:close] == ["cfg", "(", "test", ")"]:
                conditions.add("test")
        start = close + 1
    return conditions


def _rule(t, opening):
    w, pairs = t.words, t.pairs
    end = pairs[opening]
    i, arms = opening + 1, []
    while i < end:
        if i not in pairs:
            return None
        lhs = pairs[i]
        start = i+1
        meta = w[start:start+4] == ["#", "!", "[", "$"]
        variable = w[start+4] if meta else None
        if meta:
            if not _name(w[start+4]) or w[start+5:start+8] != [":", "meta", "]"]:
                return None
            start += 8
        if (not meta and w[start:start+1] == ["$"] and w[start+2:lhs] == [":", "item"]
                and w[lhs+1] == "=>" and lhs+2 in pairs and i == opening+1):
            # This form is never expanded. If its one input is a literal
            # macro_rules definition, it can only shadow that particular name.
            stop = pairs[lhs+2]
            value = _attributes(t, lhs+3, stop, single=True)
            if (value is not None and w[value:stop] == ["$", w[start+1]]
                    and w[stop+1:end] in ([], [";"])):
                return _SINGLE_ITEM
        if start + 8 != lhs:
            return None
        item = w[start+3]
        if (not _name(item) or w[start:lhs] != ["$", "(", "$", item, ":", "item", ")", "*"]
                or w[lhs+1] != "=>" or lhs+2 not in pairs):
            return None
        stop = pairs[lhs+2]
        j = _attributes(t, lhs+3, stop, variable=variable)
        if j is None:
            return None
        limit = stop
        delegate = None
        per_item = False
        conditions = _conditions(t, lhs+3, j)
        if _name(w[j]) and w[j+1] == "!" and j+2 in pairs and pairs[j+2] == stop-1:
            delegate = _name(w[j])
            limit = pairs[j+2]
            j += 3
            argument = []
            if w[j:j+3] == ["#", "!", "["]:
                close = pairs[j+2]
                limit_start = j+3
                argument = w[limit_start:close]
                if (argument == ["any", "(", ")"] or _disabled_cfg(argument)
                        or argument != ["$", variable] and not _meta(t, limit_start, close)):
                    return None
                j = close+1
            delegate = (delegate, tuple(argument))
        elif j != lhs+3:
            return None
        if w[j:j+2] != ["$", "("] or pairs[j+1] != limit-2 or w[limit-1] != "*":
            return None
        end_item = limit-2
        inner = _attributes(t, j+2, end_item, variable=variable)
        if inner is None:
            return None
        conditions.update(_conditions(t, j+2, inner))
        if (not delegate and _name(w[inner]) and w[inner+1] == "!"
                and pairs.get(inner+2) == end_item-1):
            per_item = True
            delegate = (_name(w[inner]), ())
            inner, end_item = inner+3, end_item-1
        if w[inner:end_item] != ["$", item]:
            return None
        arms.append(Arm(meta, frozenset(conditions), delegate, per_item))
        i = stop + 1
        if i < end:
            if w[i] != ";":
                return None
            i += 1
    if arms:
        tokens = "".join(f"{len(word)}:{word}" for word in w[opening:end+1])
        return Rule(tuple(dict.fromkeys(arms)), tokens)


def _safe_meta(meta):
    # The caller supplies this attribute verbatim. A procedural attribute,
    # cfg_attr or path override could change the identity of a forwarded item.
    return (meta[0] in {"cfg", "allow", "warn", "deny", "forbid", "doc"}
            and len(meta) > 2 and meta[1] in {"(", "="})


def _meta(t, start, end):
    """Recognize a path, optionally with one argument list or a literal value."""
    w = t.words
    if not _name(w[start]):
        return False
    i = start + 1
    while i+1 < end and w[i] == "::" and _name(w[i+1]):
        i += 2
    return (i == end or w[i] == "(" and t.pairs[i] == end-1
            or w[i] == "=" and i+2 == end)


_SINGLE_ITEM = object()
_ABSENT = object()
# include! can insert arbitrary items. These two standard item macros cannot
# install a textual macro for the next item in their caller.
_STD_ITEM_MACROS = {"compile_error", "thread_local"}
# A conditional definition with one of these names can fall back to the prelude.
_PRELUDE_MACROS = _STD_ITEM_MACROS | set("""
    assert assert_eq assert_ne cfg column concat concat_bytes concat_idents dbg debug_assert
    debug_assert_eq debug_assert_ne eprint eprintln env file format format_args format_args_nl
    include include_bytes include_str is_x86_feature_detected line log_syntax matches module_path
    option_env panic print println stringify todo trace_macros unimplemented unreachable vec write writeln
""".split())


@dataclass
class Invocation:
    reader: Reader
    name: str
    start: int
    end: int
    test: bool
    text: str
    gated: bool


@dataclass
class Declaration:
    name: str
    path: str | None
    inline: Body | None
    test: bool
    macro_use: bool
    conditional: bool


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
                disabled = _disabled_cfg(w[i+2:close])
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

    def group_paths(self, start, end):
        """Explicit paths, including macro arguments and item-local use aliases.
        These tokens can prevent a split but cannot witness a broken caller.
        """
        w, paths, aliases = self.w, set(), defaultdict(set)
        i = start
        while i < end:
            if w[i] == "use":
                # _imports consumes one use tree. Macro input can contain many
                # literal "use" tokens with no semicolon between them.
                try:
                    for path, alias, _ in _imports(w, i + 1, end):
                        paths.add(path)
                        if alias != "*":
                            aliases[alias].add(path)
                except Unreadable:
                    pass  # an opaque macro can have its own grammar
                # In macro input this may not be Rust use syntax; keep scanning.
            if w[i] == "macro_rules" and w[i+1] == "!" and i+3 in self.pairs:
                i = self.pairs[i+3] + 1
                continue
            if w[i] != "::" and w[i+1] != "::":
                i += 1
                continue
            path = []
            if w[i] == "::":
                path.append("::")
                i += 1
            if not (name := _name(w[i])):
                i += 1
                continue
            path.append(name)
            i += 1
            while w[i] == "::" and (name := _name(w[i+1])):
                path.append(name)
                i += 2
                if len(path) > MAX_DEPTH:
                    raise TooLarge(len(path))
            paths.add(tuple(path))
        for path in paths:
            yield path
            for target in aliases.get(path[0], ()):
                if target != (path[0],):
                    yield target + path[1:]

    def end(self, i, end, stops, strict=False):
        while i < end and self.w[i] not in stops:
            if strict and self.w[i] == "=>":
                raise Unreadable()  # macro DSL between item boundaries
            i = self.pairs.get(i, i) + 1
        return i

    def use_ref(self, body, path, pos, test):
        glob = path[-1] == "*"
        body.refs.append(Reference(path[:-1] if glob else path, pos, self.t.lines[pos],
                                   "glob" if glob else "use", test=test))

    def read_use(self, body, i, end, test, access, strict):
        imports = _imports(self.w, i, end)
        while True:
            try:
                path, alias, pos = next(imports)
            except StopIteration as done:
                if strict and done.value != end:
                    raise Unreadable()
                return
            if strict and not alias:
                raise Unreadable()
            self.use_ref(body, path, pos, test)
            if path[-1] == "*":
                body.open |= access != "private"
                body.glob = True
            elif alias != "_":
                body.aliases[alias].append(path)
                body.visibility(alias, access)

    def read(self, start, end, depth=0, test=False, owner="", strict=False, wrapped=False, gated=False):
        if depth >= MAX_DEPTH:
            raise Unreadable()
        w, module, i = self.w, Body(), start
        while i < end:
            body = module
            attrs, item_test, path, opaque, conditional = set(), test, None, False, gated
            safe_expansion = True
            local_inner_macros = False
            conditional_macro_use = False
            unknown_expansion = False
            while w[i] == "#":
                inner = w[i+1] == "!"
                j = i + 1 + inner
                if w[j] != "[":
                    raise Unreadable()
                close = self.pairs[j]
                attr = w[j+1]
                if inner and strict:
                    raise Unreadable()  # the single optional matcher was consumed at the call boundary
                if inner:
                    module.inner_macro_use |= attr == "macro_use" or (
                        attr == "cfg_attr" and "macro_use" in w[j+2:close])
                    module.inner_cfg |= attr == "cfg" or (attr == "cfg_attr" and
                                                          any(a in {"cfg", "macro_use"} for a in w[j+2:close]))
                    if _disabled_cfg(w[j+1:close]):
                        return Body()
                    if w[j+1:close] == ["cfg", "(", "test", ")"]:
                        item_test = test = True
                    i = close + 1
                    continue
                if not inner and attr == "cfg_attr" and _attributes(self.t, i, close+1) is None:
                    safe_expansion = False
                    conditional_macro_use |= "macro_use" in w[j+2:close]
                if attr == "macro_export" and close != j+2:
                    # local_inner_macros resolves delegates through $crate, outside textual scope.
                    local_inner_macros = True
                if attr == "cfg" and _disabled_cfg(w[j+1:close]):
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
                unknown_expansion |= (not inner and attr == "derive"
                                      and not _STANDARD_DERIVE.issuperset(w[j+2:close]))
                if not inner and (attr not in _STANDARD_ATTR or attr == "cfg_attr"
                                  or attr == "derive" and not _STANDARD_DERIVE.issuperset(w[j+2:close])):
                    body.makers[" ".join(w[j:close])] += 1
                i = close + 1
            if opaque or unknown_expansion or not safe_expansion and not conditional_macro_use:
                body.events.append("attribute expansion")
            public = w[i] == "pub"
            access = "pub" if public else "private"
            if public:
                i += 1
                if w[i] == "(":
                    if strict and w[i+1] not in {"self", "super", "crate", "in"}:
                        raise Unreadable()
                    public = w[i+1:self.pairs[i]] == ["crate"]
                    access = "crate" if public else "private"
                    i = self.pairs[i] + 1
            if w[i:i+2] == ["extern", "crate"] and _name(w[i+2]):
                dep = _name(w[i+2])
                alias = _name(w[i+4]) if w[i+3] == "as" else dep
                if "macro_use" in attrs or conditional_macro_use:
                    body.events.append("macro_use extern crate")
                body.visibility(alias, access)
                body.externs[alias] = None if alias in body.externs else dep
                stop = self.end(i, end, {";"})
                if strict and (stop == end or stop != i + (5 if w[i+3] == "as" else 3)):
                    raise Unreadable()
                i = stop + 1
                continue
            qualifier = i
            while w[i] in {"unsafe", "async", "default", "extern"} or (w[i] == "const" and w[i+1] in {"unsafe", "fn", "extern"}):
                i += 1
                if w[i].startswith('"'):
                    i += 1
            kind = w[i]
            if strict and (opaque or not safe_expansion or qualifier != i and kind not in {"fn", "impl", "trait"}):
                raise Unreadable()
            if kind == ";":
                if strict:
                    raise Unreadable()
                i += 1
                continue
            if i >= end:
                if strict:
                    raise Unreadable()
                break
            name_at = i + 1 + (kind == "static" and w[i+1] == "mut") + (kind == "macro_rules" and w[i+1] == "!")
            name = _name(w[name_at])
            if kind == "use":
                stop = self.end(i+1, end, {";"})
                self.read_use(body, i+1, stop, item_test, access, strict)
            elif kind == "mod" and name and w[i+2] in {";", "{"}:
                sub = None
                if w[i+2] == "{":
                    sub = self.read(i+3, self.pairs[i+2], depth+1, item_test, strict=strict)
                    sub.open |= opaque
                body.visibility(name, access)
                body.events.append(Declaration(name, path, sub, item_test,
                                               "macro_use" in attrs or conditional_macro_use,
                                               conditional or opaque or conditional_macro_use))
                stop = i+2
            elif kind in {"impl", "trait"}:
                stop = self.end(i+1, end, {"{", ";"}, strict)
                if strict and (stop == i+1 or w[stop] != "{" or kind == "trait" and not name):
                    raise Unreadable()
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
                            if opaque or conditional or wrapped:
                                shapes = [replace(shape, count=None) for shape in shapes]
                            body.items[member].extend(shapes)
                            body.visibility(member, impl.restricted.get(member, "pub"))
                        if impl.open or impl.macros or impl.events:
                            body.items[name + "::*"].append(Item("impl", False, None))
                    elif kind == "impl" and "for" not in w[i+1:stop]:
                        body.items["*::*"].append(Item("impl", False, None))
            elif kind in _KINDS and name:
                if kind == "macro_rules" and w[name_at+1] in _PAIRS:
                    stop = name_at+1
                else:
                    stops = {";"} if kind in {"type", "static", "const"} else {";", "{"}
                    stop = self.end(name_at+1, end, stops, strict)
                count = None
                if strict and kind in {"const", "static", "type"}:
                    tail = name_at + 1
                    if kind == "type" and w[tail] == "<":
                        tail = self.t.angle(tail, stop) or stop
                    if kind == "type":
                        if w[tail] != "=" or tail+1 >= stop:
                            raise Unreadable()
                    elif (w[tail] != ":" or
                          self.end(tail+2, stop, {"="}) + 1 >= stop):
                        raise Unreadable()
                if strict and kind in {"struct", "enum", "union"}:
                    tail = name_at + 1
                    if w[tail] == "<":
                        tail = self.t.angle(tail, stop) or end
                    if w[tail] == "(" and kind == "struct":
                        tail = self.pairs[tail] + 1
                    if tail != stop or (kind != "struct" and w[stop] != "{"):
                        raise Unreadable()
                if strict and kind == "macro_rules" and (w[i+1] != "!" or stop != name_at+1):
                    raise Unreadable()
                if kind == "fn":
                    j = name_at + 1
                    if w[j] == "<":
                        j = self.t.angle(j, stop) or stop
                    if strict and (w[j] != "(" or w[stop] != "{"
                                   or w[self.pairs[j]+1] not in {"{", "->", "where"}):
                        raise Unreadable()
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
                    rule = (_rule(self.t, stop) if stop in self.pairs and not opaque
                            and safe_expansion and not local_inner_macros else None)
                    body.events.append((name, rule, conditional))
                key = owner + "::" + name if owner else name
                if kind == "fn" and (conditional or wrapped):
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
                text = " ".join(w[i:self.pairs.get(stop, stop) + 1])
                is_call = _name(kind) and w[i+1] == "!" and i+2 in self.pairs
                if is_call and not opaque and safe_expansion and (w[i+2] == "{" or self.pairs[i+2]+1 == stop and w[stop] == ";"):
                    body.events.append(Invocation(self, kind, i+3, self.pairs[i+2], item_test, text, conditional))
                elif strict and not (_name(kind) and w[i+1] == "!" and i+2 in self.pairs
                                     and self.pairs[i+2]+1 == stop and w[stop] == ";"):
                    raise Unreadable()
                else:
                    body.macros.append(text)
                    body.events.append(text)
            if kind not in {"macro_rules", "mod"}:
                body.group_ranges.append((self, qualifier, self.pairs.get(stop, stop) + 1))
            if strict and stop >= end:
                raise Unreadable()
            i = self.pairs.get(stop, stop) + 1
            if strict and kind == "macro_rules" and w[stop] in {"(", "["}:
                if w[i] != ";":
                    raise Unreadable()
                i += 1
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
    proofs: frozenset = frozenset()
    child_proofs: dict = field(default_factory=dict)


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
    proofs: frozenset = frozenset()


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


class Scope:
    """A child inherits earlier bindings. Only local changes need to be copied back."""
    def __init__(self, parent=None):
        self.parent = parent
        self.local = {}
        self.version = 0
        self.blocked = False
        self.glob = False
        self.imports = set()

    def get(self, name):
        if name in self.local:
            return self.local[name]
        if self.blocked:
            return None
        return self.parent.get(name) if self.parent else (_ABSENT,)

    def imported(self, name):
        return self.glob or name in self.imports or self.parent and self.parent.imported(name)

    def choices(self, name):
        entries = self.get(name)
        if entries and _ABSENT in entries:
            if self.imported(name) or name in _PRELUDE_MACROS:
                return None
            return tuple(entry for entry in entries if entry is not _ABSENT)
        return entries

    def bind(self, name, value, conditional=False):
        if conditional:
            previous = self.get(name)
            value = tuple(dict.fromkeys(previous + value)) if previous and value else None
            if value and len(value) > MAX_DEPTH:
                value = None
        self.local[name] = value
        self.version += 1

    def barrier(self):
        # An opaque expansion may introduce a shadowing macro_rules definition.
        self.blocked = True
        self.local.clear()
        self.version += 1

    def import_from(self, child, conditional, guards):
        if child.blocked:
            self.barrier()
        for name, value in child.local.items():
            if guards and value:
                value = tuple((e[0], e[1], e[2] | guards) if e is not _ABSENT else e for e in value)
                if any(e is not _ABSENT and len(e[2]) > MAX_DEPTH for e in value):
                    value = None
            self.bind(name, value, conditional)


class Index:
    def __init__(self, tree, paths, links):
        self.tree = tree
        self.modules, self.witnesses = {}, defaultdict(dict)
        self.tests = defaultdict(set)
        self.work = MAX_WORK
        roots = list(_crates(tree, paths))
        self.exports = {}
        self.open_crates = set()
        self.ambiguous_impls = set()
        self.parsed = {}
        self.rules = defaultdict(list)
        self.remaining = MAX_TOKENS
        self.files = set(paths)
        claims = Counter(crate.root for crate in roots)
        pending = deque()
        for crate in roots:
            if claims[crate.root] == 1:
                body = self.prepare(self.syntax(crate.root), Scope(), crate.root, posixpath.dirname(crate.root),
                                    False, 0, frozenset())
                pending.append((crate, (), crate.root, body, (), crate.test, frozenset()))
        while pending:
            crate, parts, file, body, inline_names, test, guards = pending.popleft()
            self.spend()
            key = (crate.root, parts)
            if len(self.modules) + len(pending) > MAX_MODULES:
                raise TooLarge(len(parts))
            if body is None:
                self.open_crates.add(crate.root)
                self.ambiguous_impls.add(crate.root)
                links.unreadable.add(file)
                body = Body(open=True)
            module = self.modules[key] = Module(key, file, body, test, crate, inline_names, proofs=guards)
            if body.open or body.macros:
                self.open_crates.add(crate.root)
            imported_impl = any("::" in name and name.partition("::")[0] not in body.items for name in body.items)
            if imported_impl or body.open or body.macros:
                self.ambiguous_impls.add(crate.root)
            pending.extend(self.children(module))
        for module in self.modules.values():
            for name, shapes in module.body.items.items():
                if name not in module.body.mods and any(s.kind == "macro_rules" and s.public for s in shapes):
                    root = self.modules[(module.crate.root, ())]
                    if root is not module:
                        self.exports.setdefault((root.key, name), []).append(Binding(module.key, name))
        for module in self.modules.values():
            self.record(module, links)

    def syntax(self, file):
        if file not in self.files:
            return None
        if file not in self.parsed:
            cost, self.parsed[file] = _syntax(self.tree, file, self.remaining)
            self.remaining -= cost
        return self.parsed[file]

    def location(self, decl, file, directory, inline):
        if decl.inline is not None:
            folder = _join(directory, decl.path if decl.path is not None else decl.name, self.tree.opaque)
            return (file, folder) if folder is not None else (None, None)
        if decl.path is not None:
            base = directory if inline else posixpath.dirname(file)
            candidates = [_join(base, decl.path, self.tree.opaque)]
        else:
            candidates = [_join(directory, decl.name + suffix) for suffix in (".rs", "/mod.rs")]
        if None in candidates or any(self.opaque(path) for path in candidates):
            return None, None
        existing = [path for path in candidates if path in self.tree]
        if not existing:
            return "", None  # a missing file, distinct from an uncertain location
        if len(existing) != 1:
            return None, None
        target = existing[0]
        folder = posixpath.dirname(target) if decl.path is not None else _join(directory, decl.name)
        return target, folder

    def declaration(self, decl, file, directory, inline):
        target, folder = self.location(decl, file, directory, inline)
        source = decl.inline if decl.inline is not None else self.syntax(target)
        # An unreadable module may have an inner #![macro_use] of its own.
        exports = decl.macro_use or source is None or source.inner_macro_use
        return target, folder, source, exports

    def proof(self, name, scope, attribute):
        """Check every delegated arm in the invocation's textual scope."""
        checked, active, evidence = {}, set(), set()

        def visit(key, meta):
            self.spend()
            if key in active or len(active) >= MAX_DEPTH:
                return None
            if (key, meta) in checked:
                return checked[key, meta]
            if len(checked) + len(active) >= MAX_DEPTH:
                return None
            entries = scope.choices(key)
            if not entries:
                return None
            active.add(key)
            selections = []
            for entry in entries:
                file, rule, enclosing = entry
                if not isinstance(rule, Rule):
                    return None
                evidence.add((file, key, rule.tokens))
                evidence.update(enclosing)
                if len(evidence) > MAX_DEPTH:
                    return None  # sequentially generated definitions can otherwise accumulate without bound
                selected = None
                for arm in rule.arms:
                    self.spend()
                    attrs = arm.attributes
                    if "$" in attrs and meta and not _safe_meta(meta):
                        return None
                    gated = "cfg" in attrs or "$" in attrs and meta[:1] == ("cfg",)
                    test = "test" in attrs or "$" in attrs and meta == ("cfg", "(", "test", ")")
                    per_item = arm.per_item
                    if arm.delegate:
                        dep, arg = arm.delegate
                        nested = visit(dep, meta if arg[:1] == ("$",) else arg)
                        if nested is None:
                            return None
                        gated |= nested[0]
                        test |= nested[1]
                        per_item |= nested[2]
                    if selected is None and arm.takes_meta == bool(meta):
                        selected = gated, test, per_item
                if selected is None:
                    return None
                selections.append(selected)
            selected = (any(s[0] for s in selections), all(s[1] for s in selections),
                        any(s[2] for s in selections))
            active.remove(key)
            checked[key, meta] = selected
            return selected

        selected = visit(name, attribute)
        if selected is not None:
            return evidence, *selected

    def prepare(self, raw, scope, file, directory, inline, depth, guards=frozenset(), children=None):
        """Visit declarations when encountered. Only #[macro_use] exports child bindings."""
        if raw is None:
            return None
        if depth >= MAX_DEPTH:
            return None
        self.spend(1 + len(raw.events) + sum(map(len, raw.items.values())) + len(raw.refs))
        body = Body()
        body.absorb(raw)
        if guards:
            body.item_proofs.update((name, set(guards)) for name in raw.items)
            body.alias_proofs.update(dict.fromkeys(raw.aliases, guards))
            body.alias_proofs.update(dict.fromkeys(raw.externs, guards))
            body.ref_proofs.update((ref.pos, guards) for ref in raw.refs)
        if children is None:
            children = {}
        # Path-based macro imports are in scope even before the use item.
        scope.glob |= raw.glob or "macro_use extern crate" in raw.events
        scope.imports.update(raw.aliases)
        for event in raw.events:
            if isinstance(event, Declaration):
                target, folder, source, macro_use = self.declaration(event, file, directory, inline)
                child = None
                if target:
                    # Repeated cfg declarations can name the same file in the same
                    # environment. Visit once; retain both declarations' guards.
                    key = (target, folder, id(event.inline), scope.version)
                    if not macro_use and key in children:
                        child = children[key]
                    else:
                        nested = Scope(scope)
                        child = self.prepare(source, nested, target, folder, event.inline is not None, depth+1)
                        if macro_use:
                            if child is None:
                                scope.barrier()
                            else:
                                scope.import_from(nested, event.conditional or source.inner_cfg, guards)
                        else:
                            children[key] = child
                elif macro_use and target != "":
                    scope.barrier()
                body.mods[event.name].append((target, child, event.inline is not None, event.test, guards))
            elif isinstance(event, Invocation):
                reader, start = event.reader, event.start
                meta = reader.w[start:start+3] == ["#", "!", "["]
                attribute = ()
                if meta:
                    close = reader.pairs[start+2]
                    attribute = tuple(reader.w[start+3:close])
                    valid_meta = _meta(reader.t, start+3, close)
                    start = close+1
                proof = self.proof(event.name, scope, attribute)
                if meta and (not valid_meta or attribute == ("any", "(", ")") or _disabled_cfg(attribute)):
                    proof = None
                if proof and depth+1 < MAX_DEPTH and len(guards | proof[0]) <= MAX_DEPTH:
                    evidence, gated, test, per_item = proof
                    self.spend(event.end - start)
                    try:
                        parsed = reader.read(start, event.end, depth+1, event.test or test, strict=True,
                                             wrapped=True, gated=event.gated or gated)
                    except Unreadable:
                        parsed = None
                    if parsed is not None and per_item and any(
                            not isinstance(e, Declaration) or self.declaration(e, file, directory, inline)[3]
                            for e in parsed.events):
                        # An earlier expansion could rebind the delegate for the next item.
                        parsed = None
                    if parsed is not None:
                        expanded = self.prepare(parsed, scope, file, directory, inline, depth+1,
                                                guards | evidence, children)
                        body.absorb(expanded)
                        continue
                body.macros.append(event.text)
                if proof and not any(w in {"#", "!"} for w in reader.w[start:event.end]):
                    continue  # this input cannot introduce a textual macro binding
                entries = scope.get(event.name)
                if (entries == (_ABSENT,) and event.name in _STD_ITEM_MACROS
                        and not scope.imported(event.name)):
                    continue
                known = scope.choices(event.name)
                w = reader.w
                if (known and all(entry[1] is _SINGLE_ITEM for entry in known)
                        and w[start:start+2] == ["macro_rules", "!"]
                        and _name(w[start+2]) and reader.pairs.get(start+3) == event.end-1):
                    scope.bind(_name(w[start+2]), None)
                else:
                    scope.barrier()
            elif isinstance(event, str):
                scope.barrier()
            else:
                name, rule, conditional = event
                if isinstance(rule, Rule):
                    self.rules[file, name].append(rule.tokens)
                scope.bind(name, ((file, rule, guards),) if rule else None, conditional)
        return body

    def children(self, module):
        for name, declarations in module.body.mods.items():
            key = module.key
            module.children[name] = None
            target, body, inline, test, _ = declarations[0]
            # Conditional declarations of the same external file share its identity.
            # Distinct lexical environments, paths or inline bodies can change its meaning.
            if len(declarations) > 1 and (not target or inline or any(
                    dest != target or sub is not body or is_inline or cfg != test
                    for dest, sub, is_inline, cfg, _ in declarations[1:])):
                self.ambiguous_impls.add(module.crate.root)
                self.open_crates.add(module.crate.root)
                continue
            guards = module.proofs.union(*(d[4] for d in declarations))
            if len(guards) > MAX_DEPTH:
                self.open_crates.add(module.crate.root)
                self.ambiguous_impls.add(module.crate.root)
                continue
            module.child_proofs[name] = guards
            if target == "" and not module.body.open and not module.body.macros:
                module.children[name] = Binding(key, name, missing=True)
            elif target:
                child = (key[0], key[1] + (name,))
                module.children[name] = Binding(child)
                names = module.inline_names + (name,) if inline else ()
                yield module.crate, child[1], target, body, names, module.test or test, guards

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

    def resolve(self, module, path, importing, depth=0, via=None, test=False, proofs=None):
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
            current = self.member(origin, first, depth, via, module, prefix=bool(rest), proofs=proofs)
            if current and current.missing and module.crate.edition != "2015":
                if current.unsure:
                    return None  # an item macro could define a local module of this name
                if dep := dependency(first):
                    current = Binding((dep, ()))
                else:
                    return None  # an unqualified first component can come from a prelude
        for i, name in enumerate(rest):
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
                current = self.member(scope, name, depth, via, module, prefix=i+1 < len(rest), proofs=proofs)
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

    def member(self, module, name, depth, via=None, requester=None, prefix=False, proofs=None):
        self.spend()
        b = module.body
        if proofs is not None:
            proofs.update(module.proofs)
        if requester and not self.visible(module, name, requester):
            return None
        children = name in module.children
        items = name in b.items
        aliases = b.aliases.get(name, ())
        if prefix and children and len(aliases) == 1:
            # A module and a value re-exported from it can share a name.
            # Only the module can be the prefix in a longer path.
            child = module.children[name]
            target = self.modules.get(child.key) if child and not child.missing else None
            path = aliases[0]
            parent = path[:-1]
            local = parent in {("self", name), ("crate", *module.key[1], name)}
            if module.crate.edition in {"2018", "2021", "2024"} or not module.key[1]:
                local |= parent == (name,)
            if (target and local and (values := target.body.items.get(path[-1])) and len(values) == 1
                    and values[0].kind in {"fn", "const", "static"}):
                aliases = ()
        exports = self.exports.get((module.key, name), ())
        extern = name in b.externs
        if children + items + len(aliases) + len(exports) + extern > 1:
            return None
        if extern:
            if proofs is not None:
                proofs.update(b.alias_proofs.get(name, ()))
            if b.externs[name] == "self":
                return Binding((module.crate.root, ()))
            dep = module.crate.deps.get(b.externs[name])
            return Binding((dep, ())) if dep else None
        if children:
            if proofs is not None:
                proofs.update(module.child_proofs.get(name, ()))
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
            if proofs is not None:
                proofs.update(b.alias_proofs.get(name, ()))
            return self.resolve(module, aliases[0], True, depth+1, via, proofs=proofs)
        root, parts = module.key
        inside = requester is None or requester.key[0] == root and requester.key[1][:len(parts)] == parts
        return None if b.open or b.glob and inside else Binding(module.key, name, True, bool(b.macros))

    def group_imports(self, sources, targets):
        """Possible grouping edges, including tokens in unexpanded macro input.

        Only record() supplies evidence for a positive dependency claim.
        """
        result, descendants = defaultdict(set), defaultdict(set)
        if not sources or not targets:
            return result
        for (root, parts), module in self.modules.items():
            if module.file in targets:
                for i in range(len(parts) + 1):
                    descendants[root, parts[:i]].add(module.file)

        for module in self.modules.values():
            if module.file not in sources:
                continue
            found, unknown, seen = result[module.file], set(), set()
            for ref in module.body.refs:
                self.group_path(module, ref.path, found, unknown, seen)
            for reader, start, end in module.body.group_ranges:
                self.spend(end - start)
                for path in reader.group_paths(start, end):
                    self.spend()
                    self.group_path(module, path, found, unknown, seen)
            for key in unknown:
                self.spend(len(descendants[key]))
                found.update(descendants[key])
            found.intersection_update(targets)
        return result

    def glob_modules(self, module):
        """Modules of the repository named by "use path::*" through plain module names only."""
        crate = module.crate
        for ref in module.body.refs:
            self.spend()
            if ref.kind != "glob" or not ref.path:
                continue
            head, *names = ref.path
            if head == "super":
                scope = self.modules[crate.root, module.key[1][:-1]]
            elif head == "crate":
                scope = self.modules[crate.root, ()]
            elif head == "self":
                scope = module
            elif head in module.children:
                scope, names = module, [head, *names]
            else:
                scope = self.modules.get((crate.deps.get(head) or crate.dev_deps.get(head), ()))
            for name in names:
                if scope is None:
                    break
                if name == "super":
                    scope = self.modules[scope.key[0], scope.key[1][:-1]]
                else:
                    child = scope.children.get(name)
                    scope = self.modules.get(child.key) if child and not child.name else None
            if scope is not None and scope is not module:
                yield scope

    def group_path(self, module, path, found, unknown, seen, depth=0):
        if not path or (module.key, path) in seen:
            return
        if depth >= MAX_DEPTH:
            raise TooLarge(depth)
        seen.add((module.key, path))
        self.spend()
        head, *tail = path
        crate = module.crate
        root = self.modules[crate.root, ()]
        if head == "::" and crate.edition != "2015":
            if not tail:
                return
            head = tail.pop(0)
            dep = crate.deps.get(head) or crate.dev_deps.get(head)
            scope = root if root.body.externs.get(head) == "self" else self.modules.get((dep, ()))
        elif head in {"crate", "::"}:
            scope = root
        elif head == "self":
            scope = module
        elif head == "super":
            scope = self.modules[crate.root, module.key[1][:-1]]
        else:
            b = module.body
            if head in module.children or head in b.aliases or head in b.items or head in b.externs:
                scope, tail = module, [head, *tail]
            elif root.body.externs.get(head) == "self":
                scope = root
            elif dep := crate.deps.get(head) or crate.dev_deps.get(head):
                scope = self.modules.get((dep, ()))
            elif crate.edition == "2015" and module is not root:
                self.group_path(root, path, found, unknown, seen, depth + 1)
                return
            else:
                # The name can come through a glob, such as "use super::*" in a test module.
                for target in self.glob_modules(module):
                    self.group_path(target, path, found, unknown, seen, depth + 1)
                return
        while scope is not None:
            self.spend()
            if not tail or tail == ["*"]:
                found.add(scope.file)
                return
            name = tail.pop(0)
            if name == "super":
                scope = self.modules[scope.key[0], scope.key[1][:-1]]
                continue
            b = scope.body
            binding = self.member(scope, name, 0, requester=module, prefix=bool(tail))
            if name in b.aliases and not (name in scope.children and binding and not binding.name):
                found.add(scope.file)
                for alias in b.aliases[name]:
                    # The extern prelude can share the imported name (use dep;).
                    if alias[:1] == (name,):
                        dep = scope.crate.deps.get(name) or scope.crate.dev_deps.get(name)
                        dep_root = self.modules.get((dep, ()))
                        if dep_root:
                            self.group_path(dep_root, ("crate", *alias[1:], *tail),
                                            found, unknown, seen, depth + 1)
                        elif name in scope.children:
                            unknown.add(scope.key)
                    else:
                        self.group_path(scope, (*alias, *tail), found, unknown, seen, depth + 1)
                if name not in scope.children and name not in b.items:
                    return
            if not binding or binding.missing:
                if name not in b.externs or b.externs[name] in scope.crate.deps:
                    unknown.add(scope.key)
                for ref in b.refs:
                    if ref.kind == "glob":  # `pub use other_crate::*` can supply the name from another tree of modules
                        self.group_path(scope, (*ref.path, name, *tail), found, unknown, seen, depth + 1)
                return
            scope = self.modules.get(binding.key)
            if scope and binding.name:
                found.add(scope.file)
                if tail:
                    unknown.add(scope.key)
                return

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
            via = set()
            proofs = set(module.body.ref_proofs.get(ref.pos, ()))
            binding = self.resolve(module, ref.path, importing, via=via, test=ref.test, proofs=proofs)
            if via and (importing or binding and not binding.missing):
                for target in via:
                    edge(target, ref.test or module.test)
            if binding is None:
                continue
            target = self.modules.get(binding.key)
            if not target:
                continue
            if not binding.missing:
                edge(target.file, ref.test or module.test)
            self.witnesses[file][(key, ref.pos, ref.kind)] = Witness(ref, binding, frozenset(proofs))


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
    changed_rules = {key for key in before.rules.keys() | after.rules.keys()
                     if before.rules.get(key) != after.rules.get(key)}
    def changed_proof(proofs):
        return any((file, name) in changed_rules for file, name, _ in proofs)

    unstable = {key for key, module in before.modules.items() if key in after.modules
                and (module.proofs != after.modules[key].proofs or changed_proof(module.proofs))}
    signatures = {}
    for file in sorted((before.witnesses.keys() & after.witnesses.keys()) - touched):
        old_refs = before.witnesses[file]
        for key, new in after.witnesses[file].items():
            old = old_refs.get(key)
            if (not old or old.binding.missing or key[0] in unstable or old.proofs != new.proofs
                    or changed_proof(old.proofs)):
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
                    if (old_module and old_module.file in moved and parent.key not in unstable
                            and not changed_proof(old_module.proofs)):
                        lost[old_module.file].add(file)
            if not name or home.file not in changed:
                continue
            head_home = after.modules.get(old.binding.key)
            if not head_home or head_home.file != changed[home.file] or home.key in unstable:
                continue
            if old.binding not in signatures:
                old_guards = home.body.item_proofs.get(name, ())
                new_guards = head_home.body.item_proofs.get(name, ())
                if changed_proof(old_guards) or changed_proof(new_guards) or (
                        name in head_home.body.items and old_guards != new_guards):
                    signatures[old.binding] = None, None
                else:
                    signatures[old.binding] = _signature(home.body, name), _signature(head_home.body, name)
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
