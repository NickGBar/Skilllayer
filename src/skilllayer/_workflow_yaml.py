"""Read the static YAML subset used by CI verification checks."""
from __future__ import annotations

import re

_KEY = re.compile(r"""(?:[\w.-]+|'[^']+'|"[^"]+"):(?:\s+|$)""")
_PART = re.compile(r"""'(?:[^']|'')*'|"(?:[^"\\]|\\.)*"|[^'"]+""")


def _uncomment(text: str) -> str:
    end = 0
    for match in _PART.finditer(text):
        if match.start() != end:
            raise ValueError("unclosed YAML quote")
        part = match[0]
        if not part.startswith(("'", '"')):
            comment = re.search(r"(?:^|\s)#", part)
            if comment and (comment.start() or not end or text[end - 1].isspace()):
                return text[:end + comment.start()].rstrip()
        end = match.end()
    if end != len(text):
        raise ValueError("unclosed YAML quote")
    return text.rstrip()


def _flow_parts(text: str) -> list[str]:
    parts, start, depth = [], 0, 0
    for match in _PART.finditer(text):
        if match[0].startswith(("'", '"')):
            continue
        for index, char in enumerate(match[0], match.start()):
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            elif char == "," and not depth:
                parts.append(text[start:index].strip())
                start = index + 1
    if depth:
        raise ValueError("unbalanced flow collection")
    if text[start:].strip():
        parts.append(text[start:].strip())
    return parts


def _entry(text: str) -> tuple[str, str]:
    match = _KEY.match(text)
    if not match:
        raise ValueError("unsupported YAML mapping key")
    return match[0].strip().removesuffix(":").strip("'\""), text[match.end():]


def _scalar(text: str):
    if not text or text in {"null", "~"}:
        return None
    if text.startswith(("!", "&", "*")):
        raise ValueError("unsupported YAML tag or alias")
    if text.startswith("[") and text.endswith("]"):
        return [_scalar(value) for value in _flow_parts(text[1:-1])]
    if text.startswith("{") and text.endswith("}"):
        result = {}
        for entry in _flow_parts(text[1:-1]):
            key, value = _entry(entry)
            if key in result:
                raise ValueError("duplicate YAML key")
            result[key] = _scalar(value)
        return result
    if text.startswith(("[", "{")):
        raise ValueError("unsupported YAML flow collection")
    if text.startswith(("'", '"')) and text.endswith(text[0]):
        return text[1:-1].replace("''", "'") if text[0] == "'" else text[1:-1]
    return text


def loads(text: str) -> dict:
    """Parse block mappings/sequences, single-line flow collections and scripts."""
    raw = text.splitlines()
    lines = []
    index = 0
    while index < len(raw):
        line = raw[index]
        index += 1
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "---" and not lines:
            continue
        indent = len(line) - len(stripped)
        if "\t" in line[:indent]:
            raise ValueError("tab YAML indentation")
        # Treat block scripts as opaque strings, including shell quotes and hashes.
        match = re.fullmatch(r"(.*?)\s+([|>])[-+]?\s*(?:#.*)?", stripped)
        block = None
        if match:
            body = []
            # The mapping in "- run: |" starts two columns after the dash.
            header_indent = indent + (len(stripped) - len(stripped[1:].lstrip())
                                      if stripped.startswith("- ") else 0)
            while index < len(raw):
                next_line = raw[index]
                if next_line.strip() and len(next_line) - len(next_line.lstrip()) <= header_indent:
                    break
                body.append(next_line.strip())
                index += 1
            block = ("\n" if match[2] == "|" else " ").join(body)
            stripped = match[1]
        else:
            stripped = _uncomment(stripped)
        lines.append((indent, stripped, block))

    def read(index: int, indent: int):
        _, first, _ = lines[index]
        sequence = first == "-" or first.startswith("- ")
        values = [] if sequence else {}
        while index < len(lines) and lines[index][0] == indent:
            _, token, block = lines[index]
            item = token == "-" or token.startswith("- ")
            if item != sequence:
                break
            if sequence:
                rest = token[1:].lstrip()
                if _KEY.match(rest):
                    offset = len(token) - len(rest)
                    lines[index] = (indent + offset, rest, block)
                    value, index = read(index, indent + offset)
                    values.append(value)
                    continue
                key = None
            else:
                key, rest = _entry(token)
                if key in values:
                    raise ValueError("duplicate YAML key")
            index += 1
            if block is not None:
                value = block
            elif rest:
                value = _scalar(rest)
            elif index < len(lines) and (
                lines[index][0] > indent
                or (not sequence and lines[index][0] == indent and lines[index][1].startswith("- "))
            ):
                value, index = read(index, lines[index][0])
            else:
                value = None
            if sequence:
                values.append(value)
            else:
                values[key] = value
        return values, index

    if not lines:
        return {}
    result, end = read(0, lines[0][0])
    if end != len(lines) or not isinstance(result, dict):
        raise ValueError("unsupported YAML document")
    return result
