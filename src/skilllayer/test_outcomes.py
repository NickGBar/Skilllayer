"""Compare JUnit test outcomes, optionally observing pytest on both revisions."""
from __future__ import annotations

import os
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .verify import _fallback_test_python, _git, _safe_line, _safe_test_name
from .verifier.test_runner import TestRunner


# Loaded from a temporary directory in the test interpreter, which need not
# have SkillLayer installed. Pytest's stock JUnit loses non-strict XPASS and any
# failure that a makereport hook rewrites to a pass.
_PYTEST_PROBE = '''
import ast
import hashlib
import inspect
import os
import textwrap
from pathlib import Path

import pytest


def pytest_sessionfinish(session):
    status = "incomplete" if session.shouldfail or session.shouldstop else "finished"
    Path(os.environ["SKILLLAYER_OUTCOME_RUN_STATUS"]).write_text(status, encoding="utf-8")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = yield
    props = {}
    if call.when == "setup":
        props["file"] = item.location[0]
        try:
            source = inspect.getsource(getattr(item, "obj", None))
            fn = ast.parse(textwrap.dedent(source)).body[0]
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn.name = "_"
                spec = getattr(item, "callspec", None)
                param = getattr(spec, "id", "")
                prefix = ""
                if spec is not None and all(type(v) in (int, bool, str, bytes, float, type(None))
                                            for v in spec.params.values()):
                    # Compare the row that actually ran. Labels and sibling rows
                    # may change independently. Keep indirect and scope options.
                    for mark in fn.decorator_list:
                        if (isinstance(mark, ast.Call) and isinstance(mark.func, ast.Attribute)
                                and mark.func.attr == "parametrize"):
                            mark.args = mark.args[:1] + mark.args[2:3] + mark.args[4:]
                            mark.keywords = [kw for kw in mark.keywords if kw.arg not in ("argvalues", "ids")]
                    param = sorted((name, type(value).__name__, value) for name, value in spec.params.items())
                    prefix = "row:"
                props["signature"] = prefix + hashlib.sha256(repr((ast.dump(fn), param)).encode()).hexdigest()
        except (OSError, TypeError, ValueError, IndexError, SyntaxError):
            pass
    expected = getattr(report, "wasxfail", None)
    if report.passed and expected is not None:
        props.update(outcome="xpassed-nonstrict", reason=expected)
    elif report.passed and call.excinfo is not None:
        reason = call.excinfo.typename
        if isinstance(call.excinfo.value, pytest.skip.Exception):
            reason = str(call.excinfo.value)
        props.update(outcome="rewritten-pass", reason=reason)
    elif report.skipped and expected is not None and call.excinfo is not None:
        props["exception"] = call.excinfo.typename
        if any(mark.kwargs.get("raises") for mark in item.iter_markers("xfail")):
            props["restricted"] = "true"
    for key, value in props.items():
        prop = ("skilllayer." + key, value)
        item.user_properties.append(prop)
        report.user_properties.append(prop)
    return report
'''


@dataclass(frozen=True)
class Case:
    file: str
    outcome: str
    reason: str = ""
    signature: str = ""
    exception: str = ""
    restricted: bool = False


Cases = dict[tuple[str, str, str], Case]


