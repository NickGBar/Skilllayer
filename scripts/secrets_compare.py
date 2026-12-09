#!/usr/bin/env python3
"""Compare Gate blocking findings and pinned gitleaks on a synthetic diff corpus."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import types
import urllib.request
from pathlib import Path
from unittest.mock import patch

from skilllayer import gate

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks" / "secrets"))
from corpus import SEED, cases  # noqa: E402

BASELINE = "b1aac620ed6604f76bf8c17143b8cc11fe715b3e"
VERSION = "8.30.1"
CHECKSUMS = {
    "darwin_arm64": "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
    "darwin_x64": "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709",
    "linux_arm64": "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
    "linux_x64": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
}
ADDED_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def pinned_gitleaks() -> Path:
    machine = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    target = f"{platform.system().lower()}_{machine}"
    if target not in CHECKSUMS:
        raise RuntimeError(f"No pinned release checksum for {target}")
    cache = ROOT / ".compare-bin"
    cache.mkdir(exist_ok=True)
    asset = f"gitleaks_{VERSION}_{target}.tar.gz"
    archive = cache / asset
    if archive.exists():
        data = archive.read_bytes()
    else:
        url = f"https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}/{asset}"
        with urllib.request.urlopen(url, timeout=60) as response:
            data = response.read()
    if hashlib.sha256(data).hexdigest() != CHECKSUMS[target]:
        raise RuntimeError(f"SHA-256 mismatch for {asset}. Remove the cached archive before retrying.")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
        member = bundle.getmember("gitleaks")
        if not member.isfile():
            raise RuntimeError("Release archive lacks a regular gitleaks executable")
        stream = bundle.extractfile(member)
        assert stream is not None
        binary = stream.read()
    executable = cache / f"gitleaks-{VERSION}-{target}"
    if not archive.exists() or not executable.is_file() or executable.read_bytes() != binary:
        with tempfile.TemporaryDirectory(dir=cache) as staging:
            if not archive.exists():
                staged_archive = Path(staging) / archive.name
                staged_archive.write_bytes(data)
                staged_archive.replace(archive)
            staged_binary = Path(staging) / executable.name
            staged_binary.write_bytes(binary)
            staged_binary.chmod(0o755)
            staged_binary.replace(executable)
    return executable


def run(command: list[str | Path], cwd: Path, *,
        accepted: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    proc = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode not in accepted:
        raise RuntimeError(f"{Path(command[0]).name} {command[1]} exited {proc.returncode}")
    return proc


def baseline_detector(revision: str) -> types.ModuleType:
    """Load the baseline's own detector using the current Gate diff parser."""
    source = f"{revision}:src/skilllayer/runner/core.py"
    contents = run(["git", "show", source], ROOT).stdout
    module = types.ModuleType("skilllayer.runner._secrets_baseline")
    with patch.dict(sys.modules, {module.__name__: module}):
        exec(compile(contents, source, "exec"), module.__dict__)
    return module


