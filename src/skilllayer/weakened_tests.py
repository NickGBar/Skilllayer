"""Detect test removals and weaker assertions without running repository code.

The gate compares Python source at the two revisions. Diff lines provide report
counts, runner configuration checks, and a fallback for unsupported syntax.
"""
from __future__ import annotations

import ast
import re
import tokenize
from collections import Counter, defaultdict
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

from . import _js_test_integrity as js
from ._pytest_collection import PytestCollection, pytest_collection
from ._python_test_integrity import OldLine, compare_module_controls, compare_tests, fixture_import, movable_fixture, names_a_file
from ._snapshot_integrity import snapshot_findings
from .policy import DEFAULT_PROTECTED_GROUPS
from .verify import _git, _is_internal, _matches_protected_rule, _safe_line, show_committed_file

_MAX_DIFF_CHARS = 5_000_000

# What counts, per kind of line, in test files. Python and JavaScript/TypeScript test idioms.
_TEST_FUNC = re.compile(r"^\s*(?:async\s+)?def\s+test\w*\s*\(|^\s*(?:it|test)\s*\(\s*['\"`]")
_ASSERTION = re.compile(
    r"^\s*assert\b|\bself\.assert[A-Z]\w*\s*\(|\bpytest\.raises\s*\(|\bexpect\s*\(|\bassert\.\w+\s*\("
)
_SKIP = re.compile(
    r"@pytest\.mark\.(?:skip|skipif|xfail)\b|@unittest\.(?:skip|skipIf|skipUnless|expectedFailure)\b"
    r"|\bpytest\.(?:skip|xfail)\s*\(|\bself\.skipTest\s*\("
    r"|\b(?:it|test|describe)\.(?:skip|todo)\s*\(|\bx(?:it|test|describe)\s*\("
)
_TAUTOLOGY = re.compile(
    r"^\s*assert\s+(?:True|1|not\s+False)\s*(?:#.*)?$"
    r"|\bself\.assertTrue\s*\(\s*(?:True|1)\s*\)"
    r"|\bexpect\s*\(\s*(?:true|1)\s*\)\s*\.\s*(?:toBe|toEqual|toBeTruthy)\s*\(\s*(?:true|1)?\s*\)"
)

# Runner and coverage configuration: where a threshold or a deselection weakens the suite
# without touching a test file.
_CONFIG_RULES = (*DEFAULT_PROTECTED_GROUPS["test_config"], *DEFAULT_PROTECTED_GROUPS["ci"],
                 *DEFAULT_PROTECTED_GROUPS["coverage"])
_THRESHOLD = re.compile(
    r"(fail[_-]under|cov-fail-under|coverageThreshold|branches|lines|functions|statements)"
    r"[\"']?\s*[:=]?\s*[\"']?(\d+(?:\.\d+)?)",
    re.I,
)
_DESELECT = re.compile(
    r"--deselect\b|--ignore(?:-glob)?[= ]|(?:^|\s)-k\s+['\"]?not\b|--testPathIgnorePatterns\b|\bcollect_ignore(?:_glob)?\b"
)


# English labels for each finding kind (the gate adds its own Russian ones).
LABELS = {
    "skip_added": "skip/xfail added",
    "tautological_assertion": "assertion that cannot fail",
    "tests_deselected": "tests deselected in configuration",
    "threshold_lowered": "threshold lowered",
    "tests_removed": "test removed",
    "parameter_expectation_changed": "parameter case expectation changed",
    "test_removed_with_feature": "test removed with feature",
    "test_removed_code_unchanged": "test removed (no change seen in the code it uses directly)",
    "test_removed_code_unknown": "test removed (whether the code it checked changed is not known)",
    "test_rewritten_with_code": "test removed, its code changed and a new test checks it again",
    "assertions_rewritten_with_code": "checks removed, their code changed and the same call is checked again",
    "assertion_weakened": "assertion weakened",
    "exception_swallowed_in_test": "exception swallowed in test",
    "assertions_removed": "old assertions removed or replaced",
    "assertions_moved": "checks moved to another test",
    "helper_assertions_removed": "assertion helper lost checks",
    "vacuous_loop": "for…in over an array: the checks in the loop compare nothing",
    "runner_name_rebound": "test runner name rebound in test file",
    "assertion_rewritten": "assertion rewritten",
    "parameter_ids_rewritten": "parameter IDs rewritten",
    "test_scope_rewritten": "test scope rewritten",
    "skip_reason_rewritten": "skip reason rewritten",
    "skip_condition_rewritten": "skip condition rewritten (same reason)",
    "test_focused": "test focused with .only (the rest of the suite stops running)",
    "new_test_with_skip": "new test has a skip or xfail",
    "application_exception_handler_changed": "exception handler changed in code exercised by test",
    "test_file_deleted": "test file deleted",
    "snapshot_rewritten_with_code": "snapshot rewritten with code",
    "needs_human_review": "needs human review",
    "before": "; line {old} is before the change",
    "compare": "; line {old} is before the change, the new checks start at line {new}",
    "tokens_removed": "expected output lost tokens",
    "tokens_reordered": "expected output reordered tokens",
    "output_changed": "expected output changed",
    "content_unavailable_or_unsupported": "snapshot content could not be compared",
}