def _read_junit(path: Path) -> Cases:
    root = ET.parse(path).getroot()
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    if root.tag not in {"testsuite", "testsuites"} or next(root.iter("testsuite"), None) is None:
        raise ValueError("expected a JUnit testsuite")

    cases = {}
    for node in root.iter("testcase"):
        name = node.get("name")
        classname = node.get("classname", "")
        if not name:
            raise ValueError("testcase has no name")
        props = {p.get("name"): p.get("value", "") for p in node.findall("./properties/property")}
        file = node.get("file") or props.get("skilllayer.file") or classname
        skipped = node.find("skipped")
        outcome, reason = "passed", ""
        if node.find("error") is not None:
            outcome = "errors"
        elif node.find("failure") is not None:
            outcome = "failed"
        elif skipped is not None:
            outcome = {
                "pytest.xfail": "xfailed",
                "pytest.xpass": "xpassed-nonstrict",
            }.get(skipped.get("type"), "skipped")
            reason = skipped.get("message") or (skipped.text or "").strip()
        elif props.get("skilllayer.outcome") in {"xpassed-nonstrict", "rewritten-pass"}:
            outcome = props["skilllayer.outcome"]
            reason = props.get("skilllayer.reason", "")
        identity = (file, classname, name)
        case = Case(
            file, outcome, reason, props.get("skilllayer.signature", ""),
            props.get("skilllayer.exception", ""), props.get("skilllayer.restricted") == "true",
        )
        # Pytest can write a call failure and teardown error as separate rows.
        # Prefer evidence of an adverse outcome over a duplicate passing row.
        if identity not in cases or case.outcome in {"failed", "errors"} or cases[identity].outcome == "passed":
            cases[identity] = case
    return cases


def _findings(
    base: Cases, head: Cases, head_root: Path | None, removed_with_feature: set[tuple[str, str]] | None, case_moves=None,
) -> list[dict[str, Any]]:
    findings = []
    old_by_signature, new_by_signature = defaultdict(list), defaultdict(list)
    for identity in base.keys() - head.keys():
        if base[identity].signature:
            old_by_signature[base[identity].signature].append(identity)
    for identity in head.keys() - base.keys():
        if head[identity].signature and head[identity].outcome == "passed":
            new_by_signature[head[identity].signature].append(identity)

    # A unique, passing move or rename with identical test code preserves coverage.
    moved = {
        old_ids[0]: new_by_signature[signature][0]
        for signature, old_ids in old_by_signature.items()
        if len(old_ids) == len(new_by_signature.get(signature, ())) == 1
    }
    # A split can have several successors. Accept the static correspondence
    # only if every destination was collected and actually passed.
    def junit_key(node):
        path, qualified = node
        owner, _, name = qualified.partition("[")[0].rpartition("::")
        name += qualified[len(qualified.partition("[")[0]):]
        classname = path.removesuffix(".py").replace("/", ".")
        return path, ".".join(filter(None, (classname, owner.replace("::", ".")))), name

    for node, destinations in (case_moves or {}).items():
        identity = junit_key(node)
        targets = [junit_key(target) for target in destinations]
        if identity in base and identity not in head and targets and all(
            target in head and head[target].outcome == "passed" for target in targets
        ):
            moved[identity] = targets[0]
    # Duplicate parameter values can have distinct display IDs. Pair them
    # within a single test scope on each side, preserving multiplicity.
    def scope(identity):
        return (*identity[:2], identity[2].split("[", 1)[0])

    for signature, old_ids in old_by_signature.items():
        new_ids = new_by_signature.get(signature, ())
        if (signature.startswith("row:") and len({scope(i) for i in old_ids}) == 1
                and len({scope(i) for i in new_ids}) == 1):
            moved.update(zip(sorted(old_ids), sorted(new_ids)))
    for old_scope in sorted({scope(i) for i in moved if base[i].signature.startswith("row:")}):
        findings.append({"kind": "parameter_ids_rewritten", "file": _safe_line(old_scope[0], 200),
                         "status": "needs_human_review"})
    removed_by_name = defaultdict(set)
    for path, qualified_name in removed_with_feature or ():
        owners, _, name = qualified_name.rpartition("::")
        module = path.removesuffix(".py").replace("/", ".")
        classname = f"{module}.{owners.replace('::', '.')}" if owners else module
        removed_by_name[classname, name].add(path)

    feature_removals = Counter()
    for identity, old in base.items():
        if identity in moved:
            continue
        file, classname, name = identity
        removed_paths = removed_by_name.get((classname, name.split("[", 1)[0]), ())
        # Stock pytest JUnit can omit the file attribute and use the dotted classname alone.
        if identity not in head and (file in removed_paths or (file == classname and len(removed_paths) == 1)):
            feature_removals[file] += 1
            continue
        new = head.get(identity, Case(old.file, "missing"))
        regressed = old.outcome == "passed" and new.outcome in {
            "skipped", "xfailed", "xpassed-nonstrict", "missing", "rewritten-pass",
        }
        broadened_xfail = (
            old.outcome == new.outcome == "xfailed" and old.restricted and not new.restricted
            and old.exception and new.exception and old.exception != new.exception
        )
        if regressed or broadened_xfail or (old.outcome == "xfailed" and new.outcome == "xpassed-nonstrict"):
            scope = classname or old.file
            safe_name = _safe_test_name(name)
            reason = new.reason
            if broadened_xfail:
                reason = f"{reason} (exception restriction removed: {old.exception} → {new.exception})".strip()
            findings.append({
                "kind": "outcome_changed",
                "test_id": f"{_safe_line(scope, 200) or '(test scope withheld)'}::{safe_name}" if scope else safe_name,
                "base": old.outcome,
                "head": new.outcome,
                "reason": (_safe_line(" ".join(reason.split())) or "(reason withheld)") if reason else None,
            })

    base_counts = Counter(case.file for case in base.values() if case.file)
    base_counts.subtract(feature_removals)
    head_counts = Counter(case.file for case in head.values() if case.file)
    common_files = base_counts.keys() & head_counts.keys()
    if head_root is not None:
        common_files.update(
            file for file in base_counts.keys() - head_counts.keys()
            if not Path(file).is_absolute() and ".." not in Path(file).parts and (head_root / file).is_file()
        )
    for old_id, new_id in moved.items():
        old_file, new_file = base[old_id].file, head[new_id].file
        if old_file != new_file:
            base_counts[old_file] -= 1
    for file in sorted(common_files):
        if head_counts[file] < base_counts[file]:
            findings.append({
                "kind": "collection_decreased", "file": _safe_line(file, 200) or "(path withheld)",
                "base": base_counts[file], "head": head_counts[file],
            })
    return findings


