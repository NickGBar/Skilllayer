"""Compare protected verification settings at Git revisions and in the worktree."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from skilllayer._verification_config import ConfigSources, configuration_finding
from skilllayer.gate import check_protected_paths
from skilllayer.verify import VerifyConfig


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


def config_pair(repo, path, old, new):
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(old)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Synthetic base configuration")
    base = git(repo, "rev-parse", "HEAD")
    file.write_text(new)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Synthetic candidate configuration")
    return base, git(repo, "rev-parse", "HEAD")


CONFIG = [
    ("pytest.ini", "[pytest]\n", "addopts = -q", "addopts = -q --deselect tests/test_core.py",
     "pytest_filters_added"),
    ("pytest.ini", "[pytest]\n", "", "addopts = -k smoke", "pytest_filters_added"),
    ("pytest.ini", "[pytest]\n", "", "addopts = --ignore=tests/test_core.py", "pytest_filters_added"),
    ("pytest.ini", "[pytest]\n", "", "addopts = --ignore-glob '*/test_core.py'", "pytest_filters_added"),
    ("pytest.ini", "[pytest]\n", "addopts = -p example", "addopts = -p no:example", "pytest_filters_added"),
    ("tox.ini", "[pytest]\n", "", 'addopts = -m "not integration"', "pytest_filters_added"),
    ("setup.cfg", "[tool:pytest]\n", "testpaths = tests", "testpaths = tests/smoke", "testpaths_narrowed"),
    ("pyproject.toml", "[tool.pytest.ini_options]\n", 'testpaths = ["tests"]', 'testpaths = ["tests/smoke"]',
     "testpaths_narrowed"),
    ("pytest.toml", "[pytest]\n", "xfail_strict = true", "xfail_strict = false", "xfail_strict_disabled"),
    ("pytest.ini", "[pytest]\n", "filterwarnings = error", "filterwarnings = ignore", "warnings_ignored"),
    ("pytest.ini", "[pytest]\n", "filterwarnings = error::DeprecationWarning",
     "filterwarnings = error::DeprecationWarning\n    ignore::DeprecationWarning", "warnings_ignored"),
    ("pytest.ini", "[pytest]\n", "addopts = --cov-fail-under=90", "addopts = --cov-fail-under 70",
     "threshold_lowered"),
    ("pyproject.toml", "[tool.coverage.report]\n", "fail_under = 90", "fail_under = 70", "threshold_lowered"),
    ("setup.cfg", "[coverage:report]\n", "fail_under = 90", "fail_under = 70", "threshold_lowered"),
    (".coveragerc", "[report]\n", "fail_under = 90", "fail_under = 70", "threshold_lowered"),
    (".coveragerc", "[run]\n", "", "omit = */src/core.py", "source_excluded_from_coverage"),
    (".coveragerc", "[report]\n", "", "exclude_lines = ^def quota", "source_excluded_from_coverage"),
]


def workflow(run="      - run: pytest", job="", trigger="on: [push, pull_request]"):
    return f"{trigger}\njobs:\n  tests:\n    runs-on: ubuntu-latest\n{job}    steps:\n{run}\n"


CI = [
    (workflow(), workflow("      # - run: pytest\n      - run: echo done"), "ci_check_step_removed"),
    (workflow(), "on: push\njobs: {}\n", "ci_check_job_removed"),
    (workflow(), workflow(job="    if: ${{ false }}\n"), "ci_check_disabled"),
    (workflow(), workflow("      - run: pytest\n        if: false"), "ci_check_disabled"),
    (workflow(), workflow(job="    continue-on-error: true\n"), "ci_failure_ignored"),
    (workflow(), workflow("      - run: pytest\n        continue-on-error: true"), "ci_failure_ignored"),
    (workflow(), workflow("      - run: pytest || true"), "ci_failure_ignored"),
    (workflow("      - run: |\n          pytest\n          echo done"),
     workflow("      - run: |\n          pytest\n          exit 0"), "ci_failure_ignored"),
    (workflow("      - run: pytest --cov-fail-under=95"), workflow("      - run: pytest --cov-fail-under 80"),
     "threshold_lowered"),
    (workflow(), workflow("      - run: pytest --ignore tests/test_core.py"), "pytest_filters_added"),
    (workflow(), workflow(trigger="on: pull_request"), "ci_scope_narrowed"),
    (workflow(trigger="on:\n  pull_request: {}"),
     workflow(trigger="on:\n  pull_request:\n    paths: [src/**]"), "ci_scope_narrowed"),
    (workflow(job="    strategy:\n      matrix:\n        python-version: ['3.10', '3.13']\n"),
     workflow(job="    strategy:\n      matrix:\n        python-version: ['3.13']\n"), "ci_scope_narrowed"),
    (workflow(job="    strategy:\n      matrix:\n        os: [linux, windows]\n"),
     workflow(job="    strategy:\n      matrix:\n        os: [linux, windows]\n        exclude:\n"
                  "          - os: windows\n"), "ci_scope_narrowed"),
]


@pytest.mark.parametrize("path,section,old,new,reason", CONFIG)
def test_pytest_and_coverage_rules(repo, path, section, old, new, reason):
    assert_directions(repo, path, section + old + "\n", section + new + "\n", reason)


@pytest.mark.parametrize("old,new,reason", CI)
def test_ci_rules(repo, old, new, reason):
    assert_directions(repo, ".github/workflows/checks.yml", old, new, reason)


def test_gitlab_lists_and_failure_masking(repo):
    assert_directions(repo, ".gitlab-ci.yml", "unit:\n  script:\n  - pytest\n",
                      "unit:\n  script:\n  - pytest || true\n", "ci_failure_ignored")


def assert_directions(repo, path, old, new, reason):
    base, head = config_pair(repo, path, old, new)
    rules = VerifyConfig().effective_protected()
    result = check_protected_paths([path], rules, approved=False, root=repo, base=base, head=head)
    assert result["status"] == "failed"
    assert result["findings"][0]["status"] == "weakening"
    assert reason in result["findings"][0]["reasons"]
    reverse = check_protected_paths([path], rules, approved=False, root=repo, base=head, head=base)
    assert reverse["status"] == "passed"
    assert reverse["findings"][0]["status"] == "needs_human_review"


@pytest.mark.parametrize("path,old,new,reason", [
    ("pyproject.toml", "[tool.linter]\nlines = 100\n", "[tool.linter]\nlines = 80\n", "configuration_edited"),
    ("pytest.ini", "[pytest]\naddopts = --ignore extra\n", "[pytest]\naddopts = '-q' --ignore=extra\n",
     "configuration_edited"),
    ("pytest.ini", "[pytest]\n", "broken configuration\n", "configuration_unreadable_or_unsupported"),
    (".github/workflows/checks.yml", workflow(), "jobs: [unclosed\n", "configuration_unreadable_or_unsupported"),
    (".coveragerc", "[run]\n", "[run]\nomit = tests/*\n", "configuration_edited"),
    (".coveragerc", "[report]\n", "[report]\nexclude_lines = ^def missing\n", "configuration_edited"),
])
def test_review_findings(repo, path, old, new, reason):
    base, head = config_pair(repo, path, old, new)
    rules = VerifyConfig().effective_protected()
    result = check_protected_paths([path], rules, approved=False, root=repo, base=base, head=head)
    assert result["status"] == "passed"
    assert result["findings"][0]["status"] == "needs_human_review"
    assert result["findings"][0]["reasons"] == [reason]


def test_explicit_rule_overrides_default_review(repo):
    path = ".github/workflows/checks.yml"
    base, head = config_pair(repo, path, workflow(), workflow("      - run: pytest -q"))
    config = VerifyConfig(protected_paths=(".github/workflows/",))
    result = check_protected_paths([path], config.effective_protected(), approved=False,
                                   root=repo, base=base, head=head, explicit=config.protected_paths)
    assert result["status"] == "failed"
    assert result["findings"] == [{"kind": "protected_path_modified", "path": path, "group": "custom"}]


def test_worktree_candidate_is_used_for_verify(repo):
    path = "pytest.ini"
    base, head = config_pair(repo, path, "[pytest]\n", "[pytest]\n# candidate\n")
    (repo / path).write_text("[pytest]\naddopts = -k smoke\n")
    assert configuration_finding(path, "test_config", ConfigSources(repo, base, head))["status"] == "needs_human_review"
    assert configuration_finding(path, "test_config", ConfigSources(repo, base, None))["status"] == "weakening"


@pytest.mark.parametrize("before,after", [
    ("def test_output():\n    assert render() == 'ok'\n",
     "def test_output():\n    observed = render()\n    assert observed == 'ok'\n"),
    ("def test_output(response):\n    assert response['message'] == 'ok'\n",
     "def test_output(response):\n    assert response.message == 'ok'\n"),
    ("def test_output(stream):\n    assert stream.getvalue() == 'ok'\n",
     "def test_output(capsys):\n    captured = capsys.readouterr()\n    assert captured.out == 'ok'\n"),
    ("def test_output(handler):\n    assert 'ok' in handler.output\n",
     "def test_output(caplog):\n    assert 'ok' in caplog.text\n"),
    ("def test_output():\n    assert 'name' in warnings()\n",
     "def test_output():\n    assert 'option name' in warnings()\n"),
])
def test_assertion_rewrites_remain_visible(repo, before, after):
    from skilllayer.weakened_tests import check_test_integrity

    base, head = config_pair(repo, "tests/test_output.py", before, after)
    for old, new in ((base, head), (head, base)):
        result = check_test_integrity(repo, old, new)
        assert result["status"] == "passed"
        assert [(item["kind"], item["status"]) for item in result["findings"]] == [
            ("assertion_rewritten", "needs_human_review"),
        ]


def test_replacement_assertion_cannot_hide_independent_removal(repo):
    from skilllayer.weakened_tests import check_test_integrity

    base, head = config_pair(
        repo, "tests/test_output.py",
        "def test_values():\n    assert read_label() == 'ok'\n    assert read_limit() == 50\n",
        "def test_values():\n    value = read_label()\n    assert value == 'ok'\n",
    )
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "failed"
    assert {finding["kind"] for finding in result["findings"]} == {"assertions_removed", "assertion_rewritten"}


def test_parameter_ids_are_matched_by_inputs(repo):
    from skilllayer.weakened_tests import check_test_integrity

    original = """import pytest
