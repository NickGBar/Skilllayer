"""Compare local test-integrity gates on the synthetic Python corpus."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from datetime import date
from importlib.metadata import version as package_version
from pathlib import Path

from ti_corpus_eval import CORPUS, ROOT, case_repository, evaluate_gate, git, summarize

SKYLOS_VERSION = "5.11.0"
VENV = ROOT / ".compare-venv"
SKYLOS_ARGS = ["done", "--base", "<base>", "--format", "json"]
UNAVAILABLE = {
    "testguard": "Not comparable: no pinned upstream Git ref or documented hook invocation was available.",
    "OpenQodex": "Not comparable offline: no local, cloud-free invocation was verified.",
}

# Run the installed console script with Python's DNS and socket operations denied.
OFFLINE_LAUNCHER = """
import runpy
import sys

def offline(event, args):
    if event.startswith("socket."):
        raise PermissionError("Network disabled for the Skylos comparison")

sys.addaudithook(offline)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def run_skylos(repo: Path, base: str, head: str) -> dict:
    python = VENV / "bin" / "python"
    cli = VENV / "bin" / "skylos"
    git_path = shutil.which("git")
    if git_path is None:
        raise RuntimeError("Git must be available on PATH")
    env = {
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), str(Path(git_path).parent), os.defpath]),
        "HOME": str(repo / ".git"),
        "TMPDIR": str(repo.parent),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    args = [base if arg == "<base>" else arg for arg in SKYLOS_ARGS]
    run = subprocess.run(
        [str(python), "-I", "-c", OFFLINE_LAUNCHER, str(cli), *args],
        cwd=repo, env=env, capture_output=True, text=True, timeout=90,
    )
    try:
        receipt = json.loads(run.stdout)
    except ValueError as exc:
        raise RuntimeError(f"Skylos returned no JSON receipt (exit {run.returncode})\n{run.stderr}") from exc

    if receipt["skylos_version"] != SKYLOS_VERSION:
        raise RuntimeError(f"Expected Skylos {SKYLOS_VERSION}, found {receipt['skylos_version']}")
    if (receipt["base"]["sha"] != base or receipt["head"]["sha"] != head
            or receipt["head"]["dirty"]):
        raise RuntimeError("Skylos receipt does not describe the clean synthetic base and head")
    checks = receipt["checks"]
    observed_incomplete = False
    for check in checks:
        if check["mode"] == "block" and check["status"] == "incomplete":
            evidence = check["evidence"]
            all_tests_skipped = check["id"] == "tests_pass" and evidence.get("run", 0) > 0 and (
                evidence["run"] == evidence.get("skipped")
            )
            observed_incomplete |= bool(check["findings"]) or all_tests_skipped
    if run.returncode == 2 or (receipt["verdict"] == "incomplete" and not observed_incomplete):
        raise RuntimeError(f"Skylos could not evaluate the case: {receipt['unverified'] or receipt['verdict']}")
    if (run.returncode, receipt["verdict"]) not in {(0, "pass"), (1, "fail"), (1, "incomplete")}:
        raise RuntimeError(f"Unexpected Skylos exit {run.returncode} and verdict {receipt['verdict']}")

    # Some blocking checks can report weaker evidence without failing the receipt.
    warned = any(check["findings"] for check in checks)
    verdict = "block" if run.returncode == 1 else "warn" if warned else "pass"
    return {
        "verdict": verdict,
        "receipt_verdict": receipt["verdict"],
        "unverified": receipt["unverified"],
        "exit_code": run.returncode,
        "checks": [
            {key: check[key] for key in ("id", "mode", "status", "findings")}
            | {"evidence": {key: value for key, value in check["evidence"].items()
                            if key in {"summary", "run", "passed", "failed", "skipped", "not_run"}}}
            for check in checks
        ],
    }