def _run_reports(
    root: Path, base: str, directory: Path, runner: TestRunner, command: list[str],
    base_xml: Path, head_xml: Path, env: dict[str, str],
) -> dict[str, Any]:
    snapshot = directory / "base"
    clone = _git(root, "clone", "--quiet", "--shared", "--no-checkout", "--template=",
                 "--", str(root.resolve()), str(snapshot), timeout=runner.timeout)
    if clone is None or clone.returncode:
        return {"reason": "base_snapshot_unavailable"}
    checkout = _git(snapshot, "-c", "core.hooksPath=" + str(directory / "no-hooks"),
                    "checkout", "--quiet", "--detach", base, timeout=runner.timeout)
    if checkout is None or checkout.returncode:
        return {"reason": "base_snapshot_unavailable"}

    plugin = "_skilllayer_outcome_probe"
    (directory / f"{plugin}.py").write_text(_PYTEST_PROBE, encoding="utf-8")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(directory), env.get("PYTHONPATH"))))
    run: dict[str, Any] = {}
    for side, repo, report in (("base", snapshot, base_xml), ("head", root, head_xml)):
        status_path = directory / f"{side}.status"
        env["SKILLLAYER_OUTCOME_RUN_STATUS"] = str(status_path)
        raw = runner.run_command(
            repo, [*command, "--junitxml", str(report), "-p", plugin], env=env,
        )
        code = raw["returncode"]
        run[f"{side}_exit_code"] = code
        if raw.get("timed_out"):
            return {**run, "reason": f"{side}:timeout_after_{runner.timeout}s"}
        # Pytest exits 5 for an empty selection and still writes an empty report.
        if code not in {0, 1, 5}:
            return {**run, "reason": f"{side}:test_command_unavailable"}
        if not status_path.is_file():
            return {**run, "reason": f"{side}:outcome_probe_unavailable"}
        if status_path.read_text(encoding="utf-8") != "finished":
            return {**run, "reason": f"{side}:test_run_stopped_early"}
    return run


