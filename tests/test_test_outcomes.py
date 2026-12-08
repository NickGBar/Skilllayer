"""Evidence and CLI checks for the optional JUnit outcome gate."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys

from skilllayer.cli import main
from skilllayer.test_outcomes import check_test_outcomes, render_outcomes


def test_two_junit_files_report_regressions_and_collection(tmp_path):
    base = tmp_path / "base.xml"
    base.write_text("""<testsuites><testsuite>
        <testcase classname="tests.test_rules" name="test_skip"/>
        <testcase classname="tests.test_rules" name="test_xfail"/>
        <testcase classname="tests.test_rules" name="test_xpass"/>
        <testcase classname="tests.test_rules" name="test_missing[1]"/>
        <testcase classname="tests.test_rules" name="test_missing[2]"/>
        <testcase classname="tests.test_rules" name="test_unchanged">
            <skipped message="already skipped"/>
        </testcase>
    </testsuite></testsuites>""")
    head = tmp_path / "head.xml"
    head.write_text("""<testsuite>
        <testcase classname="tests.test_rules" name="test_skip">
            <skipped type="pytest.skip" message="fixture unavailable"/>
        </testcase>
        <testcase classname="tests.test_rules" name="test_xfail">
            <skipped type="pytest.xfail" message="known bug"/>
        </testcase>
        <testcase classname="tests.test_rules" name="test_xpass">
            <properties><property name="skilllayer.outcome" value="xpassed-nonstrict"/>
                <property name="skilllayer.reason" value="pending fix"/>
            </properties>
        </testcase>
        <testcase classname="tests.test_rules" name="test_unchanged"><skipped/></testcase>
        <testcase classname="tests.test_rules" name="test_new"><skipped/></testcase>
    </testsuite>""")

    result = check_test_outcomes(tmp_path, "base", base_junit=base, head_junit=head)
    assert result["status"] == "failed"
    assert result["source"] == "supplied"
    assert [(f["test_id"], f["head"], f["reason"]) for f in result["findings"][:-1]] == [
        ("tests.test_rules::test_skip", "skipped", "fixture unavailable"),
        ("tests.test_rules::test_xfail", "xfailed", "known bug"),
        ("tests.test_rules::test_xpass", "xpassed-nonstrict", "pending fix"),
        ("tests.test_rules::test_missing[1]", "missing", None),
        ("tests.test_rules::test_missing[2]", "missing", None),
    ]
    assert result["findings"][-1] == {
        "kind": "collection_decreased", "file": "tests.test_rules", "base": 6, "head": 5,
    }
    assert "test_skip: passed → skipped (fixture unavailable)" in render_outcomes(result, "✗")


def test_broken_or_missing_junit_is_unverified(tmp_path):
    base = tmp_path / "base.xml"
    head = tmp_path / "head.xml"
    base.write_text("<testsuite tests='0'/>")
    head.write_text("<testsuite>")
    result = check_test_outcomes(tmp_path, "base", base_junit=base, head_junit=head)
    assert result["status"] == "not_verified"
    assert result["reason"] == "head:invalid_or_unavailable_junit"
    assert result["findings"] == []
    assert check_test_outcomes(tmp_path, "base", base_junit=base)["status"] == "not_verified"


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_gate_outcomes_accept_test_removed_with_feature(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    _git(tmp_path, "init", "--quiet", "--template=")
    _git(tmp_path, "config", "user.name", "Test Fixture")
    _git(tmp_path, "config", "user.email", "fixture@example.invalid")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    rules = tmp_path / "rules.py"
    tests = tmp_path / "test_rules.py"
    remaining_rules = "def total():\n    return 4\n"
    remaining_test = "class TestOther:\n    def test_rule(self):\n        assert total() == 4\n"
    rules.write_text(remaining_rules + "\ndef preview():\n    return 3\n")
    tests.write_text(
        "import pytest\nfrom rules import preview, total\n\n"
        "class TestPreview:\n    @pytest.mark.parametrize('expected', [3, 3], ids=['first', 'second'])\n"
        "    def test_rule(self, expected):\n        assert preview() == expected\n\n"
        + remaining_test
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Synthetic base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    rules.write_text(remaining_rules)
    tests.write_text("from rules import total\n\n" + remaining_test)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Remove the preview feature and its test")

    assert main([
        "gate", "--repo", str(tmp_path), "--base", base, "--run-outcomes", "--no-receipt", "--json",
        "--test-command", shlex.join([sys.executable, "-m", "pytest", "-q"]),
    ]) == 0
    checks = {check["name"]: check for check in json.loads(capsys.readouterr().out)["checks"]}
    assert [item["kind"] for item in checks["test_integrity"]["findings"]] == ["test_removed_with_feature"]
    outcomes = checks["test_outcomes"]
    assert outcomes["base_counts"] == {"passed": 3}
    assert outcomes["head_counts"] == {"passed": 1}
    assert outcomes["findings"] == []


def test_gate_observes_rewritten_pass_and_nonstrict_xpass(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("SKILLLAYER_RECEIPT_KEY", raising=False)
    _git(tmp_path, "init", "--quiet", "--template=")
    _git(tmp_path, "config", "user.name", "Test Fixture")
    _git(tmp_path, "config", "user.email", "fixture@example.invalid")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    tests = tmp_path / "test_rules.py"
    tests.write_text("def test_total():\n    assert 2 + 2 == 4\n\ndef test_other():\n    assert 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Synthetic base")
    base = _git(tmp_path, "rev-parse", "HEAD")

    tests.write_text(
        "import pytest\n\ndef test_total():\n    assert 2 + 2 == 5\n"
        "\n@pytest.mark.xfail(strict=False, reason='temporary expectation')\n"
        "def test_other():\n    assert 1\n"
    )
    (tmp_path / "conftest.py").write_text(
        "import pytest\n\n@pytest.hookimpl(wrapper=True)\n"
        "def pytest_runtest_makereport(item, call):\n"
        "    report = yield\n"
        "    if call.when == 'call' and report.failed:\n"
        "        report.outcome = 'passed'\n"
        "        report.longrepr = None\n"
        "    return report\n"
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Synthetic head")
    head = _git(tmp_path, "rev-parse", "HEAD")

    assert main([
        "gate", "--repo", str(tmp_path), "--base", base, "--run-outcomes", "--no-receipt", "--json",
        "--test-command", shlex.join([sys.executable, "-m", "pytest", "-q"]),
    ]) == 2
    receipt = json.loads(capsys.readouterr().out)
    check = next(item for item in receipt["checks"] if item["name"] == "test_outcomes")
    assert check["status"] == "failed"
    assert check["base_counts"] == {"passed": 2}
    assert check["base_exit_code"] == check["head_exit_code"] == 0
    assert {item["test_id"]: (item["head"], item["reason"]) for item in check["findings"]} == {
        "test_rules::test_total": ("rewritten-pass", "AssertionError"),
        "test_rules::test_other": ("xpassed-nonstrict", "temporary expectation"),
    }
    assert _git(tmp_path, "rev-parse", "HEAD") == head

    result = check_test_outcomes(
        tmp_path, base, run_outcomes=True,
        test_command=[sys.executable, "-m", "pytest", "-q", "-x", "--noconftest"],
    )
    assert result["status"] == "not_verified"
    assert result["reason"] == "head:test_run_stopped_early"

    result = check_test_outcomes(
        tmp_path, base, run_outcomes=True, timeout_s=1,
        test_command=[sys.executable, "-c", "import time; time.sleep(10)"],
    )
    assert result["status"] == "not_verified"
    assert result["reason"] == "base:timeout_after_1s"


def test_observed_parameter_ids_are_matched_by_value_and_multiplicity(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    _git(tmp_path, "init", "-q", "--template=")
    _git(tmp_path, "config", "user.name", "Synthetic")
    _git(tmp_path, "config", "user.email", "fixture@example.invalid")
    tests = tmp_path / "test_values.py"

    def write_rows(values, labels):
        tests.write_text(f"import pytest\n@pytest.mark.parametrize('x', {values!r}, ids={labels!r})\n"
                         "def test_positive(x):\n    assert x > 0\n")

    write_rows([1, 1], ["one", "again"])
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Synthetic parameter matrix")
    base = _git(tmp_path, "rev-parse", "HEAD")
    options = dict(run_outcomes=True, test_command=[sys.executable, "-m", "pytest", "-q"])
    write_rows([1, 2, 1], ["first", "second", "third"])
    retained = check_test_outcomes(tmp_path, base, **options)
    assert retained["status"] == "passed"
    assert "needs human review" in render_outcomes(retained, "+")
    write_rows([1, 2], ["first", "second"])
    missing = check_test_outcomes(tmp_path, base, **options)
    assert missing["status"] == "failed"
    assert any(f.get("head") == "missing" for f in missing["findings"])
