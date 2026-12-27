"""Lexical boundaries needed by the JS/TS change map. No project code is loaded."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ._js_test_integrity import Tok, Unreadable, _regex_end, tokenize


# The common spelling lets us disambiguate <T> in a TSX function type from
# <T> with children. Unusual trivia in a closing tag is a conservative hint.
_NON_ASCII_NAME = r"[^\x00-\x7f\s\ufeff]"
_TAG_NAME = r"(?:[\w$-]|" + _NON_ASCII_NAME + r")+"
_IDENT = re.compile(_TAG_NAME)
_END_TAG = re.compile(r"<\s*/\s*(" + _TAG_NAME + r"|(?=>))")
_COMMENTED_TAG = re.compile(r"<\s*/[*/]|<\s*/\s*/[*/]")
_CHILD = re.compile(r"[^<{]+")
_TEMPLATE_TEXT = re.compile(r"[^\\$`]+")
_SPACE = re.compile(r"\s+")
_PREFIX = {"return", "yield", "await", "throw", "default", "case", "else", "do",
           "void", "typeof", "new", "delete", "in", "of", "instanceof", "extends"}
_TYPE_PREFIX = _PREFIX | {"keyof", "readonly", "infer"}
_VALUE_PREFIX = _PREFIX | {"async", "function", "class"}


def _trivia(s, i):
    while i < len(s):
        if space := _SPACE.match(s, i):
            i = space.end()
        elif s.startswith("/*", i):
            end = s.find("*/", i + 2)
            if end < 0:
                raise Unreadable("unterminated JSX comment")
            i = end + 2
        elif s.startswith("//", i):
            end = s.find("\n", i + 2)
            i = len(s) if end < 0 else end + 1
        else:
            break
    return i


@dataclass
class _Element:
    name: str
    start: int
    opaque: bool = False
    parens: int = 0
    generic_default: bool = False


@dataclass
class _Expression:
    start: int
    closing: list[str] = field(default_factory=list)
    opaque: bool = False


class _Regions:
    """Switch lexical goals at JSX and template boundaries before tokenizing JS.

    Element headers and children contribute one opaque value. Parentheses around
    the braced code keep its commas out of the enclosing JS expression.
    """
    spacing = (" \t\r\f\v\ufeff\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
               "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000")

    def __init__(self, source, jsx):
        self.jsx = jsx
        self.active = "/" in source or "`" in source or jsx and "<" in source
        self.identifier = _ESCAPED_NAME if not source.isascii() or r"\u" in source else None
        self.frames = []
        self.open_names = {}
        self.control_parens = []
        self.control_close = None
        self.last_close = {m[1]: m.start() for m in _END_TAG.finditer(source)} if jsx else {}
        self.commented_tag = jsx and bool(_COMMENTED_TAG.search(source))

    def _opening(self, s, i, toks, line, in_code):
        name_at = _trivia(s, i + 1)
        name = _IDENT.match(s, name_at)
        end = name.end() if name else name_at
        tag = name[0] if name else ""
        generic_default = False
        if not tag and s[end:end + 1] != ">":
            return i
        if in_code:
            last = toks[-1] if toks else None
            if last and last.line == line and last.kind != "punct" and last.text not in _PREFIX:
                return i  # a value followed by a comparison or TS type arguments
            next_at = _trivia(s, end)
            c = s[next_at:next_at + 1]
            paired = self.commented_tag or self.last_close.get(tag, -1) > i
            keyword_at = next_at
            if tag == "const" and (param := _IDENT.match(s, next_at)):
                after = _trivia(s, param.end())
                keyword_at = after
                if s[after:after + 1] == ",":
                    return i  # <const T,> cannot open an element
                if not paired and s[after:after + 1] == "=":
                    default = _trivia(s, after + 1)
                    if s[default:default + 1] not in {"'", '"', "{", "<"}:
                        return i  # a bare default type cannot be a JSX attribute value
                    generic_default = True  # wait for the parameter list and arrow
            if c not in {"/", "{", ">", ".", ":", "<"} and not _IDENT.match(s, next_at):
                return i  # in particular, <T,> and <T = U>
            if c == ">" and len(toks) >= 3 and (
                last.text == "=" and toks[-3].text == "type"
                or last.text == ":" and toks[-3].text in {"var", "let", "const"}
            ):
                return i  # a generic function type in a type alias or annotation
            if not paired:
                keyword = _IDENT.match(s, keyword_at)
                if keyword and keyword[0] == "extends":
                    constraint = _trivia(s, keyword.end())
                    if s[constraint:constraint + 1] not in {"=", "/", ">"}:
                        return i
                if c == ">" and last and last is not self.control_close and (
                    last.text in {")", "]", "}", "++", "--"} or last.kind != "punct" and last.text not in _PREFIX
                ):
                    return i
                if tag and c == ">" and last and (
                    last.text in {":", "(", "[", "<", ",", "|", "&", "=>"}
                    or last.text == "=" and len(toks) >= 2 and toks[-2].text in {">", ">>", ">>>"}
                ):
                    params = _trivia(s, next_at + 1)
                    if s[params:params + 1] == "(":
                        # An unpaired <T>(...) can introduce a function type.
                        # Keep the group opaque until its following arrow is known.
                        self.frames.append(("signature", _Element(tag, len(toks), parens=1)))
                        toks.extend((Tok("jsx", "", line), Tok("punct", "(", line)))
                        return params + 1
        self.open_names[tag] = self.open_names.get(tag, 0) + 1
        self.frames.append(("tag", _Element(tag, len(toks), generic_default=generic_default)))
        toks.extend((Tok("jsx", "", line), Tok("punct", "(", line)))
        return end

    @staticmethod
    def decode_name(word):
        def character(match):
            value = int(match[0][2:].strip("{}"), 16)
            if value > 0x10FFFF:
                raise Unreadable("invalid identifier escape")
            return chr(value)
        return _UNICODE_ESCAPE.sub(character, word)

    def _pop_element(self, element):
        self.open_names[element.name] -= 1
        self.frames.pop()

    def _closing(self, s, slash, toks):
        start = _trivia(s, slash + 1)
        name = _IDENT.match(s, start)
        tag = name[0] if name else ""
        end = name.end() if name else start
        element = self.frames[-1][1]
        if tag != element.name:
            element.opaque = True
            if not self.open_names.get(tag):
                # Stay inside this element. Text after the stray close is still text.
                close = s.find(">", end)
                return len(s) if close < 0 else close + 1
            while self.frames:
                mode, element = self.frames[-1]
                if mode in {"tag", "text"}:
                    if element.name == tag:
                        break
                    self._pop_element(element)
                else:
                    self.frames.pop()
            element.opaque = True
        if element.opaque:
            del toks[element.start + 2:]  # keep just the opaque value and its opening bracket
        self.frames[-1] = ("end", element)
        return end

    def read(self, s, i, toks, line):
        mode, value = self.frames[-1] if self.frames else ("code", None)
        c = s[i]
        if mode == "signature":
            if c == "(":
                value.parens += 1
            elif c == ")":
                value.parens -= 1
                if not value.parens:
                    if s.startswith("=>", _trivia(s, i + 1)):
                        if value.generic_default:
                            # The default was lexically valid JSX too. Only the
                            # confirmed generic boundary and parameters matter.
                            at = toks[value.start].line
                            toks[value.start:value.start + 2] = [Tok("punct", "<", at), Tok("punct", ">", at)]
                        else:
                            del toks[value.start + 2:]
                        self.frames.pop()
                        toks.append(Tok("punct", ")", line))
                    else:
                        del toks[value.start + 2:]
                        self.frames[-1] = ("text", value)
                        self.open_names[value.name] = self.open_names.get(value.name, 0) + 1
                    return i + 1
            if c != "`":
                return i
        if mode == "template":
            if c == "\\":
                return min(i + 2, len(s))
            if c == "`":
                # Only the literal itself survives. Neither its prose nor code
                # from an uncertain substitution can supply a call witness.
                self.frames.pop()
                del toks[value + 1:]
                return i + 1
            if s.startswith("${", i):
                self.frames.append(("js", _Expression(len(toks))))
                toks.append(Tok("punct", "{", line))
                return i + 2
            chunk = _TEMPLATE_TEXT.match(s, i)
            return chunk.end() if chunk else i + 1
        if mode == "js":
            if c == "{":
                self.frames.append(("js", _Expression(len(toks))))
            elif c == "}":
                if value.opaque or value.closing:
                    del toks[value.start + 1:]
                self.frames.pop()
            elif c in "([":
                value.closing.append(")" if c == "(" else "]")
            elif c in ")]" and (not value.closing or value.closing.pop() != c):
                value.opaque = True
            mode = "code"
        if mode in {"code", "types", "signature"} and c == "`":
            self.frames.append(("template", len(toks)))
            toks.append(Tok("tmpl", "", line))
            return i + 1
        if mode == "code":
            if c == "(":
                self.control_parens.append(bool(toks and toks[-1].kind == "name"
                                                and toks[-1].text in {"if", "while", "for", "with"}
                                                and (len(toks) < 2 or toks[-2].text not in {".", "?."})))
            elif c == ")" and self.control_parens and self.control_parens.pop():
                self.control_close = Tok("punct", ")", line)
                toks.append(self.control_close)
                return i + 1
            elif (c == "/" and toks and toks[-1] is self.control_close
                  and not s.startswith(("//", "/*"), i)):
                end = _regex_end(s, i)
                if end is not None:
                    toks.append(Tok("regex", s[i:end], line))
                    return end
            return self._opening(s, i, toks, line, True) if self.jsx and c == "<" else i

        if mode == "text":
            if chunk := _CHILD.match(s, i):
                return chunk.end()
            if c == "<":
                slash = _trivia(s, i + 1)
                if s[slash:slash + 1] == "/":
                    return self._closing(s, slash, toks)
                return max(i + 1, self._opening(s, i, toks, line, False))
        else:
            end = _trivia(s, i)
            if end > i:
                return end
            if c in "'\"":
                end = s.find(c, i + 1)
                if end < 0:
                    return len(s)  # the incomplete element owns the remaining text
                return end + 1

        if mode == "types":
            if c == "<":
                self.frames.append(("types", None))
            elif c == ">" and s[i - 1] != "=":
                self.frames.pop()
        elif c == "{" and mode != "end":
            self.frames.append(("js", _Expression(len(toks))))
            toks.append(Tok("punct", "{", line))
        elif mode == "tag" and c == "=":
            # A JSX element is itself a legal attribute value.
            start = _trivia(s, i + 1)
            if s[start:start + 1] == "<":
                return self._opening(s, start, toks, line + s.count("\n", i, start), False)
        elif mode == "tag" and c == "<":
            self.frames.append(("types", None))
        elif mode == "tag" and c == "/":
            self.frames[-1] = ("end", value)
        elif mode != "text" and c == ">":
            if mode == "end":
                self._pop_element(value)
                toks.append(Tok("punct", ")", line))
            else:
                if value.generic_default:
                    params = _trivia(s, i + 1)
                    if s[params:params + 1] == "(":
                        self.open_names[value.name] -= 1
                        value.parens = 1
                        self.frames[-1] = ("signature", value)
                        del toks[value.start + 2:]
                        toks.append(Tok("punct", "(", line + s.count("\n", i, params)))
                        return params + 1
                self.frames[-1] = ("text", value)
        chunk = _IDENT.match(s, i)
        return chunk.end() if chunk else i + 1


# An escaped identifier in a binding pattern can denote the very name whose
# removal is being checked. Decode identifiers in code, never strings or JSX.
_ESCAPE = r"\\u(?:[a-fA-F0-9]{4}|\{[a-fA-F0-9]{1,6}\})"
_NAME_CHAR = _NON_ASCII_NAME + "|" + _ESCAPE
_ESCAPED_NAME = re.compile(r"(?:[A-Za-z_$]|" + _NAME_CHAR + r")(?:[A-Za-z0-9_$]|" + _NAME_CHAR + r")*")
_UNICODE_ESCAPE = re.compile(_ESCAPE)


def review_tokens(text, jsx):
    regions = _Regions(text, jsx)
    toks = tokenize(text, review=regions)
    if regions.frames:
        if regions.frames[0][0] == "template":
            raise Unreadable("unterminated template literal")
        # Without a closing boundary the suffix may contain arbitrary code.
        # Keep complete statements before it available to the caller search.
        start = regions.frames[0][1].start
        toks[start:] = [Tok("incomplete", "", toks[start].line)]
    return toks


class Declarations:
    """Boundaries of bindings, annotations and initializers in a variable statement."""
    def __init__(self, toks, pairs):
        self.toks, self.pairs = toks, pairs
        self.angles = {}
        self.defaults = set()
        self.crosses_line_break = set()
        last_break = -1
        angles, outer = [], []
        for i, tok in enumerate(toks):
            if i and (self.may_start_statement(i) or
                      tok.line != toks[i - 1].line and toks[i - 1].kind == "name"
                      and tok.text in {"+", "-", "/", "("}):
                last_break = i
            if tok.kind != "punct":
                if tok.kind == "name" and tok.text == "export" and self.at(i - 1) not in {".", "?."}:
                    angles.clear()
                continue
            if i in pairs:
                outer.append(angles)
                angles = []
            elif tok.text in {")", "]", "}"}:
                angles = outer.pop()
            elif tok.text == "<":
                angles.append(i)
            elif tok.text in {">", ">>", ">>>", ">=", ">>="}:
                for _ in range(min(len(angles), tok.text.count(">"))):
                    opening = angles.pop()
                    self.angles[opening] = i
                    if last_break > opening:
                        self.crosses_line_break.add(opening)
                if angles and tok.text.endswith("="):
                    self.defaults.add(angles[-1])
            elif tok.text == "=" and angles:
                self.defaults.add(angles[-1])
            elif tok.text == ";":
                angles.clear()

    def at(self, i):
        if 0 <= i < len(self.toks) and self.toks[i].kind in {"name", "punct"}:
            return self.toks[i].text
        return ""

    def may_start_statement(self, i):
        tok, prev = self.toks[i], self.toks[i - 1]
        if tok.line == prev.line:
            return False
        if tok.kind == "punct" and tok.text not in {"{", "!", "~", "++", "--", "@"}:
            return False
        return (prev.kind != "punct" or prev.text in {")", "]", "}", ">", "!", "++", "--"}) and (
            self.at(i) not in {"as", "satisfies", "in", "instanceof", "extends"} and
            self.at(i - 1) not in _TYPE_PREFIX
        )

    def separator(self, i, end, *, annotation=False, possible=None):
        """Find a top-level comma, skipping nested bindings, types and expressions."""
        certain = True
        while i < end:
            word = self.at(i)
            if word in {",", ";"} or annotation and word == "=":
                break
            if self.at(i - 1) not in {".", "?."}:
                if word == "export" or word == "import" and self.at(i + 1) not in {"(", "."}:
                    break
            if (self.may_start_statement(i) or annotation and i and self.toks[i].line != self.toks[i - 1].line
                    and word in {"(", "+", "-", "/"}):
                certain = False
            if i in self.angles:
                prev = self.toks[i - 1]
                previous = self.at(i - 1)
                prefix = (prev.kind == "punct" and previous not in {")", "]", "}", "++", "--"}
                          or previous in _VALUE_PREFIX and self.at(i - 2) not in {".", "?."}
                          or self.at(i - 2) in {"function", "class"}
                          or self.at(i - 2) == "*" and self.at(i - 3) == "function")
                if annotation or prefix or i not in self.defaults:
                    close = self.angles[i]
                    ambiguous_prefix = previous in {"!", ">", ">>", ">>>", "async", "of", "await", "yield"}
                    if previous == "async" and self.at(close + 1) == "(" and self.at(self.pairs[close + 1] + 1) == "=>":
                        ambiguous_prefix = False  # a relational expression cannot be an arrow head
                    if not annotation and (
                        not prefix and i in self.crosses_line_break or ambiguous_prefix and i in self.defaults
                    ):
                        # Both a comparison and a type argument list are possible.
                        # Keep possible bindings out of removal evidence in either tree.
                        if possible is not None:
                            possible.extend(t.text for t in self.toks[i:close] if t.kind == "name")
                        certain = False
                    i = close
                    if annotation and self.at(i).endswith("="):
                        break
            i = self.pairs.get(i, i) + 1
        return i, certain

    def type_body(self, i):
        """Opening brace of an interface or an object type alias at this position."""
        if self.at(i) not in {"interface", "type"} or i + 1 >= len(self.toks) or self.toks[i + 1].kind != "name":
            return None
        k = i + 2
        if k in self.angles:
            k = self.angles[k] + 1
        if self.at(i) == "type":
            if self.at(k) != "=":
                return None
            k += 1
        elif self.at(k) == "extends":
            k += 1
            while k < len(self.toks) and self.toks[k].kind == "name":
                k += 1
                if k in self.angles:
                    k = self.angles[k] + 1
                if self.at(k) not in {".", ","}:
                    break
                k += 1
        return k if self.at(k) == "{" else None

    def binding_end(self, after, end):
        if self.at(after) in {"?", "!"}:
            after += 1
        if self.at(after) == ":":
            return self.separator(after + 1, end, annotation=True)
        return after, True

    def _binding(self, start):
        """Enumerate only binding positions, iteratively even inside deeply nested patterns."""
        names, possible = [], []
        pending = [start]
        while pending:
            i = pending.pop()
            if i >= len(self.toks):
                continue
            if self.toks[i].kind == "name":
                names.append(self.at(i))
                continue
            if self.at(i) not in {"{", "["}:
                continue
            obj = self.at(i) == "{"
            end = self.pairs[i]
            i += 1
            while i < end:
                if self.at(i) == ",":
                    i += 1
                    continue
                key = i
                if self.at(i) == "...":
                    i += 1
                elif obj:
                    after = self.pairs.get(i, i) + 1
                    if self.at(after) == ":":
                        i = after + 1
                binding = i
                i = self.pairs.get(i, i) + 1
                if self.at(i) not in {",", "="} and i < end:
                    # Unknown member syntax can bind one of its identifiers.
                    stop, _ = self.separator(i, end)
                    possible.extend(t.text for t in self.toks[key:stop] if t.kind == "name")
                    i = stop
                else:
                    pending.append(binding)
                if self.at(i) == "=":
                    i, _ = self.separator(i + 1, end, possible=possible)
                i += 1
        return names, possible

    def variables(self, start):
        """Yield (name, initializer position or None, certain binding)."""
        i, certain = start, True
        while i < len(self.toks):
            names, possible = self._binding(i)
            after = self.pairs.get(i, i) + 1
            start_value, continued = self.binding_end(after, len(self.toks))
            init = None
            stop, same_statement = start_value, True
            if self.at(start_value) in {"=", ">=", ">>="}:
                if start_value == after and self.toks[i].kind == "name":
                    init = start_value + 1
                stop, same_statement = self.separator(start_value + 1, len(self.toks), possible=possible)
            for name in names:
                yield name, init, certain
            for name in possible:
                yield name, None, False
            if self.at(stop) != ",":
                return
            certain &= same_statement and continued
            i = stop + 1