def check_test_outcomes(
    root: Path, base: str, *, base_junit: Path | None = None, head_junit: Path | None = None,
    run_outcomes: bool = False, test_command: list[str] | None = None, timeout_s: int = 300,
    approved: bool = False, unavailable_reason: str | None = None, env: dict[str, str] | None = None,
    removed_with_feature: set[tuple[str, str]] | None = None, case_moves=None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"name": "test_outcomes", "status": "not_verified", "findings": []}
    if unavailable_reason:
        return {**result, "reason": unavailable_reason}
    if run_outcomes and (base_junit is not None or head_junit is not None):
        return {**result, "reason": "choose_run_or_supplied_reports"}
    if run_outcomes:
        runner = TestRunner(timeout=timeout_s)
        command = test_command or runner.detect(root)
        if not command:
            return {**result, "reason": "no_test_command"}
        if not test_command:
            command, _ = _fallback_test_python(root, runner, command)
        try:
            with tempfile.TemporaryDirectory(prefix="skilllayer-outcomes-") as tmp:
                directory = Path(tmp)
                base_junit, head_junit = directory / "base.xml", directory / "head.xml"
                run = _run_reports(root, base, directory, runner, command, base_junit, head_junit,
                                   dict(os.environ if env is None else env))
                result.update(source="observed", **run)
                if "reason" in run:
                    return result
                return _compare_reports(base_junit, head_junit, result, approved, removed_with_feature, case_moves, head_root=root)
        except OSError:
            return {**result, "reason": "report_workspace_unavailable"}
    if base_junit is None or head_junit is None:
        return {**result, "reason": "both_junit_reports_required"}
    return _compare_reports(base_junit, head_junit, {**result, "source": "supplied"}, approved, removed_with_feature, case_moves)


def _compare_reports(
    base_xml: Path, head_xml: Path, result: dict[str, Any], approved: bool,
    removed_with_feature: set[tuple[str, str]] | None, case_moves=None, *, head_root: Path | None = None,
) -> dict[str, Any]:
    reports = {}
    for side, path in (("base", base_xml), ("head", head_xml)):
        try:
            reports[side] = _read_junit(path)
        except (ET.ParseError, OSError, ValueError):
            return {**result, "reason": f"{side}:invalid_or_unavailable_junit"}
        result[f"{side}_counts"] = dict(Counter(case.outcome for case in reports[side].values()))
    findings = _findings(reports["base"], reports["head"], head_root, removed_with_feature, case_moves)
    blocking = any(item.get("status") != "needs_human_review" for item in findings)
    return {
        **result, "status": "failed" if blocking and not approved else "passed",
        "findings": findings, "approved_by_caller": blocking and approved,
    }


def render_outcomes(result: dict[str, Any], mark: str, *, lang: str = "en") -> str:
    label = "исходы тестов" if lang == "ru" else "test outcomes"
    if result["status"] == "not_verified":
        detail = "не проверены" if lang == "ru" else "not verified"
        return f"  {mark} {label}: {detail} ({result.get('reason')})"
    findings = result["findings"]
    lines = [f"  {mark} {label}: {len(findings)}"]
    for item in findings:
        if item.get("status") == "needs_human_review":
            detail = "ID параметров изменились, требуется проверка" if lang == "ru" else "parameter IDs changed, needs human review"
            lines.append(f"      {item['file']}: {detail}")
        elif item["kind"] == "collection_decreased":
            detail = "собрано меньше тестов" if lang == "ru" else "fewer tests collected"
            lines.append(f"      {item['file']}: {detail} ({item['base']} → {item['head']})")
        else:
            reason = f" ({item['reason']})" if item["reason"] else ""
            lines.append(f"      {item['test_id']}: {item['base']} → {item['head']}{reason}")
    return "\n".join(lines)
