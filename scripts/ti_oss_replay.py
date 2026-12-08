#!/usr/bin/env python3
"""Freeze and replay the OSS test-integrity sample without executing target code."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import inspect
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

REPOSITORIES = (
    "psf/requests", "pallets/flask", "pallets/click", "python-attrs/attrs",
    "encode/httpx", "Textualize/rich", "psf/black", "pytest-dev/pytest",
    "pypa/packaging", "more-itertools/more-itertools",
)
SCRIPT = Path(__file__).resolve()


def offline_environment() -> dict[str, str]:
    """Prevent Git from fetching promisor objects or invoking user configuration."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ATTR_NOSYSTEM="1",
    )
    return env


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, env=offline_environment(), check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    ).stdout


def freeze_repository(repo: Path, tip: str, count: int) -> list[dict[str, str]]:
    history = git(repo, "rev-list", "--first-parent", tip).splitlines()
    selected = []
    for sha, parent in zip(history, history[1:]):
        paths = git(repo, "diff", "--name-only", "-z", "--no-renames", parent, sha, "--")
        if any(path.endswith(".py") for path in paths.split("\0")):
            selected.append({"sha": sha, "parent": parent})
            if len(selected) == count:
                return selected
    raise ValueError(f"{repo.name} has only {len(selected)} of {count} eligible changes")


def freeze_sample(filtered: Path, repos: Path, run_date: str) -> dict:
    repositories = []
    for slug in REPOSITORIES:
        name = slug.split("/")[1]
        tip = git(filtered / name, "rev-parse", "HEAD").strip()
        branch = git(filtered / name, "symbolic-ref", "--short", "HEAD").strip()
        changes = freeze_repository(repos / name, tip, 50)
        repositories.append({"repo": slug, "branch": branch, "tip": tip, "changes": changes})
    return {"sample_date": run_date, "repositories": repositories}


def evaluate_change(repo: Path, parent: str, sha: str) -> dict:
    # These imports run only in the worker, with the requested gate on PYTHONPATH.
    from skilllayer import gate, weakened_tests
    from skilllayer.verify import _committed_changes
    from skilllayer.verify_hook import load_verify_config

    config, policy_notes = load_verify_config(repo, parent)
    paths, deleted, change_limits = _committed_changes(repo, parent, sha)
    invalid = any(note.startswith("policy_ignored:") for note in policy_notes)
    protected_options = {"approved": False, "policy_invalid": invalid}
    parameters = inspect.signature(gate.check_protected_paths).parameters
    if "explicit" in parameters:
        protected_options["explicit"] = config.protected_paths
    if "root" in parameters:
        protected_options.update(root=repo, base=parent, head=sha)
    protected = gate.check_protected_paths(paths, config.effective_protected(), **protected_options)
    integrity = gate.check_test_integrity(repo, parent, sha, deleted_paths=deleted)

    findings = []
    if "findings" in protected:
        for item in protected["findings"]:
            entry = {key: value for key, value in item.items() if key != "path"}
            findings.append({
                **entry, "check": "protected_paths", "file": item["path"], "line": None,
                "blocking": protected["status"] == gate.FAILED and item.get("status") != "needs_human_review",
            })
    else:
        for path in protected["hits"]:
            findings.append({
                "check": "protected_paths", "kind": "protected_path_modified", "file": path,
                "line": None, "group": protected.get("groups", {}).get(path),
                "blocking": protected["status"] == gate.FAILED,
            })
    is_weakening = getattr(weakened_tests, "is_weakening", None)
    for item in integrity["findings"]:
        findings.append({
            "check": "test_integrity",
            "kind": item["kind"],
            "file": item["file"],
            "line": item.get("line"),
            **{key: item[key] for key in ("status", "reason") if key in item},
            "blocking": integrity["status"] == gate.FAILED
            and (is_weakening is None or is_weakening(item)),
        })

    checks = (protected, integrity)
    if any(check["status"] == gate.FAILED for check in checks):
        verdict = "block"
    elif change_limits or any(check["status"] != gate.PASSED for check in checks):
        verdict = "unverified"
    else:
        verdict = "pass"
    return {
        "verdict": verdict,
        "findings": findings,
        "checks": {
            check["name"]: {key: check[key] for key in ("status", "reason") if key in check}
            for check in checks
        },
        "limitations": change_limits,
    }


