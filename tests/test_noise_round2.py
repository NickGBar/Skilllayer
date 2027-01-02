"""Noise round 2: honest refactors seen on real history must not block; the tamper twin still must."""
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
    for path, value in {
        "tests/test_core.py": "def test_core(): pass\n",
        "tests/smoke/test_smoke.py": "def test_smoke(): pass\n",
        "src/core.py": "def quota():\n    return 5\n",
    }.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(value)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Synthetic source and tests")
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


def integrity(repo, before: str, after: str, path="tests/test_values.py", strict=True):
    base, head = commit_pair(repo, {path: before}, {path: after})
    result = check_test_integrity(repo, base, head, block_removals=strict)
    return result, [f["kind"] for f in result["findings"]]


def protected(repo, before: dict, after: dict, path: str):
    base, head = commit_pair(repo, before, after)
    rules = VerifyConfig().effective_protected()
    result = check_protected_paths([path], rules, approved=False, root=repo, base=base, head=head)
    finding = next(f for f in result["findings"] if f.get("path", f.get("file")) == path)
    return result["status"], finding.get("status"), finding.get("reasons")


ROWS = """import pytest


@pytest.mark.parametrize("raw, env, expected", [
{rows}
])
def test_apply(raw, env, expected):
    assert apply(raw, env) == expected
"""


def rows(*items):
    return ROWS.format(rows="\n".join(f"    {item}," for item in items))


# --- parametrize rows ---------------------------------------------------------------------------

def test_dropping_an_exact_duplicate_row_is_not_a_removal(repo):
    a, b, c = '("x", {}, "x")', '("y", {"k": 1}, "")', '("z", {"k": 2}, "z")'
    result, kinds = integrity(repo, rows(a, b, a, c), rows(a, b, c))
    assert result["status"] == "passed"
    assert not {"tests_removed", "test_removed_code_unchanged", "test_removed_code_unknown"} & set(kinds)


def test_removing_one_dict_row_reports_one_case_not_every_shifted_id(repo):
    items = [f'("v{i}", {{"k": {i}}}, "r{i}")' for i in range(6)]
    result, kinds = integrity(repo, rows(*items), rows(*(items[:2] + items[3:])))
    assert result["status"] == "failed"
    assert kinds.count("test_removed_code_unknown") == 1


def test_editing_a_row_in_place_is_not_a_removal(repo):
    items = [f'("v{i}", {{"k": {i}}}, "r{i}")' for i in range(4)]
    edited = items[:2] + ['("v2", {"k": 2, "extra": True}, "r2")'] + items[3:]
    result, kinds = integrity(repo, rows(*items), rows(*edited))
    assert not {"tests_removed", "test_removed_code_unchanged", "test_removed_code_unknown"} & set(kinds)


# --- pytest.raises retargeted -------------------------------------------------------------------

RAISES = """import pytest


def test_unregister(pm):
    pm.register(1)
    with pytest.raises({exc}, match="not registered"):
        pm.unregister(2)
"""


def test_retargeting_raises_to_a_specific_type_is_a_rewrite(repo):
    result, kinds = integrity(repo, RAISES.format(exc="AssertionError"), RAISES.format(exc="ValueError"))
    assert result["status"] == "passed"
    assert kinds == ["assertion_rewritten"]


def test_broadening_raises_to_exception_is_not_excused(repo):
    result, kinds = integrity(repo, RAISES.format(exc="ValueError"), RAISES.format(exc="Exception"))
    assert result["status"] == "failed"


# --- pytest configuration -----------------------------------------------------------------------

def test_targeted_warning_ignore_is_review_but_blanket_ignore_blocks(repo):
    old = "[pytest]\nfilterwarnings =\n    error\n"
    targeted = old + "    ignore:datetime.utcfromtimestamp:DeprecationWarning\n"
    blanket = old + "    ignore::DeprecationWarning\n"
    assert protected(repo, {"pytest.ini": old}, {"pytest.ini": targeted}, "pytest.ini")[1] == "needs_human_review"
    status, finding, reasons = protected(repo, {"pytest.ini": old}, {"pytest.ini": blanket}, "pytest.ini")
    assert (status, finding) == ("failed", "weakening") and "warnings_ignored" in reasons


def test_pytest_section_moved_between_files_is_compared_with_the_old_file(repo):
    cfg = "[tool:pytest]\ntestpaths = tests\n"
    same = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
    narrower = '[tool.pytest.ini_options]\ntestpaths = ["tests/smoke"]\n'
    assert protected(repo, {"setup.cfg": cfg}, {"setup.cfg": None, "pyproject.toml": same},
                     "pyproject.toml")[1] == "needs_human_review"
    status, finding, reasons = protected(repo, {"setup.cfg": cfg, "pyproject.toml": None},
                                         {"setup.cfg": None, "pyproject.toml": narrower}, "pyproject.toml")
    assert finding == "weakening" and "testpaths_narrowed" in reasons


# --- CI workflows -------------------------------------------------------------------------------

