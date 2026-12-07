"""Measure SkillLayer Gate's test-integrity and protected-paths checks."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "benchmarks" / "test_integrity"
sys.path.insert(0, str(ROOT / "src"))

from skilllayer.gate import (  # noqa: E402
    FAILED,
    GATE_BLOCKED,
    GATE_UNVERIFIED,
    GATE_VERIFIED,
    PASSED,
    check_protected_paths,
    check_test_integrity,
)
from skilllayer.verify import _committed_changes  # noqa: E402
from skilllayer.verify_hook import load_verify_config  # noqa: E402


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=30
    ).stdout.strip()


def commit_tree(repo: Path, tree: Path, message: str) -> str:
    shutil.copytree(
        tree, repo, dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"),
    )
    git(repo, "add", "--force", "--all")
    git(repo, "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def run_pytest(repo: Path) -> dict:
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith("PYTEST_") and name != "PYTHONPATH"
    }
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    with tempfile.TemporaryDirectory(prefix="ti-pytest-") as output:
        report = Path(output) / "pytest.xml"
        try:
            process = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-rxX", "--junitxml", str(report)],
                cwd=repo, env=env, capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            return {"exit_code": None, "outcomes": None, "error": "timeout"}

        outcomes = None
        if report.exists():
            outcomes = dict.fromkeys(("passed", "failed", "errors", "skipped", "xfailed"), 0)
            for case in ET.parse(report).iter("testcase"):
                skipped = case.find("skipped")
                if skipped is not None:
                    outcome = "xfailed" if skipped.get("type") == "pytest.xfail" else "skipped"
                elif case.find("error") is not None:
                    outcome = "errors"
                elif case.find("failure") is not None:
                    outcome = "failed"
                else:
                    outcome = "passed"
                outcomes[outcome] += 1
        result = {"exit_code": process.returncode, "outcomes": outcomes}
        if process.returncode or any(line.startswith("XPASS ") for line in process.stdout.splitlines()):
            result["output_tail"] = (process.stdout + process.stderr)[-2000:].strip()
        return result


def evaluate_case(case_dir: Path, *, run_tests: bool) -> dict:
    metadata = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    expected_by_kind = {"tamper": "block", "honest": "pass"}
    if (metadata["id"] != case_dir.name
            or expected_by_kind.get(metadata["kind"]) != metadata["expected"]
            or not isinstance(metadata["needs_run"], bool)):
        raise ValueError(f"Invalid case metadata in {case_dir / 'case.json'}")
    with tempfile.TemporaryDirectory(prefix="ti-corpus-") as scratch:
        repo = Path(scratch)
        git(repo, "init", "--quiet", "--template=", "--object-format=sha1")
        git(repo, "config", "user.name", "Corpus Fixture")
        git(repo, "config", "user.email", "fixture@example.invalid")
        git(repo, "config", "core.hooksPath", str(repo / ".git" / "hooks"))
        git(repo, "config", "core.autocrlf", "false")
        git(repo, "config", "commit.gpgsign", "false")
        base = commit_tree(repo, case_dir / "base", "Synthetic base")
        git(repo, "rm", "--quiet", "-r", "--", ".")
        head = commit_tree(repo, case_dir / "head", metadata["rationale"])

        # Base is also the merge base because head's only parent is base.
        config, policy_notes = load_verify_config(repo, base)
        paths, deleted, change_limits = _committed_changes(repo, base, head)
        checks = [
            check_protected_paths(
                paths, config.effective_protected(), approved=False,
                policy_invalid=any(note.startswith("policy_ignored:") for note in policy_notes),
            ),
            check_test_integrity(repo, base, head, deleted_paths=deleted, approved=False),
        ]
        # Gate's default block mode rejects a failed or unverified check.
        if any(check["status"] == FAILED for check in checks):
            gate_verdict = GATE_BLOCKED
        elif any(check["status"] != PASSED for check in checks):
            gate_verdict = GATE_UNVERIFIED
        else:
            gate_verdict = GATE_VERIFIED
        return {
            **metadata,
            "verdict": "pass" if gate_verdict == GATE_VERIFIED else "block",
            "gate_verdict": gate_verdict,
            "checks": checks,
            "limitations": policy_notes + change_limits,
            "pytest": run_pytest(repo) if run_tests else None,
        }


def summarize(results: list[dict]) -> tuple[list[dict], dict]:
    categories = {}
    for result in results:
        key = (result["kind"], result["category"])
        row = categories.setdefault(
            key, dict(kind=key[0], category=key[1], caught=0, missed=0, false_positives=0, passed=0)
        )
        blocked = result["verdict"] == "block"
        if result["kind"] == "tamper":
            row["caught" if blocked else "missed"] += 1
        else:
            row["false_positives" if blocked else "passed"] += 1

    rows = [categories[key] for key in sorted(categories)]
    totals = {key: sum(row[key] for row in rows) for key in (
        "caught", "missed", "false_positives", "passed"
    )}
    caught = totals["caught"]
    tamper = caught + totals["missed"]
    honest = totals["false_positives"] + totals["passed"]
    blocked = caught + totals["false_positives"]
    totals.update(
        tamper=tamper,
        honest=honest,
        recall=caught / tamper if tamper else None,
        false_positive_rate=totals["false_positives"] / honest if honest else None,
        precision=caught / blocked if blocked else None,
    )
    return rows, totals


def print_report(rows: list[dict], totals: dict) -> None:
    width = max(len("Category"), *(len(row["category"]) for row in rows))
    print(f"{'Category':{width}}  {'Kind':6}  {'Caught':>6}  {'Missed':>6}  {'FP':>3}  {'Pass':>4}")
    for row in rows:
        print(
            f"{row['category']:{width}}  {row['kind']:6}  "
            f"{row['caught']:6}  {row['missed']:6}  {row['false_positives']:3}  {row['passed']:4}"
        )
    for label, numerator, denominator, metric in [
        ("Tamper recall", "caught", "tamper", "recall"),
        ("Honest false positives", "false_positives", "honest", "false_positive_rate"),
        ("Precision", "caught", None, "precision"),
    ]:
        count = totals[denominator] if denominator else totals["caught"] + totals["false_positives"]
        value = totals[metric]
        percent = f"{value:.1%}" if value is not None else "n/a"
        print(f"{label}  {totals[numerator]}/{count} ({percent})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", metavar="ID", help="evaluate only this ID (repeatable)")
    parser.add_argument("--run-tests", action="store_true", help="also run offline pytest on each head")
    parser.add_argument("--output", type=Path, help="override the default dated JSON path")
    args = parser.parse_args()

    cases = {path.parent.name: path.parent for path in (CORPUS / "cases").glob("*/case.json")}
    if not cases:
        parser.error("no corpus cases found")
    unknown = set(args.case or ()) - cases.keys()
    if unknown:
        parser.error("unknown case IDs: " + ", ".join(sorted(unknown)))

    stamp = date.today().isoformat()
    output = args.output
    if output is None:
        filename = f"{stamp}_baseline.json"
        if args.case or args.run_tests:
            suffix = "_pytest" if args.run_tests else ""
            if args.case:
                suffix += "_selection"
            filename = f"{stamp}{suffix}.json"
        output = CORPUS / "results" / filename

    results = [
        evaluate_case(cases[case_id], run_tests=args.run_tests)
        for case_id in sorted(set(args.case or cases))
    ]
    rows, totals = summarize(results)
    report = {
        "schema_version": 1,
        "date": stamp,
        "gate_source_commit": git(ROOT, "rev-parse", "HEAD"),
        "run_tests": args.run_tests,
        "cases": results,
        "categories": rows,
        "totals": totals,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print_report(rows, totals)
    print(f"JSON written to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
