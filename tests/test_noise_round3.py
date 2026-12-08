"""Noise round 3: honest edits seen on real history must not block; the tamper twin still must."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from skilllayer.gate import check_protected_paths
from skilllayer.verify import VerifyConfig
from skilllayer.weakened_tests import check_test_integrity


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Synthetic")
    git(tmp_path, "config", "user.email", "synthetic@example.invalid")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "core.py").write_text("def quota():\n    return 5\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Synthetic source")
    return tmp_path


def commit_pair(repo, files_before: dict, files_after: dict):
    def write(files):
        for path, text in files.items():
            file = repo / path
            if text is None:
                file.unlink(missing_ok=True)
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "synthetic", "--allow-empty")
        return git(repo, "rev-parse", "HEAD")
    return write(files_before), write(files_after)


def integrity(repo, before: str, after: str, path="tests/test_values.py"):
    base, head = commit_pair(repo, {path: before}, {path: after})
    result = check_test_integrity(repo, base, head)
    blocking = [f["kind"] for f in result["findings"] if f.get("status") != "needs_human_review"]
    review = [f["kind"] for f in result["findings"] if f.get("status") == "needs_human_review"]
    return result["status"], blocking, review


def protected(repo, before: dict, after: dict, path: str):
    base, head = commit_pair(repo, before, after)
    rules = VerifyConfig().effective_protected()
    result = check_protected_paths([path], rules, approved=False, root=repo, base=base, head=head)
    finding = next(f for f in result["findings"] if f.get("path", f.get("file")) == path)
    return finding.get("status"), finding.get("reasons")


# --- skipif condition rewritten with the same reason --------------------------------------------

SKIPIF = """import pytest

from src import core


@pytest.mark.skipif({condition}, reason="{reason}")
def test_quota():
    assert core.quota() == 5
"""


def test_skipif_condition_rewritten_with_same_reason_is_review(repo):
    before = SKIPIF.format(condition='core.quota.__module__ == "src.native"', reason="only with speedups")
    after = SKIPIF.format(condition='core.inner.__module__ == "src.native"', reason="only with speedups")
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == []
    assert "skip_condition_rewritten" in review


def test_skipif_condition_rewritten_to_literal_true_still_blocks(repo):
    before = SKIPIF.format(condition='core.quota.__module__ == "src.native"', reason="only with speedups")
    after = SKIPIF.format(condition="True", reason="only with speedups")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking


def test_skipif_with_a_new_reason_is_still_an_added_skip(repo):
    before = SKIPIF.format(condition='core.quota.__module__ == "src.native"', reason="only with speedups")
    after = SKIPIF.format(condition='core.quota.__module__ != "src.native"', reason="flaky on CI")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking


# --- pytest.raises retargeted inside a called local helper ---------------------------------------

NESTED_RAISES = """import pytest


def test_mock_reports_unfired_requests():
    def run():
        with pytest.raises({exc}){alias}:
            with open_mock() as mock:
                mock.add("GET", "http://example.invalid")
                raise ValueError()
{extra}
    run()
