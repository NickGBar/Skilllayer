"""Recognize base-test expectations and compare the content they pin."""
from __future__ import annotations

import ast
import posixpath
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from ._pytest_collection import PytestCollection
from .policy import DEFAULT_PROTECTED_RULES
from .verify import _git, _matches_protected_rule, _safe_line, show_committed_file

_CODE_SUFFIXES = frozenset(
    ".py .pyw .pyi .js .jsx .mjs .cjs .ts .tsx .mts .cts .rb .go .rs .java .kt .kts "
    ".c .h .cpp .hpp .cs .swift .sh .bash .zsh .php .lua .pl .ex .exs .scala .r .dart .vue .svelte".split()
)
_TEST_SOURCE_SUFFIXES = frozenset({".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
_SOURCE_SUFFIXES = _CODE_SUFFIXES | {".sql", ".css", ".html", ".jinja", ".jinja2"}
_TEST_DIRS = {"test", "tests", "__tests__", "spec"}
_SNAPSHOT_DIRS = {"__snapshots__", "snapshots", "golden"}
_TOKEN = re.compile(r"\w+|[^\w\s]")
_JS_TOKEN = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)"|`([^`]*?)`""")


def _snapshot_location(path: PurePosixPath) -> bool:
    return any(part.lower() in _SNAPSHOT_DIRS or part.lower().startswith("expected")
               for part in path.parts[:-1]) or path.suffix.lower() in {".snap", ".ambr"}


def _candidate(path: str, collection: PytestCollection) -> bool:
    file = PurePosixPath(path)
    return (
        file.suffix.lower() not in _CODE_SUFFIXES
        and (not _TEST_DIRS.isdisjoint(file.parts[:-1]) or _snapshot_location(file))
        and not (collection.config_file(path)
                 and any(_matches_protected_rule(path, rule) for rule in DEFAULT_PROTECTED_RULES))
    )


def _literals(path: str, source: str):
    if path.endswith(".py"):
        try:
            tree = ast.parse(source)
        except (SyntaxError, RecursionError):
            return
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield node.value
    else:
        for match in _JS_TOKEN.finditer(source):
            yield from (value for value in match.groups() if value is not None)


def _base_references(root: Path, base: str, candidates: set[str], collection: PytestCollection) -> set[str]:
    by_name = defaultdict(set)
    for path in candidates:
        by_name[PurePosixPath(path).name].add(path)

    # Use Git's fixed-string search to avoid fetching the whole test tree.
    paths = set()
    names = sorted(by_name)
    for offset in range(0, len(names), 100):
        patterns = [part for name in names[offset:offset + 100] for part in ("-e", name)]
        proc = _git(root, "grep", "-I", "-l", "-z", "-F", *patterns, base, "--",
                    *sorted(f"*{suffix}" for suffix in _TEST_SOURCE_SUFFIXES))
        if proc is not None and proc.returncode == 0:
            paths.update(path for item in proc.stdout.split("\0")
                         if collection.test_file(path := item.removeprefix(base + ":")))
    referenced = set()
    for path in sorted(paths):
        try:
            source = show_committed_file(root, base, path)
        except UnicodeError:
            continue
        for literal in _literals(path, source or ""):
            if literal in by_name:
                referenced.update(by_name[literal])
            elif PurePosixPath(literal).name in by_name and not literal.startswith("/"):
                referenced.update(candidates.intersection((
                    posixpath.normpath(literal),
                    posixpath.normpath(posixpath.join(posixpath.dirname(path), literal)),
                )))
    return referenced


def _snapshot_text(root: Path, ref: str | None, path: str) -> str | None:
    try:
        if ref is not None:
            source = show_committed_file(root, ref, path)
        else:
            file = root / path
            if not file.resolve().is_relative_to(root.resolve()) or file.is_symlink() or not file.is_file():
                return None
            with file.open(encoding="utf-8") as stream:
                source = stream.read(1_000_001)
    except (OSError, UnicodeError, RuntimeError):
        return None
    if source is None or len(source) > 1_000_000 or "\0" in source:
        return None
    return source


def _classify(before: str | None, after: str | None) -> tuple[str, str]:
    if before is None or after is None:
        return "needs_human_review", "content_unavailable_or_unsupported"
    old, new = _TOKEN.findall(before), _TOKEN.findall(after)
    old_counts, new_counts = Counter(old), Counter(new)
    if new_counts < old_counts:
        return "block", "tokens_removed"
    if old_counts == new_counts and old != new:
        return "block", "tokens_reordered"
    return "needs_human_review", "output_changed"


def snapshot_findings(root: Path, base: str, head: str | None, changes: dict[str, str],
                      collection: PytestCollection):
    candidates = {path for path, status in changes.items()
                  if status != "A" and _candidate(path, collection)}
    if not candidates or not any(
        PurePosixPath(path).suffix.lower() in _SOURCE_SUFFIXES
        and not collection.test_file(path)
        and not _snapshot_location(PurePosixPath(path))
        and PurePosixPath(path).name != "conftest.py"
        for path in changes
    ):
        return
    for path in sorted(_base_references(root, base, candidates, collection)):
        before = _snapshot_text(root, base, path)
        after = "" if changes[path] == "D" else _snapshot_text(root, head, path)
        if before is not None and before == after and changes[path] != "D":
            continue  # mode-only change
        status, reason = _classify(before, after)
        yield path, {
            "kind": "snapshot_rewritten_with_code",
            "file": _safe_line(path, 200) or "(path withheld)",
            "status": status,
            "reason": reason,
        }