def added_line_numbers(diff: str) -> set[int]:
    # A zero-context hunk's head range contains exactly the added lines.
    added = set()
    for line in diff.splitlines():
        match = ADDED_HUNK.match(line)
        if match:
            first = int(match[1])
            added.update(range(first, first + int(match[2] or 1)))
    return added


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def measure(executable: Path, seed: int, scratch: Path, *, original_corpus: bool = False,
            include_config_cases: bool = True) -> list[dict]:
    repo = scratch / "repo"
    repo.mkdir()
    projection = scratch / "added"
    projection.mkdir()
    if run([executable, "version"], scratch).stdout.strip() != VERSION:
        raise RuntimeError(f"Expected gitleaks {VERSION}")
    corpus = cases(seed, include_noise_cases=not original_corpus, include_config_cases=include_config_cases)
    run(["git", "init", "-q", "--template="], repo)
    for case in corpus:
        write(repo / case.id / case.path, case.base)
    run(["git", "add", "-f", "--", "."], repo)
    base = run(["git", "write-tree"], repo).stdout.strip()
    for case in corpus:
        write(repo / case.id / case.path, case.head)
    run(["git", "add", "-f", "--", "."], repo)

    rows = {}
    for case in corpus:
        path = f"{case.id}/{case.path}"
        diff = run(["git", "-c", "core.quotepath=false", "diff", "--cached", "-U0", "--no-color",
                    "--no-renames", "--no-ext-diff", base, "--", path], repo).stdout
        added = added_line_numbers(diff)
        if case.target not in added:
            raise RuntimeError(f"Target line was missing from the diff in {case.id}")
        write(projection / path, "".join(
            line if index in added else "\n"
            for index, line in enumerate(case.head.splitlines(keepends=True), 1)
        ))
        # Reuse the production parser with real Git hunks and a synthetic log
        # header. The scratch repo needs only a Git index and tree, no commits.
        git_log = subprocess.CompletedProcess([], 0, "\x1fcommit " + "0" * 40 + "\n" + diff, "")
        with patch.object(gate, "_git", return_value=git_log):
            result = gate.check_added_secrets(repo, base, "synthetic")
        if result["status"] not in {gate.PASSED, gate.FAILED} or result["added_lines_scanned"] != len(added):
            raise RuntimeError(f"Gate could not verify added lines in {case.id}")
        rows[path] = {
            "case": case.id,
            "group": case.group,
            "expected": case.positive,
            "gate": sorted({item["pattern"] for item in result["findings"]
                            if not case.positive or item["line"] == case.target}),
            "gitleaks": [],
        }

    report = scratch / "redacted.json"
    proc = run([executable, "dir", "added", "--redact=100", "--no-banner", "--exit-code=23",
                "--report-format=json", "--report-path", report], scratch, accepted=(0, 23))
    findings = json.loads(report.read_text(encoding="utf-8")) or []
    if bool(findings) != (proc.returncode == 23):
        raise RuntimeError("Gitleaks findings and exit status disagree")
    targets = {case.id: case.target for case in corpus}
    for finding in findings:
        path = Path(finding["File"])
        if path.is_absolute():
            path = path.relative_to(projection)
        else:
            path = path.relative_to("added")
        row = rows[path.as_posix()]
        if not row["expected"] or finding["StartLine"] <= targets[row["case"]] <= finding["EndLine"]:
            row["gitleaks"].append(finding["RuleID"])
    for row in rows.values():
        row["gitleaks"] = sorted(set(row["gitleaks"]))
    return list(rows.values())


def metrics(rows: list[dict]) -> dict:
    positives = [row for row in rows if row["expected"]]
    negatives = [row for row in rows if not row["expected"]]
    return {
        "positives": len(positives),
        "negatives": len(negatives),
        **{tool: {"true_positives": sum(bool(row[tool]) for row in positives),
                  "false_positives": sum(bool(row[tool]) for row in negatives)}
           for tool in ("gate", "gitleaks")},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--baseline", action="store_true", help="Use the baseline revision's detector")
    parser.add_argument("--baseline-revision", default=BASELINE, help=f"Baseline revision (default {BASELINE})")
    corpus_options = parser.add_mutually_exclusive_group()
    corpus_options.add_argument("--original-corpus", action="store_true", help="Score only the original 129 cases")
    corpus_options.add_argument("--noise-corpus", action="store_true", help="Score the 143 cases before config expansion")
    parser.add_argument("--output", type=Path, required=True, help="Write sanitized JSON metrics and case outcomes")
    args = parser.parse_args()
    executable = pinned_gitleaks()
    if args.baseline:
        baseline = baseline_detector(args.baseline_revision)
        detector = {"_SECRET_PATTERNS": baseline._SECRET_PATTERNS,
                    "_is_test_fixture_path": baseline._is_test_fixture_path}
    else:
        detector = {}
    with patch.multiple(gate, **detector) if detector else contextlib.nullcontext():
        with tempfile.TemporaryDirectory(prefix="skilllayer-secrets-") as tmp:
            rows = measure(executable, args.seed, Path(tmp), original_corpus=args.original_corpus,
                           include_config_cases=not args.noise_corpus)
    groups = sorted({row["group"] for row in rows})
    report = {
        "baseline_revision": args.baseline_revision,
        "detector": "baseline" if args.baseline else "working tree",
        "gitleaks_version": VERSION,
        "seed": args.seed,
        "total": metrics(rows),
        "groups": {group: metrics([row for row in rows if row["group"] == group]) for group in groups},
        "cases": rows,
    }
    write(args.output, json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["total"]))


if __name__ == "__main__":
    main()
