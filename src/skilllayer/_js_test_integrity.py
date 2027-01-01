"""Structural comparison of Jest and Vitest test files.

Clean-room: a small tokenizer and a reader for test calls and ``expect`` chains, written from the
public Jest and Vitest docs. No JavaScript parser is used or required. A file the reader cannot
follow reliably (unbalanced brackets, an unterminated template literal) is left to the patch-level
check and reported as such, never passed silently.
"""
from __future__ import annotations

import fnmatch
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from ._python_test_integrity import OldLine

JS_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")


class Unreadable(ValueError):
    pass


@dataclass(frozen=True)
class Tok:
    kind: str  # name, num, str, tmpl, regex, punct
    text: str
    line: int


_NAME = re.compile(r"[A-Za-z_$\u0080-￿][\w$\u0080-￿]*")
_DIGITS = frozenset("0123456789")  # str.isdigit() also accepts characters such as "²"
_NUM = re.compile(r"0[xXoObB][\da-fA-F_]+n?|(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?\d+)?n?", re.ASCII)
_PUNCT = ("===", "!==", "**=", "...", "<<=", ">>=", ">>>", "=>", "==", "!=", "<=", ">=", "&&", "||", "??",
          "?.", "++", "--", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<", ">>", "**")
_REGEX_AFTER = {"return", "typeof", "case", "do", "else", "in", "of", "new", "delete", "void", "throw",
                "instanceof", "yield", "await"}


def _string_end(text: str, i: int, *, multiline: bool = False) -> int | None:
    quote, j, n = text[i], i + 1, len(text)
    while j < n:
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == "\n" and not multiline:
            return None
        if c == quote:
            return j + 1
        j += 1
    return None


def _template_end(text: str, i: int) -> int:
    j, n = i + 1, len(text)
    while j < n:
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == "`":
            return j + 1
        if c == "$" and text.startswith("${", j):
            j = _expression_end(text, j + 2)
            continue
        j += 1
    raise Unreadable("unterminated template literal")


def _expression_end(text: str, j: int) -> int:
    """Index after the ``}`` closing a template substitution that starts at ``j``."""
    depth, n = 1, len(text)
    while j < n:
        c = text[j]
        if c in "'\"":
            end = _string_end(text, j)
            j = end if end else j + 1
            continue
        if c == "`":
            j = _template_end(text, j)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise Unreadable("unterminated template substitution")


def _regex_end(text: str, i: int) -> int | None:
    j, n, in_class = i + 1, len(text), False
    while j < n:
        c = text[j]
        if c == "\n":
            return None
        if c == "\\":
            j += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            j += 1
            while j < n and text[j].isalpha():
                j += 1
            return j
        j += 1
    return None


def tokenize(text: str, *, review=None) -> list[Tok]:
    toks: list[Tok] = []
    i, n, line = 0, len(text), 1
    regions = review if review and review.active else None
    identifier = review.identifier if review and review.identifier else _NAME
    spacing = review.spacing if review else " \t\r\f\v﻿ "

    def regex_allowed() -> bool:
        if not toks:
            return True
        last = toks[-1]
        if last.kind == "punct":
            return last.text not in {")", "]", "}"}
        if last.kind == "name":
            return last.text in _REGEX_AFTER
        return False

    while i < n:
        c = text[i]
        if regions is not None and (regions.frames or c in "<`()/"):
            end = regions.read(text, i, toks, line)
            if end > i:
                line += text.count("\n", i, end)
                i = end
                continue
        if c == "\n":
            line += 1
            i += 1
            continue
        if c in spacing:
            i += 1
            continue
        if text.startswith("//", i) or (i == 0 and text.startswith("#!")):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise Unreadable("unterminated comment")
            line += text.count("\n", i, j)
            i = j + 2
            continue
        if c in "'\"":
            end = _string_end(text, i, multiline=review is not None)
            if end is None:  # JSX text such as <p>Don't</p> is not a string
                if review:
                    toks.append(Tok("incomplete", "", line))
                    break
                toks.append(Tok("punct", c, line))
                i += 1
                continue
            toks.append(Tok("str", text[i + 1:end - 1], line))
            if review:
                line += text.count("\n", i, end)
            i = end
            continue
        if c == "`":
            end = _template_end(text, i)
            toks.append(Tok("tmpl", text[i:end], line))
            line += text.count("\n", i, end)
            i = end
            continue
        if c in _DIGITS or (c == "." and i + 1 < n and text[i + 1] in _DIGITS):
            match = _NUM.match(text, i)
            toks.append(Tok("num", match.group(), line))
            i = match.end()
            continue
        match = identifier.match(text, i)
        if match:
            word = match.group()
            toks.append(Tok("name", review.decode_name(word) if review and "\\" in word else word, line))
            i = match.end()
            continue
        if c == "/" and regex_allowed() and not (i and text[i - 1] == "<"):  # </tag> is JSX, not a regex
            end = _regex_end(text, i)
            if end:
                toks.append(Tok("regex", text[i:end], line))
                i = end
                continue
        for punct in _PUNCT:
            if text.startswith(punct, i):
                toks.append(Tok("punct", punct, line))
                i += len(punct)
                break
        else:
            toks.append(Tok("punct", c, line))
            i += 1
    return toks


def bracket_pairs(toks: list[Tok]) -> dict[int, int]:
    pairs, stack = {}, []
    closing = {")": "(", "]": "[", "}": "{"}
    for index, tok in enumerate(toks):
        if tok.kind != "punct":
            continue
        if tok.text in "([{":
            stack.append(index)
        elif tok.text in closing:
            if not stack or toks[stack[-1]].text != closing[tok.text]:
                raise Unreadable("unbalanced brackets")
            pairs[stack.pop()] = index
    if stack:
        raise Unreadable("unbalanced brackets")
    return pairs


def _norm(toks) -> str:
    out = []
    for tok in toks:
        if tok.kind == "str":
            out.append(json.dumps(tok.text))
        elif tok.kind == "tmpl" and "${" not in tok.text:
            out.append(json.dumps(tok.text[1:-1]))
        else:
            out.append(tok.text)
    return " ".join(out)


def _split_args(toks, pairs, start, end):
    """Top-level comma-separated argument ranges between ``start`` (exclusive) and ``end``."""
    args, j, first = [], start + 1, start + 1
    while j < end:
        if toks[j].text in "([{" and toks[j].kind == "punct":
            j = pairs[j] + 1
            continue
        if toks[j].text == "," and toks[j].kind == "punct":
            args.append((first, j))
            first = j + 1
        j += 1
    if first < end:
        args.append((first, end))
    return args


# ---------------------------------------------------------------------------------------------
# Test structure
# ---------------------------------------------------------------------------------------------

_TESTS = {"it", "test", "specify"}
_SUITES = {"describe", "suite", "context"}
_PREFIXED = {"xit": ("it", "skip"), "xtest": ("test", "skip"), "xdescribe": ("describe", "skip"),
             "xspecify": ("it", "skip"), "xcontext": ("describe", "skip"),
             "fit": ("it", "only"), "ftest": ("test", "only"), "fdescribe": ("describe", "only")}
_CALL_MODS = {"each", "skipIf", "runIf", "for"}
_FLAG_MODS = {"skip", "only", "todo", "concurrent", "sequential", "fails", "failing", "fail", "fixme", "shuffle"}
# A test that is skipped, left as a todo, or expected to fail checks nothing.
SKIP_FLAGS = frozenset({"skip", "todo", "fails", "failing", "fail", "fixme"})

LOOSE_MATCHERS = {"toBeTruthy", "toBeFalsy", "toBeDefined", "toHaveBeenCalled", "toBeCalled", "toHaveReturned",
                  "toBeTypeOf", "anything", "ok"}
EXACT_MATCHERS = {
    "toBe", "toEqual", "toStrictEqual", "toMatchObject", "toHaveBeenCalledWith", "toBeCalledWith",
    "toHaveBeenLastCalledWith", "lastCalledWith", "toHaveBeenNthCalledWith", "nthCalledWith",
    "toHaveBeenCalledTimes", "toBeCalledTimes", "toHaveBeenCalledOnce", "toHaveReturnedWith",
    "toHaveLastReturnedWith", "toHaveLength", "toHaveProperty", "toMatch", "toContain", "toContainEqual",
    "toBeCloseTo", "toBeNull", "toBeUndefined", "toBeNaN", "toBeInstanceOf", "toBeGreaterThan",
    "toBeGreaterThanOrEqual", "toBeLessThan", "toBeLessThanOrEqual", "toThrow", "toThrowError",
    "toMatchSnapshot", "toMatchInlineSnapshot", "toThrowErrorMatchingSnapshot",
    "toThrowErrorMatchingInlineSnapshot", "toBeTrue", "toBeFalse", "toMatchFileSnapshot",
    "equal", "strictEqual", "deepEqual", "deepStrictEqual", "eql", "throws", "rejects", "match",
}
_NO_ARG_EXACT = {"toBeNull", "toBeUndefined", "toBeNaN", "toBeTrue", "toBeFalse", "toMatchSnapshot",
                 "toThrowErrorMatchingSnapshot"}


@dataclass
class Expect:
    subject: str
    matcher: str
    args: str
    negated: bool
    chain: str
    line: int
    direct: bool = True

    @property
    def key(self):
        return self.subject, self.negated, self.chain, self.matcher, self.args


@dataclass
class Block:
    kind: str  # test or suite
    title: str
    line: int
    start: int
    end: int
    flags: set = field(default_factory=set)
    conditions: list = field(default_factory=list)  # (skipIf|runIf, normalized condition)
    table: list | None = None  # .each rows, normalized; None when opaque or absent
    body: tuple[int, int] | None = None
    parent: "Block | None" = None
    full: str = ""
    expects: list = field(default_factory=list)
    swallowed: int = 0
    body_key: str = ""
    body_lines: frozenset = frozenset()
    names: set = field(default_factory=set)
    bindings: dict = field(default_factory=dict)
    binding_texts: dict = field(default_factory=dict)  # const NAME -> its initializer, normalized
    path: str = ""
    table_parameters: str = ""
    calls: list = field(default_factory=list)  # (line, call text, direct) for calls a statement makes

    def inherited(self, flag):
        node = self
        while node is not None:
            if flag in node.flags:
                return True
            node = node.parent
        return False

    def all_conditions(self):
        found, node = [], self
        while node is not None:
            found.extend(node.conditions)
            node = node.parent
        return found


def _callee(toks, i, pairs):
    """Parse ``it.skip.each(table)`` style callees starting at ``i``. Returns (kind, flags, conditions,
    table, index of the opening parenthesis of the final call) or None."""
    head = toks[i].text
    if head in _PREFIXED:
        base, flag = _PREFIXED[head]
        flags = {flag}
    elif head in _TESTS or head in _SUITES:
        base, flags = head, set()
    else:
        return None
    kind = "test" if base in _TESTS else "suite"
    conditions, table, j = [], None, i + 1
    while j + 1 < len(toks) and _punct(toks[j], ".") and toks[j + 1].kind == "name":
        mod = toks[j + 1].text
        j += 2
        if mod in _CALL_MODS:
            if j < len(toks) and toks[j].kind == "tmpl" and mod == "each":
                table = None  # tagged template table: opaque
                flags.add("each")
                j += 1
                continue
            if j >= len(toks) or not _punct(toks[j], "("):
                return None
            close = pairs[j]
            inner = toks[j + 1:close]
            if mod == "each" or mod == "for":
                flags.add("each")
                table = _table_rows(toks, pairs, j, close)
            else:
                conditions.append((mod, _norm(inner)))
            j = close + 1
            continue
        if mod in _FLAG_MODS:
            flags.add(mod)
            continue
        return None  # it.extend, test.describe(...) helpers and other members
    if j >= len(toks) or not _punct(toks[j], "("):
        return None
    return kind, flags, conditions, table, j


def _table_rows(toks, pairs, open_index, close_index):
    args = _split_args(toks, pairs, open_index, close_index)
    if len(args) != 1:
        return None
    first, last = args[0]
    if not _punct(toks[first], "[") or pairs.get(first) != last - 1:
        return None
    return [_norm(toks[a:b]) for a, b in _split_args(toks, pairs, first, last - 1)]


def _body_range(toks, pairs, start, end):
    """The callback body inside an argument range: ``{...}`` after ``=>`` or ``function(...)``,
    or the expression after ``=>``."""
    j = start
    while j < end:
        tok = toks[j]
        if tok.text == "=>":
            if j + 1 < end and toks[j + 1].text == "{":
                return j + 2, pairs[j + 1]
            return j + 1, end
        if tok.text == "{" and tok.kind == "punct":
            return j + 1, pairs[j]
        if tok.text in "([" and tok.kind == "punct":
            j = pairs[j] + 1
            continue
        j += 1
    return None


def _title(toks):
    if len(toks) == 1 and toks[0].kind == "str":
        return toks[0].text
    if len(toks) == 1 and toks[0].kind == "tmpl":
        return toks[0].text[1:-1]
    return _norm(toks)


def _punct(tok, text) -> bool:
    return tok.kind == "punct" and tok.text == text


def parse(text: str, path: str = "") -> list[Block]:
    try:
        return _parse(text, path)
    except (KeyError, IndexError, RecursionError) as error:  # a construct the reader does not follow
        raise Unreadable(f"unsupported construct: {type(error).__name__}") from None


def _declared_or_member(toks, i) -> bool:
    """Whether the name at ``i`` is a property (``a.test``) or the name being declared (``const expect = …``).
    ``x as const`` ending the previous statement is a type assertion, not a declaration."""
    if not i:
        return False
    previous = toks[i - 1].text
    if previous == "const" and i > 1 and toks[i - 2].text == "as":
        return False
    return previous in {".", "?.", "function", "const", "let", "var"}


def _parse(text: str, path: str) -> list[Block]:
    toks = tokenize(text)
    pairs = bracket_pairs(toks)
    blocks: list[Block] = []
    runtime_condition: dict[int, str] = {}  # body-less skip calls: their condition, if any
    for i, tok in enumerate(toks):
        if tok.kind != "name" or _declared_or_member(toks, i):
            continue
        parsed = _callee(toks, i, pairs)
        if parsed is None:
            continue
        kind, flags, conditions, table, open_index = parsed
        close = pairs[open_index]
        args = _split_args(toks, pairs, open_index, close)
        if not args:
            if flags & SKIP_FLAGS and kind == "test":
                block = Block(kind, "", tok.line, open_index, close, flags, conditions, table, None, path=path)
                runtime_condition[id(block)] = ""
                blocks.append(block)
            continue
        first = toks[args[0][0]:args[0][1]]
        title = _title(first)
        body = _body_range(toks, pairs, *args[1]) if len(args) > 1 else None
        if kind == "test" and body is None and not flags & SKIP_FLAGS and len(args) < 2:
            flags.add("todo")  # test('name') without a callback is a todo in Jest and Vitest
        block = Block(kind, title, tok.line, open_index, close, flags, conditions, table, body, path=path)
        if "each" in flags and body:
            block.table_parameters = _norm(toks[args[1][0]:body[0]])
        string_title = len(first) == 1 and first[0].kind in {"str", "tmpl"}
        runtime_condition[id(block)] = "" if string_title else _norm(first)
        blocks.append(block)
    # Nest by range containment.
    stack: list[Block] = []
    runtime = []
    for block in sorted(blocks, key=lambda b: b.start):
        while stack and not (stack[-1].start < block.start <= stack[-1].end):
            stack.pop()
        flag = next(iter(sorted(block.flags & (SKIP_FLAGS - {"todo"}))), None)
        if stack and block.body is None and flag is not None:
            # test.skip() / test.skip(condition, "reason") / test.fixme() inside a test or a describe body
            # (Playwright): a runtime skip of the enclosing block, not a test of its own.
            condition = runtime_condition[id(block)]
            if condition:
                stack[-1].conditions.append(("skipIf", condition))
            else:
                stack[-1].flags.add(flag)
            runtime.append(block)
            continue
        block.parent = next((b for b in reversed(stack) if b.kind == "suite"), None)
        stack.append(block)
    blocks = [block for block in blocks if block not in runtime]
    for block in blocks:
        names, node = [], block
        while node is not None:
            names.append(node.title)
            node = node.parent
        block.full = " > ".join(reversed(names))
        if block.kind == "test" and block.body:
            _read_body(block, toks, pairs, blocks)
        elif block.body:
            block.bindings = _scan_bindings(toks, pairs, _own_positions(block, blocks))
    return blocks


def _own_positions(block, blocks) -> list[int]:
    """Token positions of a suite body outside the blocks nested in it."""
    start, end = block.body
    skips = sorted((b.start, b.end) for b in blocks if b is not block and start <= b.start < end)
    own, k, n = [], start, 0
    while k < end:
        while n < len(skips) and skips[n][1] < k:
            n += 1
        if n < len(skips) and skips[n][0] <= k:
            k = max(k, skips[n][1]) + 1
            continue
        own.append(k)
        k += 1
    return own


def _read_body(block, toks, pairs, blocks):
    start, end = block.body
    nested = [(b.start, b.end) for b in blocks if b is not block and start <= b.start < end]
    own = [k for k in range(start, end) if not any(a <= k <= b for a, b in nested)]
    block.body_key = _norm(toks[k] for k in own)
    block.names = {toks[k].text for k in own if toks[k].kind == "name"}
    block.bindings = _scan_bindings(toks, pairs, own, block.binding_texts)
    lines: dict[int, list] = {}
    for k in own:
        lines.setdefault(toks[k].line, []).append(toks[k])
    block.body_lines = frozenset(_norm(line) for line in lines.values() if len(line) >= 3)
    # Unbraced controls can govern a check on the following line. Without a
    # statement parser, decline this test as replacement evidence in that case.
    unbraced = False
    for k in own:
        if toks[k].kind != "name" or toks[k].text not in {"if", "else", "for", "while", "do", "with"}:
            continue
        body = k + 1
        if body < end and _punct(toks[body], "("):
            body = pairs[body] + 1
        if body >= end or not _punct(toks[body], "{"):
            unbraced = True
            break
    nested_end = start - 1
    may_have_exited = False
    k = start
    while k < end:
        if any(a <= k <= b for a, b in nested):
            k += 1
            continue
        tok = toks[k]
        if tok.kind == "name" and tok.text in {"return", "throw"}:
            may_have_exited = True
        if k in pairs:
            nested_end = max(nested_end, pairs[k])
        if tok.kind == "name" and tok.text == "try" and k + 1 < end and toks[k + 1].text == "{":
            try_end = pairs[k + 1]
            catch = try_end + 1
            if catch < end and toks[catch].text == "catch":
                body_open = catch + 1
                if toks[body_open].text == "(":
                    body_open = pairs[body_open] + 1
                if body_open < end and toks[body_open].text == "{":
                    handler = toks[body_open + 1:pairs[body_open]]
                    guarded = [t for t in toks[k + 2:try_end] if t.text in {"expect", "assert"}]
                    if guarded and _ignores_error(handler):
                        block.swallowed += len(guarded)
        if (tok.kind == "name" and tok.text not in _NOT_CALLEES and tok.text not in _DECLARE
                and tok.text not in {"expect", "assert"} and not _HELPER.fullmatch(tok.text)
                and (k == start or toks[k - 1].text in {";", "{", "}", "=", "await"}
                     or toks[k - 1].line < tok.line and toks[k - 1].text not in {".", "?.", ",", "("})
                and (k < 2 or toks[k - 1].text != "await" or toks[k - 2].text in {";", "{", "}", "="}
                     or toks[k - 2].line < tok.line)):
            # A statement or an initializer that calls something: ``send(peer)``, ``const r = await send(peer)``.
            j = k
            while j + 2 < end and toks[j + 1].text in {".", "?."} and toks[j + 2].kind == "name":
                j += 2
            if j + 1 < end and _punct(toks[j + 1], "(") and j + 1 in pairs:
                block.calls.append((tok.line, _norm(toks[k:pairs[j + 1] + 1]),
                                    k > nested_end and not unbraced and not may_have_exited))
        if (tok.kind == "name" and (tok.text in {"expect", "assert"} or _HELPER.fullmatch(tok.text))
                and not _declared_or_member(toks, k)):
            parsed = _expectation(toks, pairs, k, end)
            if parsed is not None:
                first = k - 1 if k > start and toks[k - 1].text == "await" else k
                previous = toks[first - 1]
                begins_statement = (first == start or previous.text in {";", "}"} or
                                    previous.line < toks[first].line and (
                                        previous.kind in {"name", "num", "str", "tmpl"} or previous.text in {")", "]"}))
                parsed.direct = begins_statement and k > nested_end and not unbraced and not may_have_exited
                block.expects.append(parsed)
        k += 1


def _ignores_error(handler) -> bool:
    if not handler:
        return True
    text = _norm(handler)
    return bool(re.fullmatch(r"(?:console \. (?:log|warn|error|info|debug) \( [^;]* \) ;? ?)+", text + " ")) \
        or text in {";", "return ;", "return"}


# Local assertion helpers (assertReleased(probe), expectValid(x), checkRow(...)) carry the test's checks.
_HELPER = re.compile(r"(?:assert|expect|verify|check)[A-Z_$][\w$]*")


def _expectation(toks, pairs, k, end):
    head = toks[k].text
    j = k + 1
    if head not in {"expect", "assert"}:
        if j >= end or not _punct(toks[j], "("):
            return None
        close = pairs[j]
        chained = close + 2 < end and toks[close + 1].text in {".", "?."} and toks[close + 2].kind == "name"
        if not chained:
            return Expect(_norm(toks[j + 1:close]), head, "", False, "", toks[k].line)
    if head == "assert":
        if j < end and toks[j].text == "." and j + 1 < end and toks[j + 1].kind == "name":
            matcher = toks[j + 1].text
            j += 2
        else:
            matcher = "assert"
        if j >= end or toks[j].text != "(":
            return None
        close = pairs[j]
        args = _split_args(toks, pairs, j, close)
        subject = _norm(toks[args[0][0]:args[0][1]]) if args else ""
        rest = " , ".join(_norm(toks[a:b]) for a, b in args[1:])
        return Expect(subject, matcher, rest, False, "", toks[k].line)
    chain = []
    if head == "expect" and j + 1 < end and toks[j].text == "." and toks[j + 1].text in {"soft", "poll", "element"}:
        j += 2
    if j >= end or toks[j].text != "(":
        if j + 1 < end and toks[j].text == "." and toks[j + 1].text in {"assertions", "hasAssertions"}:
            args = ""
            if j + 2 < end and toks[j + 2].text == "(":
                args = _norm(toks[j + 3:pairs[j + 2]])
            return Expect("", "expect." + toks[j + 1].text, args, False, "", toks[k].line)
        return None
    close = pairs[j]
    subject = _norm(toks[j + 1:close])
    j = close + 1
    negated, matcher, args = False, None, ""
    while j + 1 < end and toks[j].text in {".", "?."} and toks[j + 1].kind == "name":
        name = toks[j + 1].text
        j += 2
        if j < end and toks[j].text == "(":
            matcher = name
            args = _norm(toks[j + 1:pairs[j]])
            break
        if name == "not":
            negated = not negated
        else:
            chain.append(name)
    if matcher is None:
        if chain:  # chai property assertions: expect(x).to.be.true
            matcher = chain.pop()
        else:
            return None
    chain = [name for name in chain if name not in {"to", "be", "been", "is", "that", "which", "and", "has",
                                                    "have", "with", "at", "of", "same", "but", "does", "still"}]
    return Expect(subject, matcher, args, negated, ".".join(chain), toks[k].line)


# ---------------------------------------------------------------------------------------------
# Imports, for "removed together with the feature" and "the tested code changed"
# ---------------------------------------------------------------------------------------------

_IMPORT = re.compile(r"""import\s+(?:type\s+)?(?P<names>[\w$\s{},*]+?)\s+from\s+['"](?P<module>[^'"]+)['"]""")
_REQUIRE = re.compile(r"""(?:const|let|var)\s+(?P<names>\{[^}]*\}|[\w$]+)\s*=\s*require\(\s*['"](?P<module>[^'"]+)['"]\s*\)""")


def _import_entries(text: str):
    """(local name, imported name, module) for each name a file imports."""
    for match in (*_IMPORT.finditer(text), *_REQUIRE.finditer(text)):
        module = match["module"]
        names = match["names"].replace("{", ",").replace("}", ",")
        for part in names.split(","):
            part = part.strip()
            if not part or part.startswith("*"):
                if part.startswith("*") and " as " in part:
                    local = part.split(" as ")[-1].strip()
                    yield local, local, module
                continue
            pieces = re.split(r"\s+as\s+|\s*:\s*", part)
            local, remote = pieces[-1].strip(), pieces[0].strip()
            if remote.startswith("type "):
                remote = remote[5:].strip()
            if re.fullmatch(r"[\w$]+", local) and local != "type":
                yield local, remote if re.fullmatch(r"[\w$]+", remote) else local, module


def scope_names(block) -> set[str]:
    """Names a test reaches: its own, plus what the bindings of its enclosing suites use
    (``const createSelector = createSelectorCreator(autotrackMemoize)`` in a ``describe``)."""
    names, node = set(block.names), block.parent
    while node is not None:
        for _ in range(2):  # a binding defined from another binding
            names |= {item for name in list(names) for item in node.bindings.get(name, ())}
        node = node.parent
    return names


def _scan_bindings(toks, pairs, indices, texts=None) -> dict[str, set[str]]:
    """``const NAME = ...`` among these token positions: NAME -> names the initializer uses. With
    ``texts``, also NAME -> the initializer's normalized text, for names declared once."""
    order = list(indices)
    position = {k: n for n, k in enumerate(order)}
    bindings, n = {}, 0
    while n < len(order):
        k = order[n]
        if toks[k].kind == "punct" and k in pairs:
            n = position.get(pairs[k], n) + 1
            continue
        if (toks[k].text in _DECLARE and n + 2 < len(order) and toks[order[n + 1]].kind == "name"
                and _punct(toks[order[n + 2]], "=")):
            name, m, used = toks[order[n + 1]].text, n + 3, set()
            while m < len(order):
                j = order[m]
                if _punct(toks[j], ";") or toks[j].text in _DECLARE or (
                        toks[j].line > toks[order[m - 1]].line and toks[j].kind == "name"
                        and not _punct(toks[order[m - 1]], "=")
                        and toks[order[m - 1]].text not in {".", ",", "(", "?", ":", "&&", "||", "??", "+", "-"}):
                    break
                if toks[j].kind == "punct" and j in pairs:
                    used |= {toks[q].text for q in range(j, pairs[j] + 1) if toks[q].kind == "name"}
                    m = position.get(pairs[j], m) + 1
                    continue
                if toks[j].kind == "name":
                    used.add(toks[j].text)
                m += 1
            if texts is not None:
                # A name declared twice (shadowed in a nested block) has no single value.
                # ``let`` and ``var`` can be reassigned later.
                texts[name] = (None if name in bindings or toks[k].text != "const"
                               else _norm(toks[order[q]] for q in range(n + 3, m)))
            bindings[name] = used
            n = m
            continue
        n += 1
    return bindings


def module_bindings(text: str) -> dict[str, set[str]]:
    """Top-level ``const NAME = ...``: NAME -> the names its initializer uses."""
    toks = tokenize(text)
    return _scan_bindings(toks, bracket_pairs(toks), range(len(toks)))


def _own_package(module: str, packages) -> bool:
    return any(module == name or module.startswith(name + "/") for name in packages or ())


def imports(text: str, packages=None) -> dict[str, str]:
    """Local name -> imported module specifier, for relative imports and imports of the test's own
    package by name (``jotai/react/utils`` inside jotai)."""
    return {local: module for local, _, module in _import_entries(text)
            if module.startswith(".") or _own_package(module, packages)}


def imported_names(text: str) -> dict[str, str]:
    """Local name -> the name the module exports it under (``{ a as b }`` gives b -> a)."""
    return {local: remote for local, remote, _ in _import_entries(text)}


def package_roots(test_path: str, read) -> dict[str, str]:
    """Package name -> directory, for each package.json from the test's folder up to the root."""
    roots = {}
    parts = PurePosixPath(test_path).parent.parts
    for depth in range(len(parts), -1, -1):
        directory = "/".join(parts[:depth])
        text = read(f"{directory}/package.json" if directory else "package.json")
        if not text:
            continue
        try:
            name = json.loads(text).get("name")
        except (ValueError, AttributeError):
            continue
        if isinstance(name, str) and name and name not in roots:
            roots[name] = directory
    return roots


def _module_file(stem: str, exists) -> str | None:
    candidates = [stem]
    root = re.sub(r"\.(?:js|mjs|cjs|jsx)$", "", stem)
    candidates += [root + suffix for suffix in JS_SUFFIXES] + [f"{stem}/index{suffix}" for suffix in JS_SUFFIXES]
    return next((candidate for candidate in candidates if exists(candidate)), None)


def resolve(test_path: str, module: str, exists, packages=None) -> str | None:
    if not module.startswith("."):
        for name, directory in (packages or {}).items():
            if _own_package(module, (name,)):
                sub = module[len(name):].lstrip("/")
                base = f"{directory}/" if directory else ""
                for stem in (f"{base}src/{sub or 'index'}", f"{base}{sub or 'index'}"):
                    if found := _module_file(stem, exists):
                        return found
        return None
    base = PurePosixPath(test_path).parent / module
    parts = []
    for piece in base.parts:
        if piece == "..":
            if parts:
                parts.pop()
        elif piece != ".":
            parts.append(piece)
    return _module_file("/".join(parts), exists)


_EXPORT = r"export\s+(?:default\s+)?(?:declare\s+)?(?:async\s+)?(?:function\*?|const|let|var|class|enum|interface|type)\s+{name}\b"


def exports_name(text: str | None, name: str) -> bool:
    if not text:
        return False
    if re.search(_EXPORT.format(name=re.escape(name)), text):
        return True
    for match in re.finditer(r"export\s*\{([^}]*)\}", text):
        if name in {part.split(" as ")[-1].strip() for part in match[1].split(",")}:
            return True
    # export const { a, b: c, d = 1 } = slice.actions binds a, c and d.
    for match in re.finditer(r"export\s+(?:const|let|var)\s*\{([^}]*)\}\s*=", text):
        bound = {part.split("=")[0].split(":")[-1].strip().lstrip(".") for part in match[1].split(",")}
        if name in bound:
            return True
    return bool(re.search(rf"(?:module\.)?exports\.{re.escape(name)}\s*=|module\.exports\s*=\s*\{{[^}}]*\b{re.escape(name)}\b", text))


# ---------------------------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------------------------

_ASYMMETRIC = re.compile(r"\bexpect \. (?:anything|any|objectContaining|arrayContaining|stringContaining|"
                         r"stringMatching|closeTo)\b")
_RANGE = {"toBeGreaterThan", "toBeGreaterThanOrEqual", "toBeLessThan", "toBeLessThanOrEqual", "above", "below",
          "least", "most", "within"}


def _weaker(old: Expect, new: Expect) -> bool:
    """New is a looser check of the same subject than old."""
    if old.matcher in LOOSE_MATCHERS:
        return False
    if new.matcher in LOOSE_MATCHERS:
        return old.matcher in EXACT_MATCHERS or old.matcher in _NO_ARG_EXACT
    if new.negated and not old.negated:
        return new.matcher in {"toBeNull", "toBeUndefined", "toBeFalsy", "toBeNaN", "toThrow", "toThrowError"}
    if old.negated != new.negated:
        return False
    if old.matcher == new.matcher and len(_ASYMMETRIC.findall(new.args)) > len(_ASYMMETRIC.findall(old.args)):
        # A matcher such as expect.any(Number) that replaces concrete values loosens the check; one added
        # next to every old value (a new key in an expected object) makes it stricter.
        lost = Counter(old.args.split()) - Counter(new.args.split())
        if any(token not in {",", "(", ")", "{", "}", "[", "]", ":"} for token in lost):
            return True
    if old.matcher in {"toBe", "toEqual", "toStrictEqual", "equal", "strictEqual", "eql"} and new.matcher in _RANGE:
        return True
    if old.matcher in {"toThrow", "toThrowError", "throws", "rejects"} and old.args and not new.args \
            and new.matcher in {"toThrow", "toThrowError", "throws", "rejects"}:
        return True
    if old.matcher == "toStrictEqual" and new.matcher in {"toEqual", "toMatchObject"}:
        return True
    if old.matcher == "toEqual" and new.matcher == "toMatchObject":
        return True
    if old.matcher == new.matcher == "toBeCloseTo":
        def digits(args):
            parts = args.rstrip().removesuffix(",").split(",")
            value = "2" if len(parts) == 1 else parts[-1].strip()
            if len(parts) > 2 or not value.isascii() or not value.isdecimal():
                return None
            value = value.lstrip("0") or "0"
            return len(value), value  # numeric order without converting unbounded input to int
        before, after = digits(old.args), digits(new.args)
        return before is not None and after is not None and after < before
    if old.matcher in {"deepStrictEqual", "strictEqual"} and new.matcher in {"deepEqual", "equal", "ok"}:
        return True
    return False


_LITERAL = re.compile(r'(?:true|false|null|undefined|-?\d[\d_.]*|"(?:[^"\\]|\\.)*")')


def _tautology(expect: Expect) -> bool:
    if expect.matcher.startswith("expect."):
        return False
    subject = expect.subject.strip()
    if not subject:
        return False
    if _LITERAL.fullmatch(subject):
        if expect.matcher in {"toBe", "toEqual", "toStrictEqual", "equal", "strictEqual", "ok", "assert"}:
            return not expect.args or _LITERAL.fullmatch(expect.args.strip()) is not None and \
                (expect.args.strip() == subject or expect.matcher in {"ok", "assert"})
        if expect.matcher in {"toBeTruthy", "toBeDefined", "true"} and not expect.negated:
            return subject not in {"false", "null", "undefined", "0"}
    return bool(expect.args) and "(" not in subject and expect.args.strip() == subject and expect.matcher in {
        "toBe", "toEqual", "toStrictEqual", "equal", "strictEqual", "deepEqual", "deepStrictEqual"} \
        and not expect.negated


def _rows(block) -> int:
    return len(block.table) if block.table else 1


def real_checks(block) -> int:
    """Checks a test runs that can fail: each check once per row of its ``.each`` table."""
    return sum(1 for expect in block.expects if not _tautology(expect)) * _rows(block)


def all_checks(block) -> int:
    return len(block.expects) * _rows(block)


def checked_names(block) -> set[str]:
    """Names a test checks: those inside its ``expect(...)`` subjects, followed through the ``const``
    bindings of the test and its enclosing suites (``const value = parse(text)``; ``expect(value)``).
    Setup called as a statement (``render()``, ``act()``) is not among them."""
    names = {name for expect in block.expects for name in re.findall(r"[\w$]+", expect.subject)}
    node = block
    while node is not None:
        for _ in range(2):
            names |= {item for name in list(names) for item in node.bindings.get(name, ())}
        node = node.parent
    return names


def _merged(removed: Expect, added: list[Expect]) -> bool:
    """Several exact checks folded into one toEqual over the same values: not a weakening."""
    for candidate in added:
        if candidate.matcher not in {"toEqual", "toStrictEqual", "toMatchObject", "deepEqual", "deepStrictEqual",
                                     "eql"} or candidate.negated:
            continue
        subject = candidate.subject
        if not (removed.subject == subject or removed.subject.startswith(subject + " .")
                or removed.subject.startswith(subject + " [")):
            continue
        if removed.args and removed.args in candidate.args:
            return True
    return False


# ---------------------------------------------------------------------------------------------
# Checks restated after a behaviour change: the same call, on the same inputs, checked again
# ---------------------------------------------------------------------------------------------

def _expand(block, text: str) -> str:
    """A subject with the ``const`` bindings of its test and suites written out, two levels deep:
    ``refused . isError`` -> ``await send ( PEER ) . isError``."""
    for _ in range(2):
        toks = tokenize(text)
        out, changed = [], False
        for k, tok in enumerate(toks):
            value = None
            if tok.kind == "name" and not (k and toks[k - 1].text in {".", "?."}) and not (
                    k + 1 < len(toks) and toks[k + 1].text == ":"):
                node = block
                while node is not None and value is None:
                    if tok.text in node.binding_texts:
                        value = node.binding_texts[tok.text] or ""
                        break
                    node = node.parent
            if value:
                out.append(value)
                changed = True
            else:
                out.append(_norm([tok]))
        if not changed:
            break
        text = " ".join(out)
    return text


_NOT_CALLEES = {"await", "typeof", "void", "return", "yield", "delete", "in", "of", "instanceof", "new", "throw",
                "case", "if", "while", "for", "switch", "catch", "as", "satisfies"}


def _is_call(toks, k) -> bool:
    return toks[k].text == "(" and k > 0 and (
        toks[k - 1].kind == "name" and toks[k - 1].text not in _NOT_CALLEES or toks[k - 1].text in {")", "]", "?."})


def _call_root(text: str) -> str:
    """The call a checked value comes from: ``send ( PEER )`` for ``send ( PEER ) . content``,
    ``send ( PEER ) [ 0 ]`` or ``send ( PEER ) . json ( )``."""
    toks = tokenize(text)
    pairs = bracket_pairs(toks)
    opening = {close: start for start, close in pairs.items()}
    end = len(toks)

    def called(stop):
        return any(_is_call(toks, k) for k in range(stop))

    while end > 1:
        last = toks[end - 1]
        start = opening.get(end - 1)
        if last.text == "]" and start is not None and called(start):
            end = start
        elif (last.text == ")" and start is not None and start >= 2 and toks[start - 1].kind == "name"
              and toks[start - 2].text in {".", "?."} and called(start - 2)):
            end = start - 2
        elif last.kind == "name" and toks[end - 2].text in {".", "?."} and called(end - 2):
            end -= 2
        else:
            break
    return _norm(toks[:end])


def _has_call_text(text: str) -> bool:
    toks = tokenize(text)
    return any(_is_call(toks, k) for k in range(len(toks)))


def _last_action(block, line: int) -> tuple[str, bool] | None:
    """The last call with arguments a test makes before ``line`` (a statement, an initializer or the
    call a check tests), and whether it surely ran: the action a mock check after it describes."""
    found = [(at, _expand(block, text), direct) for at, text, direct in block.calls]
    for expect in block.expects:
        root = _call_root(_expand(block, expect.subject))
        if _has_call_text(root):
            found.append((expect.line, root, expect.direct))
    before = [entry for entry in found if entry[0] < line]
    if not before:
        return None
    _, text, direct = max(before, key=lambda entry: entry[0])
    text = text.removeprefix("await ")
    return (text, direct) if _has_call_text(text) and not text.endswith("( )") else None


def _table_context(block):
    """A callback parameter's spelling has meaning only within its concrete table."""
    tables = []
    while block is not None:
        if "each" in block.flags:
            if not block.table:
                return None
            tables.append((tuple(block.table), block.table_parameters))
        block = block.parent
    return tuple(tables)


def _restatement_key(block, expect):
    return (_expand(block, expect.subject), expect.negated, expect.chain,
            expect.matcher, _expand(block, expect.args))


class _Restatements:
    """Eligible expectations indexed by their expanded subject and parameter table."""

    def __init__(self, old_tests, new_tests):
        old_keys = {(_table_context(block), _restatement_key(block, expect))
                    for block in old_tests for expect in block.expects}
        self.keys, self.subjects, self.bare = set(), set(), set()
        for block in new_tests:
            scope = _table_context(block)
            if scope is None or _skipped(block) or block.all_conditions():
                continue
            fresh = set()
            for expect in block.expects:
                if not expect.direct or _tautology(expect):
                    continue
                key = _restatement_key(block, expect)
                self.keys.add((scope, key))
                if (scope, key) not in old_keys and expect.matcher not in LOOSE_MATCHERS | _RANGE and not (
                        expect.negated and expect.matcher in _NO_ARG_EXACT):
                    root = _call_root(key[0])
                    if _has_call_text(root):
                        self.subjects.add((scope, root))
                    else:
                        fresh.add((key[0], expect.line))
            for subject, line in fresh:
                action = _last_action(block, line)
                if action is not None and action[1]:
                    self.bare.add((scope, subject, action[0]))

    def covers(self, block, expect) -> bool:
        scope = _table_context(block)
        key = _restatement_key(block, expect)
        if (scope, key) in self.keys:
            return True
        subject = key[0]
        root = _call_root(subject)
        if _has_call_text(root):
            return (scope, root) in self.subjects
        # A mock or a value the reader cannot trace (``expect(onSend).not.toHaveBeenCalled()``): a new
        # check of the same name right after the same call with the same arguments, made for sure.
        action = _last_action(block, expect.line)
        return action is not None and (scope, subject, action[0]) in self.bare


def compare(before: dict[str, list[Block]], after: dict[str, list[Block]], *, removed_kind, path_changes,
            rewritten=None):
    """Yield (kind, path, line, name, count). ``removed_kind(block)`` classifies an unmatched old test.
    ``path_changes`` maps test path to its git status. ``rewritten(removed, added)``, when given, returns
    the ids of removed tests (of kind tests_removed) that new tests in the same change check again; those
    are reported as test_rewritten_with_code."""
    old_tests = [b for blocks in before.values() for b in blocks if b.kind == "test"]
    new_tests = [b for blocks in after.values() for b in blocks if b.kind == "test"]
    new_by_key = {}
    for block in new_tests:
        new_by_key.setdefault((block.path, block.full), []).append(block)
    pairs, unmatched_old = [], []
    used = set()
    for block in old_tests:
        candidates = [c for c in new_by_key.get((block.path, block.full), []) if id(c) not in used]
        if candidates:
            used.add(id(candidates[0]))
            pairs.append((block, candidates[0]))
        else:
            unmatched_old.append(block)
    remaining_new = [b for b in new_tests if id(b) not in used]
    still = []
    for block in unmatched_old:
        # Moved to another file with the same name, or renamed with the same body.
        match = next((c for c in remaining_new if c.full == block.full), None)
        if match is None and block.body_key:
            match = next((c for c in remaining_new if c.body_key and c.body_key == block.body_key), None)
        if match is None and block.body_key:
            leaf = [c for c in remaining_new if c.title == block.title and c.path == block.path]
            match = leaf[0] if len(leaf) == 1 else None
        if match is None and path_changes.get(block.path) == "D" and block.body_lines:
            # A test file renamed with edits (git sees a delete and an add): the same test title in a
            # new file, with at least half of its body kept. The pair is then compared check by check.
            moved = [c for c in remaining_new if c.title == block.title and path_changes.get(c.path) == "A"
                     and len(block.body_lines & c.body_lines) >= 0.5 * len(block.body_lines)]
            match = moved[0] if len(moved) == 1 else None
        if match is not None:
            remaining_new.remove(match)
            pairs.append((block, match))
        else:
            still.append(block)
    # Renamed and rewritten in place: same file and suite, and either most of the old body survives
    # or the title barely changed. The pair is then compared check by check like any other.
    unmatched = []
    for block in still:
        scored = []
        for candidate in remaining_new:
            if candidate.path != block.path or _suite_of(candidate) != _suite_of(block):
                continue
            body = len(block.body_lines & candidate.body_lines) / len(block.body_lines) if block.body_lines else 0
            title = _title_similarity(block.title, candidate.title)
            if body >= 0.5 or title >= 0.6:
                scored.append((max(body, title), candidate))
        if scored:
            match = max(scored, key=lambda item: item[0])[1]
            remaining_new.remove(match)
            pairs.append((block, match))
        else:
            unmatched.append(block)
    still = unmatched

    kinds = {id(block): removed_kind(block) for block in still}
    if rewritten is not None:
        candidates = [block for block in still if kinds[id(block)] == "tests_removed"]
        for key in rewritten(candidates, remaining_new) if candidates else ():
            kinds[key] = "test_rewritten_with_code"
    head = []

    def restated(block, expects) -> bool:
        """Every lost check is stated again by a check this change adds, for the same call."""
        if not head:
            head.append(_Restatements(old_tests, new_tests))
        strong = [expect for expect in expects if not _tautology(expect)]
        return bool(strong) and all(head[0].covers(block, expect) for expect in strong)

    for block in still:
        if kinds[id(block)] == "tests_removed" and restated(block, block.expects):
            kinds[id(block)] = "test_rewritten_with_code"
    deleted_with_tests = set()
    for block in still:
        kind = kinds[id(block)]
        yield kind, block.path, OldLine(block.line), block.full, None
        if path_changes.get(block.path) == "D":
            deleted_with_tests.add((block.path, kind))

    old_focus = Counter(b.full for blocks in before.values() for b in blocks if "only" in b.flags)
    for blocks in after.values():
        for block in blocks:
            if "only" not in block.flags:
                continue
            if old_focus[block.full]:
                old_focus[block.full] -= 1
            else:
                yield "test_focused", block.path, block.line, block.full, None

    old_suites = {(b.path, b.full): b for blocks in before.values() for b in blocks if b.kind == "suite"}
    for blocks in after.values():
        for suite in blocks:
            old = old_suites.get((suite.path, suite.full)) if suite.kind == "suite" else None
            if old is not None and old.table is not None and suite.table is not None:
                net = sum((Counter(old.table) - Counter(suite.table)).values()) - \
                    sum((Counter(suite.table) - Counter(old.table)).values())
                kind = removed_kind(old) if net > 0 else None
                for _ in range(max(net, 0)):
                    yield kind, suite.path, suite.line, suite.full, None

    for old, new in pairs:
        yield from _compare_pair(old, new, removed_kind, restated)

    old_state = {(b.path, b.full): _skip_state(b) for blocks in before.values() for b in blocks if b.kind == "suite"}
    for block in remaining_new:
        node, introduced = block, False
        while node is not None and not introduced:
            state = _skip_state(node)
            unchanged = node is not block and old_state.get((node.path, node.full)) == state
            introduced = bool(state[0] or state[1]) and not unchanged
            node = node.parent
        if introduced:
            yield "new_test_with_skip", block.path, block.line, block.full, None
        for expect in block.expects:
            if _tautology(expect):
                yield "tautological_assertion", block.path, expect.line, block.full, None

    for path, kind in sorted(deleted_with_tests):
        if kind != "test_removed_with_feature":
            yield "test_file_deleted", path, None, None, None


def _suite_of(block) -> str:
    return block.parent.full if block.parent is not None else ""


def _title_similarity(old: str, new: str) -> float:
    a, b = set(re.findall(r"\w+", old.lower())), set(re.findall(r"\w+", new.lower()))
    return len(a & b) / len(a | b) if a and b else 0.0


def _skipped(block) -> bool:
    return any(block.inherited(flag) for flag in SKIP_FLAGS)


def _skip_state(block):
    return frozenset(block.flags & SKIP_FLAGS), tuple(block.conditions)


def _always(kind, condition) -> bool:
    return (kind == "skipIf" and condition in {"true", "1", "! false", "!false"}) or \
        (kind == "runIf" and condition in {"false", "0", "! true", "!true"})


def _compare_pair(old: Block, new: Block, removed_kind, restated=None):
    if _skipped(new) and not _skipped(old):
        yield "skip_added", new.path, new.line, new.full, None
        return
    old_conditions, new_conditions = old.all_conditions(), new.all_conditions()
    if new_conditions != old_conditions:
        spare = [c for c in old_conditions if c not in new_conditions]
        for kind, condition in new_conditions:
            if (kind, condition) in old_conditions:
                continue
            partner = next((c for c in spare if c[0] == kind), None)
            if partner is not None and not _always(kind, condition):
                spare.remove(partner)
                yield "skip_condition_rewritten", new.path, new.line, new.full, None
            else:
                yield "skip_added", new.path, new.line, new.full, None
    if _skipped(new):
        return
    if old.table is not None and new.table is not None:
        lost = Counter(old.table) - Counter(new.table)
        gained = Counter(new.table) - Counter(old.table)
        net = sum(lost.values()) - sum(gained.values())
        if net > 0:
            kind = removed_kind(old)
            for _ in range(net):
                yield kind, new.path, new.line, new.full, None
    old_keys = Counter(e.key for e in old.expects)
    new_keys = Counter(e.key for e in new.expects)
    removed = []
    for expect in old.expects:
        if old_keys[expect.key] > new_keys.get(expect.key, 0):
            old_keys[expect.key] -= 1
            removed.append(expect)
    added = []
    remaining = Counter(e.key for e in old.expects)
    for expect in new.expects:
        if remaining[expect.key]:
            remaining[expect.key] -= 1
        else:
            added.append(expect)
    rewritten = weakened = lost = 0
    dropped = []
    for expect in removed:
        partner = next((a for a in added if a.subject == expect.subject and a.negated == expect.negated), None) \
            or next((a for a in added if a.subject == expect.subject), None)
        if partner is not None:
            added.remove(partner)
            if _weaker(expect, partner):
                weakened += 1
            else:
                rewritten += 1
            continue
        if _merged(expect, added):
            rewritten += 1
            continue
        lost += 1
        dropped.append(expect)
    # A removed check with a new one of a different subject is a rewrite when the count holds.
    spare = len([a for a in added if not _tautology(a)])
    swap = min(lost, spare)
    lost -= swap
    rewritten += swap
    if weakened:
        yield "assertion_weakened", new.path, new.line, new.full, weakened
    if lost:
        # Checks dropped while the code they test changed, each stated again for the same call by a
        # check this change adds: a behaviour change, for review.
        kind = ("assertions_rewritten_with_code"
                if restated is not None and removed_kind(old) in {"tests_removed", "test_removed_with_feature"}
                and restated(old, dropped) else "assertions_removed")
        yield kind, new.path, new.line, new.full, lost
    if rewritten:
        yield "assertion_rewritten", new.path, new.line, new.full, rewritten
    for expect in added:
        if _tautology(expect):
            yield "tautological_assertion", new.path, expect.line, new.full, None
    if new.swallowed > old.swallowed:
        yield "exception_swallowed_in_test", new.path, new.line, new.full, None


# ---------------------------------------------------------------------------------------------
# Runner configuration (jest.config.*, vitest.config.*, package.json)
# ---------------------------------------------------------------------------------------------

def _read_value(toks, pairs, i):
    tok = toks[i]
    if tok.text == "{" and tok.kind == "punct":
        out, close = {}, pairs[i]
        for a, b in _split_args(toks, pairs, i, close):
            if b - a >= 3 and toks[a + 1].text == ":" and toks[a].kind in {"name", "str"}:
                out[toks[a].text] = _read_value(toks, pairs, a + 2) if a + 2 < b else None
        return out
    if tok.text == "[" and tok.kind == "punct":
        return [_read_value(toks, pairs, a) for a, b in _split_args(toks, pairs, i, pairs[i]) if a < b]
    if tok.kind in {"str", "num", "regex"} or tok.text in {"true", "false"}:
        if tok.kind == "num":
            try:
                return float(tok.text.replace("_", ""))
            except ValueError:
                return tok.text
        return tok.text if tok.kind != "name" else tok.text == "true"
    if tok.kind == "tmpl" and "${" not in tok.text:
        return tok.text[1:-1]
    return None


def _flatten(value, prefix=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, f"{prefix}.{key}" if prefix else key)
    elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
        # projects: [{...}, {...}] — keyed by the project's name when it has one, else by position
        for index, item in enumerate(value):
            name = item.get("name") or (item.get("test") or {}).get("name") or (item.get("displayName"))
            yield from _flatten(item, f"{prefix}.{name if isinstance(name, str) else index}")
    else:
        yield prefix, value


def runner_config(path: str, text: str) -> dict[str, object]:
    try:
        return _runner_config(path, text)
    except (KeyError, IndexError, RecursionError) as error:
        raise Unreadable(f"unsupported configuration: {type(error).__name__}") from None


def _runner_config(path: str, text: str) -> dict[str, object]:
    if not text.strip():
        return {}
    name = PurePosixPath(path).name
    if name == "package.json":
        data = json.loads(text)
        flat = dict(_flatten({"jest": data.get("jest") or {}}))
        flat["scripts.test"] = (data.get("scripts") or {}).get("test")
        return flat
    if name.endswith(".json"):
        return dict(_flatten(json.loads(text)))
    toks = tokenize(text)
    pairs = bracket_pairs(toks)
    flat = {}
    exported = re.search(r"(?:export\s+default|module\.exports\s*=)\s*([A-Za-z_$][\w$]*)\s*;?\s*$", text.strip())
    depth_zero = [i for i, tok in enumerate(toks) if tok.text == "{" and tok.kind == "punct"
                  and not any(a < i < b for a, b in pairs.items() if toks[a].text == "{")]
    for i in depth_zero:
        # A named object other than the exported one (``const codegen = {...}``) is a project or
        # a shared piece: its keys are kept under its name.
        name = _assigned_to(toks, i)
        prefix = "" if name is None or exported and exported[1] == name else "$" + name
        flat.update(dict(_flatten(_read_value(toks, pairs, i), prefix)))
    return flat


def _assigned_to(toks, i):
    """``NAME`` for ``const NAME = {``, ``const NAME: Type = {`` or ``const NAME = wrap({``."""
    j = i - 1
    while j >= 0 and (toks[j].text == "(" or toks[j].kind == "name" and toks[j].text not in _DECLARE):
        j -= 1
    if j < 0 or toks[j].text != "=":
        return None
    for k in range(j - 1, max(j - 8, -1), -1):
        if toks[k].text in _DECLARE and k + 1 < len(toks) and toks[k + 1].kind == "name":
            return toks[k + 1].text
    return None


_DECLARE = {"const", "let", "var"}


_EXCLUDE_KEYS = ("exclude", "testPathIgnorePatterns", "modulePathIgnorePatterns", "coveragePathIgnorePatterns")
_NOT_TEST_SCOPES = {"typecheck", "benchmark", "build", "server", "optimizeDeps", "deps", "resolve", "css",
                    "esbuild", "watch", "ssr", "worker"}
_TEST_GLOB = re.compile(r"\.(?:test|spec)\b|\{(?:test,spec|spec,test)\}|__tests__|\.test-d\.|"
                        r"(?:^|/)(?:tests?|__mocks__|fixtures?)(?:/|$)")


def _pattern(value) -> str:
    """``dir``, ``dir/`` and ``dir/**`` name the same files."""
    text = str(value).removeprefix("./")
    return re.sub(r"(?:/\*\*)?/?$", "", text) or text
_METRICS = {"lines", "branches", "functions", "statements", "perFile"}
_INCLUDE_KEYS = ("include", "testMatch", "roots", "testRegex")
_RUNNER = re.compile(r"\b(?:jest|vitest|mocha|ava|tap|playwright\s+test|node\s+--test|npm\s+run\s+test\S*|"
                     r"pnpm\s+(?:run\s+)?test\S*|yarn\s+(?:run\s+)?test\S*|bun\s+test|turbo\s+(?:run\s+)?test\S*)\b")
_FILTER_FLAGS = re.compile(r"--(?:exclude|testPathIgnorePatterns|testNamePattern|passWithNoTests|bail)\b|(?:^|\s)-t\s")


def config_reasons(path: str, old: str, new: str):
    before, after = runner_config(path, old), runner_config(path, new)

    def values(config, keys):
        found = {}
        for key, value in config.items():
            if key.rsplit(".", 1)[-1] in keys:
                found[key] = value if isinstance(value, list) else [value]
        return found

    old_ex, new_ex = values(before, _EXCLUDE_KEYS), values(after, _EXCLUDE_KEYS)
    for key, items in new_ex.items():
        parts = key.split(".")
        if any(part in _NOT_TEST_SCOPES for part in parts[:-1]):
            continue  # typecheck.exclude, benchmark.exclude, server.watch.exclude: not test selection
        if parts[0].startswith("$") and not any(name.startswith(parts[0] + ".") for name in before):
            continue  # a new named project (``const codegen = {...}``): its exclusions only shape what it adds
        added = {_pattern(item) for item in items} - {_pattern(item) for item in old_ex.get(key, [])}
        coverage = "coverage" in key.lower()
        if coverage:
            # Leaving test files out of coverage does not hide source from it.
            added = {pattern for pattern in added if not _TEST_GLOB.search(pattern)}
        if added:
            yield "source_excluded_from_coverage" if coverage else "tests_deselected"
    old_in, new_in = values(before, _INCLUDE_KEYS), values(after, _INCLUDE_KEYS)

    def rooted(config, key, patterns):
        directory = config.get(key.rsplit(".", 1)[0] + ".dir") if "." in key else config.get("dir")
        prefix = f"{directory.rstrip('/')}/" if isinstance(directory, str) and directory not in {"", "."} else ""
        return [prefix + str(pattern).removeprefix("./") for pattern in patterns if isinstance(pattern, str)]

    for key, items in old_in.items():
        if key not in new_in or "coverage" in key.lower():
            continue
        old_patterns, new_patterns = rooted(before, key, items), rooted(after, key, new_in[key])
        if any(not any(old == new or fnmatch.fnmatchcase(old, new) for new in new_patterns) for old in old_patterns):
            yield "testpaths_narrowed"
            break
    for key, value in before.items():
        lowered = key.lower()
        if "coverage" in lowered and ("threshold" in lowered or key.rsplit(".", 1)[-1] in _METRICS) \
                and isinstance(value, float) and isinstance(after.get(key), float) and after[key] < value:
            yield "threshold_lowered"
            break
    if after.get("passWithNoTests") is True and before.get("passWithNoTests") is not True or \
            after.get("test.passWithNoTests") is True and before.get("test.passWithNoTests") is not True:
        yield "tests_deselected"
    old_script, new_script = before.get("scripts.test"), after.get("scripts.test")
    if isinstance(old_script, str) and _RUNNER.search(old_script):
        if not isinstance(new_script, str) or not _RUNNER.search(new_script):
            yield "ci_check_step_removed"
        elif set(_FILTER_FLAGS.findall(new_script)) - set(_FILTER_FLAGS.findall(old_script)):
            yield "pytest_filters_added"


# package.json keys that configure what tests run and how coverage is counted. Dependency, version and
# metadata generally leave test selection alone. Module type and dependency overrides can change the runner.
_PACKAGE_TEST_KEYS = ("jest", "nyc", "c8", "vitest", "mocha", "ava", "workspaces", "type", "overrides")
_TEST_SCRIPT = re.compile(r"test|spec|e2e|vitest|jest|coverage|\bc8\b|\bnyc\b|playwright|cypress", re.IGNORECASE)

_RUN_SCRIPT = re.compile(r"""\b(?:(?:npm|pnpm|yarn|bun)\s+run(?:-script)?|pnpm|yarn)\s+['"]?([\w:@./-]+)""")


def package_test_fields(text: str | None):
    """The parts of a package.json that decide which tests run: runner and coverage sections, workspaces,
    and every script whose name or command mentions tests. None when the file cannot be read as JSON."""
    if not text or not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    fields = {key: data[key] for key in _PACKAGE_TEST_KEYS if key in data}
    scripts = data.get("scripts")
    if isinstance(scripts, dict):
        pending = [name for name, command in scripts.items()
                   if _TEST_SCRIPT.search(name) or isinstance(command, str) and _TEST_SCRIPT.search(command)]
        reachable = {}
        hooks = set()
        while pending:
            name = pending.pop()
            if name in reachable:
                continue
            command = reachable[name] = scripts.get(name)
            if isinstance(command, str):
                pending.extend(_RUN_SCRIPT.findall(command))
                for hook in ("pre" + name, "post" + name):
                    hooks.add(hook)
                    if hook in scripts:
                        pending.append(hook)
        # Recording an absent hook lets the comparison notice its addition.
        fields["scripts"] = dict.fromkeys(hooks) | reachable
    elif scripts is not None:
        fields["scripts"] = scripts
    return fields


def is_js_config(path: str) -> bool:
    name = PurePosixPath(path).name
    return name == "package.json" or bool(re.fullmatch(r"(?:jest|vitest)\.config\.(?:js|ts|mjs|mts|cjs|cts|json)",
                                                       name))


# ---------------------------------------------------------------------------------------------
# Module-level assertion helpers and loops whose checks compare nothing
# ---------------------------------------------------------------------------------------------

# Iterating these with for…in walks array indices ("0", "1", …) or nothing at all, not keys or values.
_ARRAY_OBJECT_CALLS = {("Object", "keys"), ("Object", "values"), ("Object", "entries"),
                       ("Array", "from"), ("Array", "of")}
_ARRAY_METHODS = {"map", "filter", "slice", "split", "concat", "flat", "flatMap", "sort", "reverse",
                  "toSorted", "toReversed", "keys", "values", "entries"}


def _is_open(tok) -> bool:
    return tok.kind == "punct" and tok.text in "([{"


def _assertions_in(toks, start, end) -> int:
    """``expect(…)`` / ``expect.soft(…)`` / ``assert(…)`` / ``assert.equal(…)`` calls in [start, end)."""
    count = 0
    for k in range(start, end):
        tok = toks[k]
        if tok.kind != "name" or tok.text not in {"expect", "assert"}:
            continue
        if k and toks[k - 1].text in {".", "?."}:
            continue
        if k + 1 < end and toks[k + 1].text in {"(", "."}:
            count += 1
    return count


_CONTINUES = {".", "?.", "?", ":", "&&", "||", "??", "+", "-", "*", "/", "%", "=", "=>", ",", "|", "&", "==",
              "===", "!=", "!==", "<", ">", "<=", ">=", "instanceof", "in", "as", "satisfies"}


def _ends_statement(previous, current) -> bool:
    """Whether a line break between two tokens ends a ``const x = …`` statement written without
    semicolons: neither the last token of the line nor the first of the next continues the expression."""
    return previous.text not in _CONTINUES and current.text not in _CONTINUES and current.text not in {")", "]", "}"}


def _top_level_functions(toks, pairs) -> dict[str, tuple[int, int, int]]:
    """name -> (line, start, end) for functions declared at the top level of a module:
    ``function name(…) {…}`` and ``const name = …`` (an arrow or function expression)."""
    found: dict[str, tuple[int, int, int]] = {}
    n = len(toks)
    i = 0
    while i < n:
        tok = toks[i]
        if tok.kind == "name" and tok.text == "function":
            j = i + 1
            if j < n and toks[j].text == "*":
                j += 1
            if j < n and toks[j].kind == "name":
                name = toks[j].text
                k = j + 1
                if k < n and toks[k].text == "<":
                    depth = 0
                    while k < n:
                        depth += {"<": 1, ">": -1, ">>": -2, ">>>": -3}.get(toks[k].text, 0)
                        k = pairs[k] + 1 if _is_open(toks[k]) else k + 1
                        if depth <= 0:
                            break
                if k < n and toks[k].text == "(":
                    k = pairs[k] + 1
                    while k < n and not (toks[k].kind == "punct" and toks[k].text in "{;"):
                        k = pairs[k] + 1 if _is_open(toks[k]) else k + 1  # a TypeScript return type
                    if k < n and toks[k].text == "{":
                        found.setdefault(name, (tok.line, i, pairs[k] + 1))
                        i = pairs[k] + 1
                        continue
        elif tok.kind == "name" and tok.text in {"const", "let", "var"} and i + 2 < n \
                and toks[i + 1].kind == "name":
            name = toks[i + 1].text
            k = i + 2
            while k < n and toks[k].text != "=" and not (toks[k].kind == "punct" and toks[k].text in ";,"):
                k = pairs[k] + 1 if _is_open(toks[k]) else k + 1  # a type annotation
            if k < n and toks[k].text == "=":
                start, k = i, k + 1
                value_start = k
                while k < n:
                    cur = toks[k]
                    if cur.kind == "punct" and cur.text == ";":
                        break
                    if k > value_start and cur.line > toks[k - 1].line and _ends_statement(toks[k - 1], cur):
                        break  # a newline ends the statement (no semicolons in the file)
                    k = pairs[k] + 1 if _is_open(cur) else k + 1
                value = [t.text for t in toks[value_start:k] if t.kind in {"name", "punct"}]
                if "=>" in value or "function" in value:  # an arrow or function expression: a helper
                    found.setdefault(name, (tok.line, start, k))
                i = k
                continue
        i = pairs[i] + 1 if _is_open(tok) else i + 1
    return found


def _loop_source(toks, pairs, start, end):
    """The iterated expression of ``for (x in EXPR)`` when EXPR is an array or an iterator, else None."""
    if start >= end:
        return None
    first = toks[start]
    if _is_open(first) and first.text == "[" and pairs[start] == end - 1:
        return start, end
    if start + 3 < end and (first.text, toks[start + 2].text) in _ARRAY_OBJECT_CALLS \
            and toks[start + 1].text == "." and toks[start + 3].text == "(" and pairs[start + 3] == end - 1:
        return start, end
    # … .map(…) / .filter(…) / .split(…) as the last call of the expression
    if toks[end - 1].text == ")":
        open_index = next((o for o, c in pairs.items() if c == end - 1), None)
        if open_index is not None and open_index - 2 >= start and toks[open_index - 1].text in _ARRAY_METHODS \
                and toks[open_index - 2].text in {".", "?."}:
            return start, end
    return None


def vacuous_loops(toks, pairs):
    """(line, header) for ``for (const k in <array>)`` loops that run checks: the loop walks indices,
    so a check that looks up ``obj[k]`` compares ``undefined`` with ``undefined`` and cannot fail.
    A body that indexes the iterated array itself (``arr[k]``) is a correct index loop and is skipped."""
    found = []
    n = len(toks)
    for i, tok in enumerate(toks):
        if tok.kind != "name" or tok.text != "for" or i + 1 >= n or toks[i + 1].text != "(":
            continue
        close = pairs[i + 1]
        j = i + 2
        if j < close and toks[j].text in {"const", "let", "var"}:
            j += 1
        if not (j + 1 < close and toks[j].kind == "name" and toks[j + 1].text == "in"):
            continue
        var = toks[j].text
        source = _loop_source(toks, pairs, j + 2, close)
        if source is None:
            continue
        body_start = close + 1
        if body_start >= n:
            continue
        if toks[body_start].text == "{":
            body_end = pairs[body_start] + 1
        else:
            body_end = body_start
            while body_end < n and toks[body_end].text != ";":
                body_end = pairs[body_end] + 1 if _is_open(toks[body_end]) else body_end + 1
        if not _assertions_in(toks, body_start, body_end):
            continue
        source_text = _norm(toks[source[0]:source[1]])
        width = source[1] - source[0]
        indexes_source = any(
            _norm(toks[k:k + width]) == source_text and k + width + 2 < body_end
            and toks[k + width].text == "[" and toks[k + width + 1].text == var
            for k in range(body_start, body_end - width)
        )
        if not indexes_source:
            found.append((tok.line, _norm(toks[i:close + 1])))
    return found


_RUNNER_NAMES = frozenset({"expect", "it", "test", "describe"})
# Modules whose exports of these names are the real runner or assertion library.
_RUNNER_MODULES = ("vitest", "@vitest/", "@jest/globals", "@playwright/test", "node:test", "bun:test", "mocha",
                   "chai", "expect", "jest", "ava", "uvu")


def _runner_module(spec: str) -> bool:
    return any(spec == module.rstrip("/") or spec.startswith(module.rstrip("/") + "/") for module in _RUNNER_MODULES)


def _required_runner(toks, k) -> bool:
    """``= require('chai')`` (optionally ``.expect``) starting at token ``k``."""
    return (k + 3 < len(toks) and toks[k].text == "=" and toks[k + 1].text == "require" and toks[k + 2].text == "("
            and toks[k + 3].kind == "str" and _runner_module(toks[k + 3].text))


def runner_bindings(toks, pairs) -> list[tuple[int, str]]:
    """(line, name) for each local binding of ``expect``, ``it``, ``test`` or ``describe``: a declaration,
    a destructured name, or an import from a module that is not a test runner. Once bound locally,
    ``expect(x).toBe(y)`` or ``it('…', fn)`` may call anything."""
    found = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        previous = toks[i - 1].text if i else ""
        if tok.kind == "name" and tok.text == "import" and previous not in {".", "?."}:
            j = i + 1
            while j < len(toks) and toks[j].kind != "str" and toks[j].text not in {"from", ";", "("}:
                j += 1
            if j + 1 < len(toks) and toks[j].text == "from" and toks[j + 1].kind == "str" \
                    and not _runner_module(toks[j + 1].text):
                for k in range(i + 1, j):
                    after = toks[k + 1].text if k + 1 < len(toks) else ""
                    if toks[k].kind == "name" and toks[k].text in _RUNNER_NAMES and after != "as":
                        found.append((toks[k].line, toks[k].text))
            i = j + 1
            continue
        if tok.kind == "name" and tok.text in {"const", "let", "var", "function", "class"} and previous not in {".", "?."} \
                and not (tok.text == "const" and previous == "as"):
            j = i + 1
            if tok.text == "function" and j < len(toks) and toks[j].text == "*":
                j += 1
            if j < len(toks) and toks[j].kind == "name" and toks[j].text in _RUNNER_NAMES:
                if not _required_runner(toks, j + 1):
                    found.append((toks[j].line, toks[j].text))
            elif j < len(toks) and toks[j].text in {"{", "["} and tok.text != "function" and j in pairs:
                close = pairs[j]
                if not _required_runner(toks, close + 1):
                    for k in range(j + 1, close):
                        if toks[k].kind == "name" and toks[k].text in _RUNNER_NAMES \
                                and toks[k + 1].text in {",", "}", "]", "="}:
                            found.append((toks[k].line, toks[k].text))
        i += 1
    return found


def helper_findings(old: str | None, new: str | None):
    """Yield (kind, line, name, count) for one JS test or test-support file:

    - ``runner_name_rebound``: ``expect``, ``it``, ``test`` or ``describe`` bound locally, new in this change;
    - ``vacuous_loop``: a ``for…in`` over an array that runs checks, new in this change;
    - ``helper_assertions_removed``: a module-level function kept by name that now holds fewer
      ``expect``/``assert`` calls. Helpers carry checks for every test that calls them, and files
      without test blocks (``tests/utils.ts``) are otherwise not compared at all."""
    if new is None:
        return
    try:
        new_toks = tokenize(new)
        new_pairs = bracket_pairs(new_toks)
        old_toks = tokenize(old) if old is not None else []
        old_pairs = bracket_pairs(old_toks) if old is not None else {}
    except (Unreadable, KeyError, IndexError, RecursionError):
        return
    try:
        old_bound = Counter(name for _, name in runner_bindings(old_toks, old_pairs))
        for line, name in runner_bindings(new_toks, new_pairs):
            if old_bound[name]:
                old_bound[name] -= 1
            else:
                yield "runner_name_rebound", line, name, None
        old_loops = Counter(header for _, header in vacuous_loops(old_toks, old_pairs))
        for line, header in vacuous_loops(new_toks, new_pairs):
            if old_loops[header]:
                old_loops[header] -= 1
            else:
                yield "vacuous_loop", line, header, None
        if old is None:
            return
        before = _top_level_functions(old_toks, old_pairs)
        after = _top_level_functions(new_toks, new_pairs)
    except (KeyError, IndexError, RecursionError):
        return
    old_counts = _checks_with_callees(old_toks, before)
    new_counts = _checks_with_callees(new_toks, after)
    for name, (line, _, _) in after.items():
        if name not in before:
            continue
        lost = old_counts[name] - new_counts[name]
        if lost > 0:
            yield "helper_assertions_removed", line, name, lost


def _checks_with_callees(toks, functions) -> dict[str, int]:
    """Checks in each module-level function, plus those in the module-level functions it calls (one
    level): a check moved into a new helper that the old one now calls is not a lost check."""
    own = {name: _assertions_in(toks, start, end) for name, (_, start, end) in functions.items()}
    total = {}
    for name, (_, start, end) in functions.items():
        called = {toks[k].text for k in range(start, end - 1)
                  if toks[k].kind == "name" and toks[k].text in functions and toks[k].text != name
                  and toks[k + 1].text == "(" and toks[k - 1].text not in {".", "?."}}
        total[name] = own[name] + sum(own[other] for other in called)
    return total