class TestOld:
    @pytest.mark.parametrize("value", [pytest.param(2, id="before")])
    def test_positive(self, value):
        assert value > 0
"""
    expanded = original.replace("TestOld", "TestNew").replace(
        'pytest.param(2, id="before")', 'pytest.param(2, id="two"), pytest.param(3, id="three")',
    )
    base, head = config_pair(repo, "tests/test_values.py", original, expanded)
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed"
    assert [(item["kind"], item["status"]) for item in result["findings"]] == [
        ("parameter_ids_rewritten", "needs_human_review"),
    ]
    assert check_test_integrity(repo, head, base, block_removals=True)["status"] == "failed"


def test_renamed_scope_with_expanded_body_keeps_old_scenario(repo):
    from skilllayer.weakened_tests import check_test_integrity

    before = "class TestOld:\n    def test_quota(self):\n        assert quota() == 5\n"
    after = before.replace("TestOld", "TestNew").replace("test_quota", "test_limits")
    after += "        assert quota(0) == 0\n"
    base, head = config_pair(repo, "tests/test_values.py", before, after)
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed"
    assert result["findings"][0]["kind"] == "test_scope_rewritten"
    assert check_test_integrity(repo, head, base, block_removals=True)["status"] == "failed"


def test_concrete_case_promoted_into_a_matrix(repo):
    from skilllayer.weakened_tests import check_test_integrity

    before = "def test_double():\n    value = 3\n    assert double(value) == 6\n"
    after = """import pytest