def labelled(item: dict[str, Any], labels: dict[str, str], by: str = " by {n}") -> str:
    """A finding's label with its count: "assertion weakened by 2", "old assertions removed or replaced: 2"."""
    label, count = labels.get(item["kind"], item["kind"]), item.get("count")
    if not isinstance(count, int):
        return label
    return f"{label}: {count}" if item["kind"] == "assertions_removed" else label + labels.get("_by", by).format(n=count)


def lines_to_compare(item: dict[str, Any], labels: dict[str, str]) -> str:
    """A note when the line number is not of the file as it is now."""
    if item.get("new_line"):
        return labels["compare"].format(old=item["line"], new=item["new_line"])
    return labels["before"].format(old=item["line"]) if item.get("line_before_change") else ""


def describe(item: dict[str, Any]) -> str:
    """One finding as a line: what, by how much, where."""
    where = item["file"] + (f":{item['line']}" if item.get("line") else "")
    detail = f" ({item['detail']})" if item.get("detail") else ""
    if item.get("status") == "needs_human_review":
        detail = f" ({LABELS['needs_human_review']}{', ' + item['detail'] if item.get('detail') else ''})"
    if item["kind"] == "snapshot_rewritten_with_code":
        reason = LABELS[item["reason"]]
        detail = f" ({reason})"
        if item["status"] == "needs_human_review":
            detail = f" ({reason}, needs human review)"
    return f"{labelled(item, LABELS)} — {where}{detail}{lines_to_compare(item, LABELS)}"


def is_weakening(item: dict[str, Any]) -> bool:
    return item["kind"] != "test_removed_with_feature" and item.get("status") != "needs_human_review"


def _diff(root, base: str, head: str | None) -> str | None:
    """``base..head``, or ``base`` against the working tree when ``head`` is None."""
    refs = [base] if head is None else [base, head]
    proc = _git(root, "-c", "core.quotepath=false", "diff", "-U0", "--no-color", "--no-renames", "--no-ext-diff",
                *refs, timeout=120, errors="replace")
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout


def _iter_changes(diff: str):
    """(path, sign, line_no, text) for every added ('+') or removed ('-') line."""
    current: str | None = None
    in_header = False
    old_no = new_no = 0
    hunk = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current, in_header = None, True
            continue
        match = hunk.match(line)
        if match:
            old_no, new_no, in_header = int(match.group(1)), int(match.group(2)), False
            continue
        if in_header:
            if line.startswith("+++ "):
                target = line[4:].strip().strip('"')
                current = target[2:] if target.startswith("b/") else current
            elif line.startswith("--- "):
                source = line[4:].strip().strip('"')
                current = source[2:] if source.startswith("a/") else None
            continue
        if current is None:
            continue
        if line.startswith("+"):
            yield current, "+", new_no, line[1:]
            new_no += 1
        elif line.startswith("-"):
            yield current, "-", old_no, line[1:]
            old_no += 1


def _finding(kind: str, path: str, line: int | None = None, detail: str | None = None,
             count: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"kind": kind, "file": _safe_line(path, 200) or "(path withheld)"}
    if line is not None:
        item["line"] = line
        if isinstance(line, OldLine):
            item["line_before_change"] = True
    if detail:
        item["detail"] = _safe_line(detail, 160) or "(withheld)"
    if count:
        item["count"] = count
    return item