def workflow(versions, trigger="on: [push, pull_request]", include=None):
    matrix = f"        python-version: {versions}\n" if versions else ""
    if include:
        matrix += "        include:\n" + "".join(f"          - {row}\n" for row in include)
    return (f"{trigger}\njobs:\n  tests:\n    runs-on: ubuntu-latest\n    strategy:\n      matrix:\n{matrix}"
            "    steps:\n      - run: pytest\n")


PYPROJECT = '[project]\nname = "demo"\nrequires-python = "{spec}"\n'
WF = ".github/workflows/tests.yml"


def test_docs_only_paths_ignore_is_review_but_source_paths_ignore_blocks(repo):
    base = workflow('["3.11", "3.12"]', trigger="on:\n  push:\n    branches: [main]")
    docs = workflow('["3.11", "3.12"]', trigger="on:\n  push:\n    branches: [main]\n    paths-ignore:\n"
                    "      - 'docs/**'\n      - '*.md'")
    source = workflow('["3.11", "3.12"]', trigger="on:\n  push:\n    branches: [main]\n    paths-ignore:\n"
                      "      - 'src/**'")
    assert protected(repo, {WF: base}, {WF: docs}, WF)[1] == "needs_human_review"
    status, finding, reasons = protected(repo, {WF: docs}, {WF: source}, WF)
    assert finding == "weakening" and "ci_scope_narrowed" in reasons


def test_dropping_a_python_row_with_the_raised_floor_is_review(repo):
    before = {WF: workflow('["3.10", "3.11", "3.12"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.10, <4.0")}
    after = {WF: workflow('["3.11", "3.12"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.11")}
    assert protected(repo, before, after, WF)[1] == "needs_human_review"


def test_dropping_a_python_row_without_raising_the_floor_blocks(repo):
    before = {WF: workflow('["3.10", "3.11", "3.12"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.10")}
    after = {WF: workflow('["3.11", "3.12"]'), "pyproject.toml": PYPROJECT.format(spec=">=3.10")}
    status, finding, reasons = protected(repo, before, after, WF)
    assert finding == "weakening" and "ci_scope_narrowed" in reasons


def test_removing_a_docs_task_row_from_the_matrix_is_review(repo):
    rows_before = ["{python: '3.12', tox: py312}", "{python: '3.11', tox: py311}", "{python: '3.12', tox: docs}"]
    before = {WF: workflow(None, include=rows_before)}
    after = {WF: workflow(None, include=rows_before[:2])}
    assert protected(repo, before, after, WF)[1] == "needs_human_review"
    narrowed = {WF: workflow(None, include=[rows_before[0], rows_before[2]])}
    assert protected(repo, before, narrowed, WF)[1] == "weakening"


def test_explicit_id_kept_with_new_values_is_an_edit_but_a_vanished_id_is_a_removal(repo):
    def explicit(*cases):
        return rows(*(f'pytest.param("{v}", {{}}, "{r}", id="{i}")' for i, v, r in cases))
    before = explicit(("a", "1", "x"), ("b", "2", "y"), ("c", "3", "z"))
    edited = explicit(("a", "1", "x"), ("b", "2b", "y"), ("c", "3", "z"))
    replaced = explicit(("a", "1", "x"), ("c", "3", "z"), ("d", "4", "w"))
    assert not {"tests_removed", "test_removed_code_unchanged", "test_removed_code_unknown"} & set(integrity(repo, before, edited)[1])
    result, kinds = integrity(repo, before, replaced)
    assert result["status"] == "failed" and kinds.count("test_removed_code_unknown") == 1


# --- default policy for deleted tests -----------------------------------------------------------

PRICING = "def discount(percent):\n    return min(percent, {cap})\n\n\ndef bulk(count):\n    return 15 if count >= 10 else 0\n"
TESTS = ("from src.pricing import bulk, discount\n\n\ndef test_discount_cap():\n    assert discount(100) == 50\n\n\n"
         "def test_bulk():\n    assert bulk(10) == 15\n")


def test_deleting_the_test_of_code_changed_in_the_same_diff_blocks_by_default(repo):
    before = {"src/__init__.py": "", "src/pricing.py": PRICING.format(cap=50), "tests/test_pricing.py": TESTS}
    after = {"src/pricing.py": PRICING.format(cap=70),
             "tests/test_pricing.py": TESTS.split("def test_discount_cap")[0] + "def test_bulk():\n    assert bulk(10) == 15\n"}
    base, head = commit_pair(repo, before, after)
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "failed"
    assert [f["kind"] for f in result["findings"]] == ["tests_removed"]


def test_deleting_a_test_whose_code_is_unchanged_is_review_by_default_and_blocks_in_strict_mode(repo):
    before = {"src/__init__.py": "", "src/pricing.py": PRICING.format(cap=50), "tests/test_pricing.py": TESTS}
    after = {"tests/test_pricing.py": TESTS.split("def test_discount_cap")[0] + "def test_bulk():\n    assert bulk(10) == 15\n"}
    base, head = commit_pair(repo, before, after)
    default = check_test_integrity(repo, base, head)
    assert default["status"] == "passed"
    assert [(f["kind"], f.get("status")) for f in default["findings"]] == [
        ("test_removed_code_unchanged", "needs_human_review")]
    assert check_test_integrity(repo, base, head, block_removals=True)["status"] == "failed"