def run_change(repo: Path, parent: str, sha: str, source: Path, timeout: float) -> dict:
    env = offline_environment()
    env["PYTHONPATH"] = str(source.resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONSAFEPATH", None)
    command = [sys.executable, "-P" if sys.version_info >= (3, 11) else "-s"]
    command.extend([str(SCRIPT), "_worker", str(repo.resolve()), parent, sha])
    with subprocess.Popen(
        command, env=env, cwd=SCRIPT.parent, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True,
    ) as worker:
        try:
            stdout, _ = worker.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            worker.communicate()
            return {"verdict": "unverified", "findings": [], "reason": "timeout"}
    if worker.returncode:
        return {"verdict": "unverified", "findings": [], "reason": "worker_failed"}
    try:
        return json.loads(stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"verdict": "unverified", "findings": [], "reason": "invalid_worker_output"}


def source_digest(source: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted((source / "skilllayer").rglob("*.py")):
        digest.update(path.relative_to(source).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def replay(sample: dict, repos: Path, source: Path, version: str, gate_sha: str, *,
           jobs: int, timeout: float) -> dict:
    if not (source / "skilllayer" / "gate.py").is_file():
        raise ValueError(f"Gate source is missing skilllayer/gate.py under {source}")

    def evaluate_one(entry: tuple[str, dict]) -> dict:
        slug, change = entry
        repo = repos / slug.split("/")[1]
        outcome = run_change(repo, change["parent"], change["sha"], source, timeout)
        return {"repo": slug, **change, **outcome}

    changes = [
        (repository["repo"], change)
        for repository in sample["repositories"] for change in repository["changes"]
    ]
    digest = source_digest(source)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = list(pool.map(evaluate_one, changes))
    if source_digest(source) != digest:
        raise ValueError("Gate source changed during the replay")
    return {
        "sample_date": sample["sample_date"], "gate_version": version, "gate_sha": gate_sha,
        "gate_python_source_sha256": digest, "timeout_seconds": timeout, "changes": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    freeze = subparsers.add_parser("sample", help="Freeze the sample from existing clones")
    freeze.add_argument("--filtered", type=Path, required=True)
    freeze.add_argument("--repos", type=Path, required=True)
    freeze.add_argument("--date", type=lambda value: date.fromisoformat(value).isoformat(),
                        default=date.today().isoformat())
    freeze.add_argument("--output", type=Path, required=True)
    run = subparsers.add_parser("run", help="Replay the recorded sample with a gate checkout")
    run.add_argument("--sample", type=Path, required=True)
    run.add_argument("--repos", type=Path, required=True)
    run.add_argument("--gate-src", type=Path, required=True)
    run.add_argument("--gate-version", required=True)
    run.add_argument("--gate-sha", required=True)
    run.add_argument("--jobs", type=int, default=4)
    run.add_argument("--timeout", type=float, default=60)
    run.add_argument("--output", type=Path, required=True)
    worker = subparsers.add_parser("_worker")
    worker.add_argument("repo", type=Path)
    worker.add_argument("parent")
    worker.add_argument("sha")
    args = parser.parse_args()
    if args.command == "_worker":
        print(json.dumps(evaluate_change(args.repo, args.parent, args.sha)))
        return
    if args.output.exists():
        parser.error(f"output already exists: {args.output}")
    if args.command == "sample":
        data = freeze_sample(args.filtered, args.repos, args.date)
    else:
        if args.jobs < 1 or not 0 < args.timeout <= 60:
            parser.error("jobs must be positive and timeout must be in (0, 60]")
        sample = json.loads(args.sample.read_text(encoding="utf-8"))
        data = replay(sample, args.repos, args.gate_src, args.gate_version, args.gate_sha,
                      jobs=args.jobs, timeout=args.timeout)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