_DECLARATION = re.compile(
    r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(|^\s*(?:it|test)\s*\(\s*(['\"`])(.*?)\2"
)


def _line_key(line: str) -> str:
    try:
        return ast.dump(ast.parse(line.strip().removeprefix("@")))
    except SyntaxError:
        return line.strip()


def _diff_findings(changes, deleted_paths, covered, test_file):
    """Compare changed declarations when only a patch or non-Python source is available."""
    blocks = defaultdict(list)
    current = {}
    assertions = defaultdict(list)
    for path, sign, line, source in changes:
        if not test_file(path) or path in covered:
            continue
        scope = path, sign
        match = _DECLARATION.search(source)
        if match:
            name = match[1] or match[3]
            current[scope] = name, line, []
            blocks[path, name, sign].append(current[scope])
        elif scope in current:
            current[scope][2].append(_line_key(source))
        if _ASSERTION.search(source):
            assertions[path, sign].append((line, _line_key(source), current.get(scope)))

    added = Counter()
    removed = []
    for (path, name, sign), items in blocks.items():
        unmatched = items[len(blocks.get((path, name, "+" if sign == "-" else "-"), [])):]
        for block in unmatched:
            fingerprint = tuple(part for part in block[2] if part)
            if sign == "+" and fingerprint:
                added[fingerprint] += 1
            elif sign == "-":
                removed.append((path, block, fingerprint))
    surviving_deletions = set()
    for path, (name, line, _), fingerprint in removed:
        if added[fingerprint]:
            added[fingerprint] -= 1
        else:
            yield _finding("tests_removed", path, OldLine(line), name)
            surviving_deletions.add(path)
    for path in deleted_paths or []:
        if path in surviving_deletions:
            yield _finding("test_file_deleted", path)
    for path, sign in assertions:
        if sign != "-":
            continue
        kept = Counter((source, block[0] if block else None) for _, source, block in assertions.get((path, "+"), []))
        for line, source, block in assertions[path, sign]:
            if block and (path, block[0], "+") not in blocks:
                continue
            key = source, block[0] if block else None
            if kept[key]:
                kept[key] -= 1
            else:
                yield _finding("assertions_removed", path, OldLine(line))


def analyze_diff(diff: str, *, deleted_paths: list[str] | None = None) -> dict[str, Any]:
    """Inspect a patch. Python skip and deselection checks need complete source."""
    result = _analyze_diff(diff, deleted_paths=deleted_paths)
    result["findings"] = result["findings"][:50]
    return result


def _analyze_diff(diff, *, deleted_paths=None, covered=frozenset(), data_paths=frozenset(),
                  collection=PytestCollection(), patch_config=True):
    counts = {"test_functions": [0, 0], "assertions": [0, 0], "skips": [0, 0]}  # [added, removed]
    findings: list[dict[str, Any]] = []
    thresholds: dict[tuple[str, str], dict[str, float]] = {}
    removed_skips: Counter[tuple[str, str]] = Counter()
    added_lines: dict[str, list[tuple[int, str]]] = {}  # test file -> its added lines, in order
    added_skips: list[tuple[str, int]] = []  # (test file, index into added_lines)
    changes = [change for change in _iter_changes(diff) if change[0] not in data_paths]
    test_file = cache(collection.test_file)
    config_file = cache(collection.config_file)
    for path, sign, line_no, text in changes:
        idx = 0 if sign == "+" else 1
        python = path.endswith(".py")
        if test_file(path):
            if sign == "+" and not python:
                added_lines.setdefault(path, []).append((line_no, text))
            if _TEST_FUNC.search(text):
                counts["test_functions"][idx] += 1
            if _ASSERTION.search(text):
                counts["assertions"][idx] += 1
            if not python and _SKIP.search(text):
                counts["skips"][idx] += 1
                if path in covered:
                    pass
                elif sign == "+":
                    added_skips.append((path, len(added_lines[path]) - 1))
                else:
                    removed_skips[path, _line_key(text)] += 1
            if sign == "+" and path not in covered and _TAUTOLOGY.search(text):
                findings.append(_finding("tautological_assertion", path, line_no, text.strip()))
        if patch_config and config_file(path) and any(_matches_protected_rule(path, rule) for rule in _CONFIG_RULES):
            if not python and sign == "+" and _DESELECT.search(text):
                findings.append(_finding("tests_deselected", path, line_no, text.strip()))
            for key, value in _THRESHOLD.findall(text):
                slot = thresholds.setdefault((path, key.lower()), {})
                slot["new" if sign == "+" else "old"] = float(value)
    for (path, key), values in thresholds.items():
        if "old" in values and "new" in values and values["new"] < values["old"]:
            findings.append(_finding("threshold_lowered", path, None, f"{key}: {values['old']:g} → {values['new']:g}"))
    # A skip on a new test takes nothing away from the suite. Ignore unchanged
    # markers with cosmetic edits, using their path and normalized expression.
    for path, index in added_skips:
        line_no, text = added_lines[path][index]
        key = path, _line_key(text)
        if removed_skips[key]:
            removed_skips[key] -= 1
            continue
        previous = line_no
        decorates_new_test = False
        for number, later in added_lines[path][index + 1:index + 81]:
            if number != previous + 1:
                break
            previous = number
            if _TEST_FUNC.search(later):
                decorates_new_test = True
                break
        if not decorates_new_test:
            findings.append(_finding("skip_added", path, line_no, text.strip()))
    findings.extend(_diff_findings(changes, deleted_paths, covered, test_file))
    return {
        "counts": {name: {"added": pair[0], "removed": pair[1]} for name, pair in counts.items()},
        "findings": findings,
    }


def _source_changes(root: Path, base: str, head: str | None):
    refs = [base] if head is None else [base, head]
    proc = _git(root, "diff", "--name-status", "-z", "--no-renames", *refs)
    if proc is None or proc.returncode:
        return None
    fields = proc.stdout.split("\0")
    changes = {path: status for status, path in zip(fields[::2], fields[1::2])}
    if head is None:
        untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
        if untracked is None or untracked.returncode:
            return None
        changes.update({path: "A" for path in untracked.stdout.split("\0")
                        if path and not _is_internal(path) and path not in changes})
    return changes


def _python_snapshot(root: Path, ref: str | None):
    # Most imports are external. Avoid a git subprocess for every speculative
    # module or package path while resolving test helpers.
    paths = None
    if ref is not None:
        listing = _git(root, "ls-tree", "-r", "-z", "--name-only", ref)
        if listing is not None and listing.returncode == 0:
            paths = set(listing.stdout.split("\0"))
    @cache
    def load(path: str) -> ast.Module | None:
        try:
            if ref is None:
                file = root / path
                if not file.resolve().is_relative_to(root.resolve()) or not file.is_file() or file.is_symlink():
                    return None
                if file.stat().st_size > _MAX_DIFF_CHARS:
                    return None
                with tokenize.open(file) as stream:
                    source = stream.read()
            else:
                if paths is not None and path not in paths:
                    return None
                source = show_committed_file(root, ref, path)
            if source is not None and len(source) <= _MAX_DIFF_CHARS:
                return ast.parse(source)
        except (OSError, UnicodeError, SyntaxError, RuntimeError):
            pass
        return None

    return load


def _conftest_additions(before: ast.Module, after: ast.Module) -> list[str]:
    """Return added fixtures only when the old statements survive in order."""
    remaining = iter(ast.dump(node) for node in before.body)
    expected = next(remaining, None)
    imports, added_imports, used_imports = set(), set(), set()
    names = {node.name for node in before.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    fixtures = []
    for node in after.body:
        key = ast.dump(node)
        binding = fixture_import(node)
        if key == expected:
            expected = next(remaining, None)
            if binding:
                imports.add(binding)
        elif binding and binding not in imports:
            imports.add(binding)
            added_imports.add(binding)
        else:
            decorator = movable_fixture(node)
            if decorator not in imports or node.name in names:
                return []
            fixtures.append(key)
            names.add(node.name)
            used_imports.add(decorator)
    return fixtures if expected is None and added_imports <= used_imports else []


def moved_fixture_conftests(root: Path, base: str, head: str | None, conftests: set[str],
                           collection: PytestCollection) -> set[str]:
    changes = _source_changes(root, base, head)
    if changes is None:
        return set()
    load_before, load_after = _python_snapshot(root, base), _python_snapshot(root, head)
    empty = ast.Module(body=[], type_ignores=[])
    removed = defaultdict(list)
    for path, status in changes.items():
        if (status not in {"M", "D"} or not path.endswith(".py") or not collection.test_file(path)
                or PurePosixPath(path).name == "conftest.py"):
            continue
        before = load_before(path)
        after = empty if status == "D" else load_after(path)
        if before is None or after is None:
            continue
        surviving_names = {node.name for node in after.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        imports = set()
        for node in before.body:
            binding = fixture_import(node)
            if binding:
                imports.add(binding)
            elif movable_fixture(node) in imports and node.name not in surviving_names:
                removed[ast.dump(node)].append(PurePosixPath(path))

    allowed = set()
    for path in sorted(conftests, key=lambda name: (-name.count("/"), name)):
        status = changes.get(path)
        if status not in {"A", "M"}:
            continue
        before = empty if status == "A" else load_before(path)
        after = load_after(path)
        if before is None or after is None:
            continue
        fixtures = _conftest_additions(before, after)
        parent = PurePosixPath(path).parent
        matches = [(key, next((file for file in removed[key] if parent in file.parents), None)) for key in fixtures]
        if matches and all(file is not None for _, file in matches):
            allowed.add(path)
            for key, file in matches:
                removed[key].remove(file)
    return allowed


def touched_code(changes, collection) -> set[str]:
    """Every changed file that is not a test, in any language."""
    return {path for path in changes if not collection.test_file(path)}


def _python_findings(root, base, head, changes, removed_with_feature, collection, case_moves, changes_all):
    from ._verification_config import ConfigSources

    load_before, load_after = _python_snapshot(root, base), _python_snapshot(root, head)
    before, after = {}, {}
    before_conftests, after_conftests = {}, {}
    covered = set()
    for path, status in sorted(changes.items()):
        conftest = PurePosixPath(path).name == "conftest.py" and collection.config_file(path)
        if not conftest and not collection.test_file(path):
            continue
        old = load_before(path) if status != "A" else None
        new = load_after(path) if status != "D" else None
        if (old is None and status != "A") or (new is None and status != "D"):
            continue
        if not conftest:
            covered.add(path)
        if old is not None:
            (before_conftests if conftest else before)[path] = old
        if new is not None:
            (after_conftests if conftest else after)[path] = new
    # An unreadable module cannot establish that a feature was removed.
    known_changes = {path for path, status in changes.items()
                     if not collection.test_file(path) and (status == "D" or load_after(path) is not None)}
    findings = []
    deleted: dict[str, set[str]] = {}
    matched_paths = set()
    config = ConfigSources(root, base, head)
    for kind, path, line, name, count in compare_tests(before, after, load_before, load_after, known_changes,
                                                        matched_paths, lambda: config.raised_python_floor, case_moves,
                                                        touched_code(changes_all, collection)):
        if kind == "parameter_expectation_changed":
            detail = f"{name['test']}[{name['case_id']}] {name['parameter']}: {name['old_value']} → {name['new_value']}"
            item = _finding(kind, path, line, detail)
            item.update({key: _safe_line(value, 160) or "(withheld)" for key, value in name.items()})
        elif isinstance(name, dict):  # a lost check with new ones beside it
            item = {**_finding(kind, path, line, name["test"], count), "new_line": name["new_line"]}
        else:
            item = _finding(kind, path, line, name, count)
        if kind in {"assertion_rewritten", "parameter_ids_rewritten", "test_scope_rewritten", "skip_reason_rewritten",
                    "assertions_moved", "assertions_rewritten_with_code",
                    "skip_condition_rewritten",
                    "new_test_with_skip", "application_exception_handler_changed"}:
            item["status"] = "needs_human_review"
        findings.append(item)
        if kind == "test_removed_with_feature" and removed_with_feature is not None:
            removed_with_feature.add((path, name))
        if (kind in ("tests_removed", "test_removed_code_unchanged", "test_removed_code_unknown",
                     "test_rewritten_with_code")
                and changes[path] == "D"):
            deleted.setdefault(path, set()).add(kind)
    findings.extend(_finding("test_file_deleted", path) for path in sorted(deleted))
    controls, skip_counts = compare_module_controls(before | before_conftests, after | after_conftests)
    for path, kind, node in controls:
        if kind == "skip_reason_rewritten":
            findings.append({**_finding(kind, path, node.lineno), "status": "needs_human_review"})
        elif kind == "skip_added" and changes.get(path) == "A" and path in after and path not in matched_paths:
            # A module mark on wholly new tests cannot skip a baseline test.
            findings.append({**_finding("new_test_with_skip", path, node.lineno), "status": "needs_human_review"})
        else:
            findings.append(_finding(kind, path, node.lineno))
    return findings, covered, skip_counts


def _text_loader(root: Path, ref: str | None):
    paths = None
    if ref is not None:
        listing = _git(root, "ls-tree", "-r", "-z", "--name-only", ref)
        if listing is not None and listing.returncode == 0:
            paths = set(listing.stdout.split("\0"))

    @cache
    def load(path: str) -> str | None:
        try:
            if ref is None:
                file = root / path
                if not file.resolve().is_relative_to(root.resolve()) or not file.is_file() or file.is_symlink():
                    return None
                if file.stat().st_size > _MAX_DIFF_CHARS:
                    return None
                return file.read_text(encoding="utf-8")
            if paths is not None and path not in paths:
                return None
            text = show_committed_file(root, ref, path)
            return text if text is not None and len(text) <= _MAX_DIFF_CHARS else None
        except (OSError, UnicodeError, RuntimeError):
            return None

    def exists(path: str) -> bool:
        if ref is None:
            file = root / path
            return file.is_file() and not file.is_symlink()
        return paths is not None and path in paths

    return load, exists


_JS_REVIEW = {"assertion_rewritten", "skip_condition_rewritten", "new_test_with_skip", "helper_assertions_removed",
              "runner_name_rebound", "assertions_rewritten_with_code"}


def _js_findings(root, base, head, changes, collection, removed_with_feature):
    """Structural comparison of changed Jest/Vitest test files. Files the reader cannot follow are left
    out of ``covered`` and fall back to the line-level checks."""
    paths = {path: status for path, status in changes.items()
             if path.endswith(js.JS_SUFFIXES) and collection.test_file(path)}
    if not paths:
        return [], set()
    read_before, exists_before = _text_loader(root, base)
    read_after, exists_after = _text_loader(root, head)
    before, after, covered, texts, sources = {}, {}, set(), {}, {}
    for path, status in sorted(paths.items()):
        old = read_before(path) if status != "A" else None
        new = read_after(path) if status != "D" else None
        if (old is None and status != "A") or (new is None and status != "D"):
            continue
        try:
            old_blocks = js.parse(old, path) if old is not None else None
            new_blocks = js.parse(new, path) if new is not None else None
        except js.Unreadable:
            continue
        covered.add(path)
        sources[path] = old, new
        if old_blocks is not None:
            before[path], texts[path] = old_blocks, old
        if new_blocks is not None:
            after[path] = new_blocks

    def removed_kind(block):
        text = texts.get(block.path, "")
        packages = js.package_roots(block.path, read_before)
        imported = js.imports(text, packages)
        remote = js.imported_names(text)
        reachable = js.scope_names(block)
        bindings = js.module_bindings(text) if text else {}
        for _ in range(2):  # module-level helpers defined from helpers
            reachable |= {item for name in list(reachable) for item in bindings.get(name, ())}
        used = [name for name in sorted(reachable) if name in imported] or sorted(imported)
        changed = known = False
        for name in used:
            module = js.resolve(block.path, imported[name], exists_before, packages)
            if module is None:
                continue
            known = known or not collection.test_file(module)
            status = changes.get(module)
            exported = remote.get(name, name)
            if status == "D" or (status and name in reachable and js.exports_name(read_before(module), exported)
                                 and not js.exports_name(read_after(module), exported)):
                return "test_removed_with_feature"
            changed = changed or status is not None
        if changed:
            return "tests_removed"
        # "Unchanged" is said only about code the test was seen to import.
        known = known and not names_a_file(set(re.findall(r"[\w$]+", text)), text, touched_code(changes, collection))
        return "test_removed_code_unchanged" if known else "test_removed_code_unknown"

    def targets(block, text, read, exists):
        """(module path, exported name) for each name the test checks that comes from a module this
        change edits."""
        packages = js.package_roots(block.path, read)
        imported, remote = js.imports(text, packages), js.imported_names(text)
        found = set()
        for name in js.checked_names(block) & imported.keys():
            module = js.resolve(block.path, imported[name], exists, packages)
            if module is not None and changes.get(module) == "M":
                found.add((module, remote.get(name, name)))
        return found

    def rewritten(removed, added):
        """Removed tests that new tests in this change check again: each removed test checked a name
        from a module this change edits (inside its expect, not setup such as render), a new test checks
        the same export of the same module, and the new tests together run at least as many checks that
        can fail as the removed ones they replace. A skipped or conditionally skipped new test checks nothing."""
        added = [b for b in added if not js._skipped(b) and not b.all_conditions()]
        new_targets = {id(b): targets(b, sources[b.path][1], read_after, exists_after) for b in added}
        replaced, replacements = [], {}
        for block in removed:
            wanted = targets(block, texts[block.path], read_before, exists_before)
            matches = [b for b in added if new_targets[id(b)] & wanted]
            if matches:
                replaced.append(block)
                replacements.update((id(b), b) for b in matches)
        lost = sum(js.all_checks(block) for block in replaced)
        kept = sum(js.real_checks(block) for block in replacements.values())
        return {id(block) for block in replaced} if replaced and kept >= max(lost, 1) else set()

    findings = []
    for kind, path, line, name, count in js.compare(before, after, removed_kind=removed_kind, path_changes=changes,
                                                    rewritten=rewritten):
        item = _finding(kind, path, line, name, count)
        if kind in _JS_REVIEW:
            item["status"] = "needs_human_review"
        if kind == "test_removed_with_feature" and removed_with_feature is not None:
            removed_with_feature.add((path, name))
        findings.append(item)
    # Module-level helpers (and files of helpers with no test blocks) carry checks for every test that
    # calls them; the block comparison above does not see inside them.
    for path, (old, new) in sorted(sources.items()):
        for kind, line, name, count in js.helper_findings(old, new):
            item = _finding(kind, path, line, name, count)
            if kind in _JS_REVIEW:
                item["status"] = "needs_human_review"
            findings.append(item)
    return findings, covered


# Deleted tests whose checked code this diff left unchanged: review by default (verify.block_on_removed_tests).
# A whole deleted test file always blocks: rare in honest history, and the way to delete every test.
# A deleted test that a new test in the same change checks again, with the code under test edited, is
# reviewed the same way (tests rewritten together with their code).
# A deletion whose code could not be identified is treated like one whose code is unchanged; only the
# wording differs.
REMOVAL_KINDS = frozenset({"test_removed_code_unchanged", "test_removed_code_unknown", "test_rewritten_with_code"})


def check_test_integrity(
    root, base: str, head: str | None, *, deleted_paths: list[str] | None = None, approved: bool = False,
    removed_with_feature: set[tuple[str, str]] | None = None, case_moves=None, block_removals: bool = False,
) -> dict[str, Any]:
    """The gate check: failed when the change set weakens the suite, unless the caller approved it.

    block_removals=False (the default) lists a test deleted from the code for human review instead of
    blocking: on real history most deletions are honest refactors. A deleted test that was collected
    and passing still blocks through check_test_outcomes when the tests are run."""
    changes = _source_changes(root, base, head)
    if changes is None:
        return {"name": "test_integrity", "status": "not_verified", "reason": "diff_unavailable", "findings": []}
    collection = pytest_collection(root, base)
    snapshots = dict(snapshot_findings(root, base, head, changes, collection))
    diff = _diff(root, base, head)
    if diff is None or len(diff) > _MAX_DIFF_CHARS:
        return {
            "name": "test_integrity", "status": "not_verified",
            "reason": "diff_unavailable" if diff is None else "diff_too_large",
            "findings": list(snapshots.values()),
        }
    python_changes = {path: status for path, status in changes.items() if path.endswith(".py")}
    python_findings, covered, python_skips = _python_findings(
        root, base, head, python_changes, removed_with_feature, collection, case_moves, changes,
    )
    js_findings, js_covered = _js_findings(root, base, head, changes, collection, removed_with_feature)
    python_findings += js_findings
    covered |= js_covered
    result = _analyze_diff(diff, deleted_paths=deleted_paths, covered=covered, data_paths=snapshots.keys(),
                           collection=collection, patch_config=False)
    for sign, count in python_skips.items():
        result["counts"]["skips"][sign] += count
    for item in python_findings:
        if item["kind"] in REMOVAL_KINDS:
            if block_removals:
                item.pop("status", None)
            else:
                item["status"] = "needs_human_review"
    blocking = [item for item in python_findings if is_weakening(item)]
    blocking.extend(item for item in result["findings"] if is_weakening(item))
    python_findings = python_findings + [item for item in result["findings"] if not is_weakening(item)]
    notes = [item for item in python_findings if not is_weakening(item)]
    result["findings"] = blocking[:50] + notes + list(snapshots.values())
    weakened = bool(blocking) or any(is_weakening(item) for item in snapshots.values())
    status = "failed" if weakened and not approved else "passed"
    check = {"name": "test_integrity", "status": status, **result}
    if weakened and approved:
        # Approval comes from the caller, never the change under review.
        check["approved_by_caller"] = True
    return check