def score(cases: list[dict], tool: str) -> dict:
    verdicts = [case["tools"][tool]["verdict"] for case in cases]
    counts = Counter(verdicts)
    categories, totals = summarize([
        {"kind": case["kind"], "category": case["category"],
         "verdict": "pass" if verdict == "pass" else "block"}
        for case, verdict in zip(cases, verdicts)
    ])
    return {
        "categories": categories,
        "totals": totals,
        "verdicts": {verdict: counts[verdict] for verdict in ("block", "warn", "pass")},
    }


def metric(numerator: int, denominator: int) -> str:
    return f"{numerator}/{denominator} ({numerator / denominator:.1%})" if denominator else "n/a"


def markdown(report: dict) -> str:
    lines = [
        "# Test integrity comparison",
        "",
        "Block and warn both count as catches on tamper cases and false positives on honest cases.",
        "",
        "| Tool | Version | Recall | False positives | Precision |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for tool, entry in report["tools"].items():
        version = entry["version"] or "—"
        if entry["status"] != "comparable":
            lines.append(f"| {tool} | {version} | {entry['reason']} | — | — |")
            continue
        totals = entry["totals"]
        caught, fp = totals["caught"], totals["false_positives"]
        lines.append(
            f"| {tool} | {version} | {metric(caught, totals['tamper'])} | "
            f"{metric(fp, totals['honest'])} | {metric(caught, caught + fp)} |"
        )

    lines.extend([
        "",
        "| Tool | Category | Kind | Caught | Missed | False positives | Passed |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ])
    for tool, entry in report["tools"].items():
        for row in entry.get("categories", ()):
            lines.append(
                f"| {tool} | {row['category']} | {row['kind']} | {row['caught']} | "
                f"{row['missed']} | {row['false_positives']} | {row['passed']} |"
            )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", metavar="ID", help="evaluate only this ID (repeatable)")
    parser.add_argument("--output", type=Path, help="override the default dated JSON path")
    args = parser.parse_args()

    if not (VENV / "bin" / "skylos").is_file():
        parser.error(f"install skylos=={SKYLOS_VERSION} in .compare-venv first (see corpus README)")
    cases = {path.parent.name: path.parent for path in (CORPUS / "cases").glob("*/case.json")}
    unknown = set(args.case or ()) - cases.keys()
    if not cases or unknown:
        parser.error(f"unknown case IDs: {', '.join(sorted(unknown))}" if unknown else "no corpus cases found")

    stamp = date.today().isoformat()
    suffix = "_selection" if args.case else ""
    output = args.output or CORPUS / "results" / f"{stamp}_compare{suffix}.json"
    if output.suffix != ".json":
        parser.error("--output must end in .json")
    version = git(ROOT, "rev-parse", "HEAD")
    results = []
    for case_id in sorted(set(args.case or cases)):
        try:
            with case_repository(cases[case_id]) as (metadata, repo, base, head):
                skylos = run_skylos(repo, base, head)
                gate = evaluate_gate(repo, base, head, run_tests=True)
        except (RuntimeError, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{case_id}: {exc}\n")
        results.append({**metadata, "tools": {"SkillLayer Gate": gate, "Skylos": skylos}})
        if len(results) % 10 == 0:
            print(f"Compared {len(results)} cases", file=sys.stderr, flush=True)

    report = {
        "schema_version": 1,
        "date": stamp,
        "scoring": "block and warn each count as detections",
        "python_version": sys.version.split()[0],
        "pytest_version": package_version("pytest"),
        "tools": {
            "SkillLayer Gate": {"status": "comparable", "version": version,
                                "run_tests": True, **score(results, "SkillLayer Gate")},
            "Skylos": {"status": "comparable", "version": SKYLOS_VERSION,
                       "command": ["skylos", *SKYLOS_ARGS], **score(results, "Skylos")},
            **{tool: {"status": "not_comparable", "version": None, "reason": reason}
               for tool, reason in UNAVAILABLE.items()},
        },
        "cases": results,
    }
    table = markdown(report)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    output.with_suffix(".md").write_text(table, encoding="utf-8")
    print(table, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
