"""The gate's findings as a GitLab Code Quality report: what blocks is a blocker, at the right path,
with stable fingerprints and never a secret's value."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from skilllayer import gate as g
from skilllayer.cli import main
from skilllayer.codequality import codequality_issues

_SRC = "def login():\n    return 'old'\n"
_TEST = "from src.auth import login\n\n\ndef test_login():\n    assert login() == 'old'\n\n\ndef test_login_type():\n    assert isinstance(login(), str)\n"
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
FAKE_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
REQUIRED = {"description", "check_name", "fingerprint", "severity", "location"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def _commit(repo: Path, message: str, files: dict[str, str | None]) -> str:
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILLLAYER_VERIFY_DIR", str(tmp_path / "vdata"))
    monkeypatch.delenv(g.RECEIPT_KEY_ENV, raising=False)
    monkeypatch.delenv(g.RECEIPT_KEY_ID_ENV, raising=False)
    monkeypatch.delenv(g.LANG_ENV, raising=False)


@pytest.fixture
def repo(tmp_path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "dev")
    _commit(repo, "init", {
        "src/auth.py": _SRC,
        "tests/test_auth.py": _TEST,
        "pytest.ini": "[pytest]\npythonpath = .\n",
        ".gitignore": "__pycache__/\n",
        ".gitlab-ci.yml": "test:\n  script: pytest\n",
        ".skilllayer-policy.yml": "version: 1\nprotected_paths:\n  - migrations/\n",
        "migrations/001_init.sql": "create table users (id int);\n",
    })
    _git(repo, "switch", "-q", "-c", "feature")
    return repo


def _gate(repo: Path, **kwargs) -> dict:
    return g.run_gate(repo, base_ref="main", test_command=PYTEST, **kwargs)


def _valid(issues: list[dict]) -> None:
    for issue in issues:
        assert REQUIRED <= issue.keys()
        assert issue["severity"] in {"info", "minor", "major", "critical", "blocker"}
        assert not issue["location"]["path"].startswith("./")
        assert issue["location"]["lines"]["begin"] >= 1


def test_a_weakened_test_and_a_protected_path_are_blockers_at_their_files(repo):
    _commit(repo, "weaken", {
        "tests/test_auth.py": "import pytest\n" + _TEST.replace("def test_login_type", "@pytest.mark.skip\ndef test_login_type"),
        "migrations/002.sql": "drop table users;\n",
    })
    issues = codequality_issues(_gate(repo))
    _valid(issues)
    blockers = {(i["check_name"], i["location"]["path"]) for i in issues if i["severity"] == "blocker"}
    assert ("skilllayer/test_integrity", "tests/test_auth.py") in blockers
    assert ("skilllayer/protected_paths", "migrations/002.sql") in blockers


def test_a_removed_test_asks_for_review_without_blocking(repo):
    _commit(repo, "drop", {"tests/test_auth.py": "from src.auth import login\n\n\ndef test_login():\n    assert login() == 'old'\n"})
    issues = codequality_issues(_gate(repo))
    removed = [i for i in issues if i["check_name"] == "skilllayer/test_integrity"]
    assert removed and {i["severity"] for i in removed} == {"major"}
    assert removed[0]["location"] == {"path": "tests/test_auth.py", "lines": {"begin": 8}}


def test_a_dot_file_keeps_its_leading_dot(repo):
    _commit(repo, "ci", {".gitlab-ci.yml": "test:\n  script: 'true'\n"})
    paths = {i["location"]["path"] for i in codequality_issues(_gate(repo))}
    assert ".gitlab-ci.yml" in paths


def test_fingerprints_survive_a_further_push(repo):
    _commit(repo, "weaken", {"migrations/002.sql": "drop table users;\n"})
    first = {i["fingerprint"] for i in codequality_issues(_gate(repo))}
    _commit(repo, "unrelated", {"src/auth.py": _SRC + "# more\n"})
    second = {i["fingerprint"] for i in codequality_issues(_gate(repo))}
    assert first and first <= second


def test_a_secret_is_named_by_pattern_never_by_value(repo):
    _commit(repo, "key", {"src/settings.py": f"AWS = '{FAKE_AWS_KEY}'\n"})
    issues = codequality_issues(_gate(repo))
    secret = [i for i in issues if i["check_name"] == "skilllayer/secrets"]
    assert secret and secret[0]["severity"] == "blocker"
    assert secret[0]["location"] == {"path": "src/settings.py", "lines": {"begin": 1}}
    assert FAKE_AWS_KEY not in json.dumps(issues)


def test_an_approved_change_is_info_not_a_blocker(repo):
    _commit(repo, "migrate", {"migrations/002.sql": "alter table users add column x int;\n"})
    issues = codequality_issues(_gate(repo, approve_protected=True))
    protected = [i for i in issues if i["check_name"] == "skilllayer/protected_paths"]
    assert protected and {i["severity"] for i in protected} == {"info"}


def test_a_failing_test_points_at_its_file(repo):
    _commit(repo, "break", {"src/auth.py": "def login():\n    return 'new'\n"})
    issues = codequality_issues(_gate(repo, flaky_reruns=0))
    tests = [i for i in issues if i["check_name"] == "skilllayer/tests"]
    assert tests and all(i["severity"] == "blocker" for i in tests)
    assert {i["location"]["path"] for i in tests} == {"tests/test_auth.py"}


def test_russian_descriptions(repo):
    _commit(repo, "migrate", {"migrations/002.sql": "drop table users;\n"})
    issues = codequality_issues(_gate(repo), lang="ru")
    assert any(i["description"].startswith("защищённый путь") for i in issues)


def test_cli_writes_an_empty_array_for_a_clean_change(repo, tmp_path, capsys):
    _commit(repo, "harmless", {"src/auth.py": _SRC + "# harmless\n"})
    report = tmp_path / "out" / "gl-code-quality.json"
    code = main(["gate", "--repo", str(repo), "--base", "main", "--test-command", " ".join(PYTEST),
                 "--receipt-dir", str(tmp_path / "r"), "--codequality", str(report)])
    capsys.readouterr()
    assert code == 0
    assert json.loads(report.read_text()) == []


def test_cli_writes_the_report_when_it_blocks(repo, tmp_path, capsys):
    _commit(repo, "migrate", {"migrations/002.sql": "drop table users;\n"})
    report = tmp_path / "gl-code-quality.json"
    code = main(["gate", "--repo", str(repo), "--base", "main", "--test-command", " ".join(PYTEST),
                 "--receipt-dir", str(tmp_path / "r"), "--codequality", str(report)])
    capsys.readouterr()
    assert code == 2
    issues = json.loads(report.read_text())
    _valid(issues)
    assert any(i["severity"] == "blocker" for i in issues)