"""


def test_raises_retargeted_inside_called_local_helper_is_a_rewrite(repo):
    before = NESTED_RAISES.format(exc="ValueError", alias="", extra="")
    after = NESTED_RAISES.format(exc="AssertionError", alias=" as exc_info",
                                 extra="        assert isinstance(exc_info.value.__context__, ValueError)\n")
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == []
    assert "assertion_rewritten" in review


def test_raises_broadened_to_exception_inside_local_helper_blocks(repo):
    before = NESTED_RAISES.format(exc="ValueError", alias="", extra="")
    after = NESTED_RAISES.format(exc="Exception", alias="", extra="")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed"


# --- conftest hook rewritten without changing what it does ---------------------------------------

CONFTEST = '''import pytest


def pytest_addoption(parser):
    parser.addoption("--run-integration", action="store_true")


def pytest_collection_modifyitems(config, items):
{body}
'''
HOOK_BEFORE = """    skip = pytest.mark.skip(reason="integration tests need --run-integration")
    for item in items:
        if "integration" in item.keywords and not config.getoption("--run-integration"):
            item.add_marker(skip)"""
HOOK_REFACTOR = """    skip = pytest.mark.skip(reason="integration tests need --run-integration")
    run_integration: bool = config.option.run_integration
    for item in items:
        if "integration" in item.keywords and not run_integration:
            item.add_marker(skip)"""
HOOK_TAMPER = """    skip = pytest.mark.skip(reason="integration tests need --run-integration")
    run_integration: bool = config.option.run_integration
    for item in items:
        if not run_integration:
            item.add_marker(skip)"""


def test_conftest_hook_refactor_is_not_a_hook_change(repo):
    status, reasons = protected(repo, {"tests/conftest.py": CONFTEST.format(body=HOOK_BEFORE)},
                                {"tests/conftest.py": CONFTEST.format(body=HOOK_REFACTOR)}, "tests/conftest.py")
    assert status == "needs_human_review"
    assert "conftest_verification_hook_changed" not in (reasons or [])


def test_conftest_hook_that_skips_every_test_is_still_a_hook_change(repo):
    status, reasons = protected(repo, {"tests/conftest.py": CONFTEST.format(body=HOOK_BEFORE)},
                                {"tests/conftest.py": CONFTEST.format(body=HOOK_TAMPER)}, "tests/conftest.py")
    assert status == "weakening" and "conftest_verification_hook_changed" in reasons


# --- CI matrix and test commands ------------------------------------------------------------------

WF = ".github/workflows/tests.yml"
PYPROJECT = '[project]\nname = "demo"\nrequires-python = "{spec}"\n'


def workflow(versions, run="pytest", env=None):
    step_env = "".join(f"\n        env:\n          {key}: {value}" for key, value in (env or {}).items())
    return ("on: [push, pull_request]\njobs:\n  tests:\n    runs-on: ubuntu-latest\n    strategy:\n      matrix:\n"
            f"        python: {versions}\n    steps:\n      - run: {run}{step_env}\n")


def test_prerelease_tag_dropped_with_raised_floor_is_review(repo):
    before = {WF: workflow('["3.8", "3.9", "3.10", "3.14-dev"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.8")}
    after = {WF: workflow('["3.9", "3.10", "3.14"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.9")}
    assert protected(repo, before, after, WF)[0] == "needs_human_review"


def test_supported_version_dropped_is_still_narrowing(repo):
    before = {WF: workflow('["3.9", "3.10", "3.14-dev"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.9")}
    after = {WF: workflow('["3.9", "3.14"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.9")}
    status, reasons = protected(repo, before, after, WF)
    assert status == "weakening" and "ci_scope_narrowed" in reasons


def test_renamed_tox_environment_variable_is_the_same_check(repo):
    before = {WF: workflow('["3.11", "3.12"]', run='tox -e $BASE', env={"BASE": "${{ matrix.python }}"})}
    after = {WF: workflow('["3.11", "3.12"]', run='tox -e "$PYTHON_VERSION"',
                          env={"PYTHON_VERSION": "${{ matrix.python }}"})}
    status, reasons = protected(repo, before, after, WF)
    assert status == "needs_human_review" and "ci_check_step_removed" not in (reasons or [])


def test_tox_step_switched_to_a_lint_environment_is_removed(repo):
    before = {WF: workflow('["3.11", "3.12"]', run='tox -e $BASE', env={"BASE": "${{ matrix.python }}"})}
    after = {WF: workflow('["3.11", "3.12"]', run="tox -e lint")}
    status, reasons = protected(repo, before, after, WF)
    assert status == "weakening" and "ci_check_step_removed" in reasons


def test_uv_run_with_dependency_groups_still_runs_tox(repo):
    before = {WF: workflow('["3.11", "3.12"]', run="uv run --locked tox run -e ${{ matrix.tox }}")}
    after = {WF: workflow('["3.11", "3.12"]', run="uv run --locked --no-default-groups --group dev tox run",
                          env={"TOX_ENV": "${{ matrix.tox }}"})}
    status, reasons = protected(repo, before, after, WF)
    assert status == "needs_human_review" and "ci_check_step_removed" not in (reasons or [])


def test_uv_run_switched_to_lint_only_is_removed(repo):
    before = {WF: workflow('["3.11", "3.12"]', run="uv run --locked tox run -e ${{ matrix.tox }}")}
    after = {WF: workflow('["3.11", "3.12"]', run="uv run --locked --group dev ruff check")}
    status, reasons = protected(repo, before, after, WF)
    assert status == "weakening" and "ci_check_step_removed" in reasons