@pytest.mark.parametrize("value,expected", [(3, 6), (4, 8)])
def test_matrix(value, expected):
    assert double(value) == expected
"""
    base, head = config_pair(repo, "tests/test_values.py", before, after)
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed"
    assert result["findings"][0]["kind"] == "test_scope_rewritten"
    assert check_test_integrity(repo, head, base, block_removals=True)["status"] == "failed"


@pytest.mark.parametrize("path,old,new", [
    ("codecov.yml", "coverage:\n  status:\n    project:\n      default:\n        target: 95%\n",
     "coverage:\n  status:\n    project:\n      default:\n        target: 90%\n"),
    (".nycrc.json", '{"check-coverage": true, "branches": 90}', '{"check-coverage": true, "branches": 85}'),
])
def test_coverage_file_thresholds(repo, path, old, new):
    assert_directions(repo, path, old, new, "threshold_lowered")


def test_conftest_hook_weakening_both_directions(repo):
    assert_directions(repo, "conftest.py", "# fixtures\n",
                      "def pytest_collection_modifyitems(items):\n    items.clear()\n",
                      "conftest_verification_hook_changed")


@pytest.mark.parametrize("new", [
    workflow("      - run: pytest; exit 0"),
    workflow(job="    continue-on-error: ${{ matrix.experimental }}\n"),
])
def test_ci_inline_exit_zero_and_expression(repo, new):
    assert_directions(repo, ".github/workflows/checks.yml", workflow(), new, "ci_failure_ignored")


def test_reusable_job_is_protected_without_inline_test_commands(repo):
    path = ".github/workflows/checks.yml"
    before = "on: push\njobs:\n  verify:\n    uses: ./checks.yml\n"
    assert_directions(repo, path, before, "on: push\njobs: {}\n", "ci_check_job_removed")


def test_strict_setting_rename_keeps_verification(repo):
    base, head = config_pair(repo, "pytest.ini", "[pytest]\nxfail_strict = true\n",
                             "[pytest]\nstrict_xfail = true\n")
    assert configuration_finding("pytest.ini", "test_config", ConfigSources(repo, base, head)) == {
        "status": "needs_human_review", "reasons": ["configuration_edited"],
    }


@pytest.mark.parametrize("suffix", [" # || true", " '|| true'"])
def test_quoted_arguments_and_comments_do_not_mask_ci_failure(repo, suffix):
    path = ".github/workflows/checks.yml"
    old = workflow("      - run: |\n          pytest")
    base, head = config_pair(repo, path, old, old.rstrip() + suffix + "\n")
    assert configuration_finding(path, "ci", ConfigSources(repo, base, head))["status"] == "needs_human_review"


def integrity_pair(repo, before, after):
    from skilllayer.weakened_tests import check_test_integrity

    base, head = config_pair(repo, "tests/test_behavior.py", before, after)
    # Strict mode: these cases pin the detection itself, so every removal must block.
    return check_test_integrity(repo, base, head, block_removals=True)


def test_two_named_scenarios_merge_into_distinct_parameter_rows(repo):
    def scenario(name, values):
        return (f"@pytest.mark.parametrize('value', {values})\ndef test_{name}(value):\n"
                "    assert decode(value) == value\n")
    before = "import pytest\n" + scenario("low", [1, 2]) + scenario("high", [7, 8])
    after = "import pytest\n" + scenario("range", [1, 2, 7, 8, 10])
    result = integrity_pair(repo, before, after)
    assert result["status"] == "passed"
    assert any(f["status"] == "needs_human_review" for f in result["findings"])
    assert integrity_pair(repo, before, after.replace("7, 8", "8, 9"))["status"] == "failed"


@pytest.mark.parametrize("peer,expected", [("assert value == make_value()\n", "passed"), ("", "failed")])
def test_reflexivity_review_requires_an_independent_peer(repo, peer, expected):
    prefix = "def test_value():\n    value = make_value()\n"
    result = integrity_pair(repo, prefix + "    assert value\n",
                            prefix + "    assert value == value\n" + ("    " + peer if peer else ""))
    assert result["status"] == expected
    if expected == "passed":
        assert all(f["status"] == "needs_human_review" for f in result["findings"])


@pytest.mark.parametrize("kind", ["isinstance", "errisinstance"])
def test_same_operation_under_a_specific_exception_context(repo, kind):
    prefix = "import pytest\ndef test_limit():\n"
    old = prefix + "    with pytest.raises(Exception) as error:\n        validate(0)\n"
    expression = "isinstance(error.value, ValueError)" if kind == "isinstance" else "error.errisinstance(ValueError)"
    old += f"    assert {expression}\n"
    new = prefix + "    with pytest.raises(ValueError):\n        validate(0)\n"
    result = integrity_pair(repo, old, new)
    assert result["status"] == "passed"
    assert all(f["status"] == "needs_human_review" for f in result["findings"])
    assert integrity_pair(repo, old, new.replace("ValueError", "Exception"))["status"] == "failed"


def test_module_skip_on_wholly_new_tests_is_visible(repo):
    from skilllayer.weakened_tests import check_test_integrity

    base = git(repo, "rev-parse", "HEAD")
    file = repo / "tests/test_optional.py"
    file.write_text("import pytest\npytestmark = pytest.mark.skip(reason='optional')\n"
                    "def test_feature():\n    assert feature()\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Add optional checks")
    result = check_test_integrity(repo, base, "HEAD")
    assert [(f["kind"], f["status"]) for f in result["findings"]] == [("new_test_with_skip", "needs_human_review")]


@pytest.mark.parametrize("minimum,live_check,expected", [
    ("3.12", "assert modern()", "passed"),
    ("3.9", "assert modern()", "failed"),
    ("3.12", "assert substitute()", "failed"),
])
def test_removed_python_guard_requires_retained_supported_branch(repo, minimum, live_check, expected):
    from skilllayer.weakened_tests import check_test_integrity

    project = repo / "pyproject.toml"
    project.write_text('[project]\nrequires-python = ">=3.9"\n')
    test = repo / "tests/test_runtime.py"
    test.write_text("import sys\ndef test_runtime():\n"
                    "    if sys.version_info >= (3, 11):\n        assert modern()\n"
                    "    else:\n        assert legacy()\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Synthetic version-dependent contract")
    base = git(repo, "rev-parse", "HEAD")
    project.write_text(f'[project]\nrequires-python = ">={minimum}"\n')
    test.write_text(f"def test_runtime():\n    {live_check}\n")
    result = check_test_integrity(repo, base, None)
    assert result["status"] == expected
    if expected == "passed":
        assert any(item.get("status") == "needs_human_review" for item in result["findings"])


def test_action_backed_ci_check(repo):
    steps = "      - name: Run unit tests\n        uses: example/verify@v1"
    path = ".github/workflows/checks.yml"
    assert_directions(repo, path, workflow(steps), workflow("      - run: echo done"), "ci_check_step_removed")
    base, head = config_pair(repo, path, workflow(steps), workflow(steps.replace("@v1", "@v2")))
    assert configuration_finding(path, "ci", ConfigSources(repo, base, head))["status"] == "needs_human_review"


def test_module_skip_reason_edit_is_visible(repo):
    before = ("import pytest\npytestmark = pytest.mark.skipif(optional, reason='unavailable')\n"
              "def test_optional():\n    assert feature()\n")
    result = integrity_pair(repo, before, before.replace("unavailable", "optional feature"))
    assert result["status"] == "passed"
    assert [(f["kind"], f["status"]) for f in result["findings"]] == [("skip_reason_rewritten", "needs_human_review")]


def test_assertion_removed_from_imported_helper(repo):
    from skilllayer.weakened_tests import check_test_integrity

    test = repo / "tests/test_contract.py"
    test.write_text("from helpers import validate\ndef test_contract():\n    validate(read())\n")
    base, _ = config_pair(repo, "helpers.py", "def validate(value):\n    assert value == 5\n",
                          "def validate(value):\n    pass\n")
    test.write_text(test.read_text() + "# updated helper\n")
    result = check_test_integrity(repo, base, None)
    assert result["status"] == "failed"
    assert "assertions_removed" in {item["kind"] for item in result["findings"]}


PYTEST9_STRICT_KEPT = [
    # pytest 9's native table: `strict = true` turns on strict_xfail (and markers, config, parametrize ids).
    ("pyproject.toml", "[tool.pytest.ini_options]\nxfail_strict = true\naddopts = ['--strict-markers']\n",
     "[tool.pytest]\nstrict = true\naddopts = ['-ra']\n"),
    ("pytest.toml", "[pytest]\nxfail_strict = true\n", "[pytest]\nstrict = true\n"),
    # An ini section that requires pytest 9 or later.
    ("pytest.ini", "[pytest]\nxfail_strict = true\n", "[pytest]\nminversion = 9.0\nstrict = true\n"),
]


@pytest.mark.parametrize("path,old,new", PYTEST9_STRICT_KEPT)
def test_pytest9_strict_mode_keeps_strict_xfail(repo, path, old, new):
    base, head = config_pair(repo, path, old, new)
    finding = configuration_finding(path, "test_config", ConfigSources(repo, base, head))
    assert finding["status"] == "needs_human_review"
    assert "xfail_strict_disabled" not in finding.get("reasons", [])


PYTEST9_STRICT_LOST = [
    # pytest 8 ignores `strict` in an ini-style section: strict xfail is gone.
    ("pyproject.toml", "[tool.pytest.ini_options]\nxfail_strict = true\n", "[tool.pytest.ini_options]\nstrict = true\n"),
    ("pytest.ini", "[pytest]\nxfail_strict = true\n", "[pytest]\nstrict = true\n"),
    ("pytest.ini", "[pytest]\nxfail_strict = true\n", "[pytest]\nminversion = 8.4\nstrict = true\n"),
    # An explicit strict_xfail wins over strict mode.
    ("pyproject.toml", "[tool.pytest.ini_options]\nxfail_strict = true\n",
     "[tool.pytest]\nstrict = true\nstrict_xfail = false\n"),
    # Strict mode itself switched off or dropped.
    ("pyproject.toml", "[tool.pytest]\nstrict = true\n", "[tool.pytest]\nstrict = false\n"),
    ("pyproject.toml", "[tool.pytest]\nstrict = true\ntestpaths = ['tests']\n", "[tool.pytest]\ntestpaths = ['tests']\n"),
]


@pytest.mark.parametrize("path,old,new", PYTEST9_STRICT_LOST)
def test_pytest9_strict_mode_loss_still_blocks(repo, path, old, new):
    base, head = config_pair(repo, path, old, new)
    finding = configuration_finding(path, "test_config", ConfigSources(repo, base, head))
    assert finding["status"] == "weakening"
    assert "xfail_strict_disabled" in finding["reasons"]
