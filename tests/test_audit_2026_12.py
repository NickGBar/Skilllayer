"""Regressions from the independent audit of 2026-12-31. All repositories, keys and secrets are synthetic."""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from skilllayer import gate as g
from skilllayer import review_packet, verify
from skilllayer.context_clean import Vault, load_vault, save_vault
from skilllayer.packaging_audit import find_absolute_local_path_references
from skilllayer.runner.core import test_result_no_tests_discovered as no_tests_discovered
from skilllayer.tools.execution import ProjectTools
from skilllayer.verifier.test_runner import detect_test_count

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
FAKE_KEY = "AK" + "IA" + "0123456789ABCDEF"
OK_TEST = "def test_ok():\n    assert 2 + 2 == 4\n"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, files, message="change"):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(repo, "add", "-A", "-f")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILLLAYER_VERIFY_DIR", str(tmp_path / "vdata"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.delenv(g.RECEIPT_KEY_ENV, raising=False)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "dev")
    _git(path, "config", "user.email", "dev@example.invalid")
    _commit(path, {"app.py": "VALUE = 1\n", "test_app.py": OK_TEST})
    _git(path, "switch", "-qc", "feature")
    return path


def _check(receipt, name):
    return next(item for item in receipt["checks"] if item["name"] == name)


# --- the result must be about the commit (SL-02, SL-04)


def test_tests_that_edit_the_commit_are_not_a_verification_of_it(repo):
    _commit(repo, {"app.py": "VALUE = 2\n", "test_edit.py": (
        "from pathlib import Path\n\ndef test_ok():\n    Path('app.py').write_text('VALUE = 3\\n')\n    assert 'VALUE = 3' in Path('app.py').read_text()\n")})
    receipt = g.run_gate(repo, base_ref="main", test_command=PYTEST, checks=[("lint", f"{sys.executable} -c pass")])
    tests = _check(receipt, "tests")
    assert (tests["status"], tests["reason"], tests["changed_files"]) == (g.NOT_VERIFIED, "tracked_files_changed_during_checks", ["app.py"])
    assert _check(receipt, "check:lint")["status"] == g.NOT_VERIFIED  # it would have looked at the edited file
    assert receipt["verdict"] == g.GATE_UNVERIFIED
    assert "the run changed files of the commit: app.py" in g.render_gate_report(receipt)
    assert "запуск изменил файлы из коммита: app.py" in g.render_gate_report(receipt, lang="ru")


def test_a_required_check_that_rewrites_the_code_is_not_a_pass_and_reports_are_fine(repo):
    _commit(repo, {"app.py": "VALUE = 2\n"})
    write = "import pathlib; pathlib.Path('{}').write_text('x')"
    receipt = g.run_gate(repo, base_ref="main", test_command=PYTEST, checks=[
        ("report", f'{sys.executable} -c "{write.format("coverage.xml")}"'),
        ("format", f'{sys.executable} -c "{write.format("app.py")}"')])
    assert _check(receipt, "tests")["status"] == g.PASSED
    assert _check(receipt, "check:report")["status"] == g.PASSED
    assert _check(receipt, "check:format")["status"] == g.NOT_VERIFIED


def test_a_failing_test_that_edits_the_commit_stays_failed(repo):
    _commit(repo, {"test_app.py": "def test_ok():\n    open('app.py', 'w').write('x')\n    assert 1 == 2\n"})
    receipt = g.run_gate(repo, base_ref="main", test_command=PYTEST, flaky_reruns=0)
    assert _check(receipt, "tests")["status"] == g.FAILED


def test_a_committed_file_is_judged_even_under_skilllayers_own_directory(repo):
    head = _commit(repo, {".skilllayer/extra.py": f"KEY = '{FAKE_KEY}'\n"})
    receipt = g.run_gate(repo, base_ref="main", test_command=PYTEST)
    assert receipt["changes"]["paths"] == [".skilllayer/extra.py"]
    assert _check(receipt, "secrets")["status"] == g.FAILED
    (repo / ".skilllayer/extra.py").write_text("edited\n")
    assert g.tree_problems(repo, head) == ["uncommitted_changes"]


def test_untracked_skilllayer_state_is_still_ignored(repo):
    (repo / ".skilllayer").mkdir()
    (repo / ".skilllayer/state.json").write_text("{}")
    assert g.tree_problems(repo, _git(repo, "rev-parse", "HEAD")) == []
    assert verify.take_snapshot(repo).dirty_paths == []


def test_ignored_code_in_the_checkout_is_named_in_the_receipt(repo):
    _commit(repo, {".gitignore": "local.py\nprivate/\n.venv/\nweb/node_modules/\n*.log\n"})
    for name in ("local.py", "private/deep/conftest.py", ".venv/lib.py", "web/node_modules/a/index.js", "run.log"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("VALUE = 2\n")
    receipt = g.run_gate(repo, base_ref="main", test_command=PYTEST)
    assert receipt["verdict"] == g.GATE_VERIFIED
    assert receipt["limitations"] == ["ignored_code_files:2 (local.py, private/deep/conftest.py)"]
    assert "их скрывает .gitignore" in g.render_gate_report(receipt, lang="ru")


# --- secrets in merge commits (SL-03)


def _merge(repo, files, *branches):
    """Merge ``branches`` into feature, adding ``files`` in the merge commit itself."""
    if len(branches) == 1:
        subprocess.run(["git", "-C", str(repo), "merge", "-q", "--no-ff", "--no-commit", *branches], capture_output=True)
        return _commit(repo, files, "merge")
    _git(repo, "merge", "-q", "--no-ff", *branches)
    for name, text in files.items():
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "--no-edit")
    return _git(repo, "rev-parse", "HEAD")


def _branch(repo, name, files):
    _git(repo, "switch", "-qc", name, "main")
    _commit(repo, files, name)
    _git(repo, "switch", "-q", "feature")


@pytest.mark.parametrize("branches", [["side"], ["side", "other"]])
def test_a_secret_only_in_the_merge_commit_is_found(repo, branches):
    base = _git(repo, "rev-parse", "main")
    _commit(repo, {"ours.txt": "ours\n"})
    for name in branches:
        _branch(repo, name, {f"{name}.txt": f"{name}\n"})
    head = _merge(repo, {"only_merge.txt": f"one\nkey={FAKE_KEY}\n"}, *branches)
    result = g.check_added_secrets(repo, base, head)
    assert result["status"] == g.FAILED
    assert [(f["file"], f["line"], f["commit"]) for f in result["findings"]] == [("only_merge.txt", 2, head[:12])]


def test_a_secret_added_while_resolving_a_conflict_is_found_on_its_line(repo):
    base = _git(repo, "rev-parse", "main")
    _commit(repo, {"app.py": "A = 1\nVALUE = 'ours'\nB = 2\n"})
    _branch(repo, "side", {"app.py": "A = 1\nVALUE = 'theirs'\nB = 2\n"})
    head = _merge(repo, {"app.py": f"A = 1\nVALUE = 'ours'\nVALUE = 'theirs'\nKEY = '{FAKE_KEY}'\nB = 2\n"}, "side")
    result = g.check_added_secrets(repo, base, head)
    assert [(f["file"], f["line"]) for f in result["findings"]] == [("app.py", 4)]
    _commit(repo, {"app.py": "A = 1\n"}, "remove it again")
    assert g.check_added_secrets(repo, base, _git(repo, "rev-parse", "HEAD"))["status"] == g.FAILED


def test_merging_the_target_branch_does_not_report_what_was_already_there(repo):
    _commit(repo, {"app.py": "VALUE = 'ours'\n"})
    _git(repo, "switch", "-q", "main")
    base = _commit(repo, {"app.py": f"KEY = '{FAKE_KEY}'\n"}, "already on the target branch")
    _git(repo, "switch", "-q", "feature")
    head = _merge(repo, {"app.py": f"KEY = '{FAKE_KEY}'\nVALUE = 'ours'\n"}, "main")
    assert g.check_added_secrets(repo, base, head)["status"] == g.PASSED


# --- what counts as passing tests (SL-05, SL-08)


@pytest.mark.parametrize("body", [
    "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    pass\n",
    "import pytest\n\n@pytest.mark.xfail\ndef test_a():\n    assert 0\n",
])
def test_a_suite_where_nothing_passed_is_not_a_pass(tmp_path, body):
    (tmp_path / "test_a.py").write_text(body)
    observed = verify.observe_tests(tmp_path, test_command=PYTEST)
    assert (observed["outcome"], observed["tests_passed"], observed["exit_code"]) == ("NO_TESTS_PASSED", None, 0)


def test_unittest_skips_and_a_silent_command_are_not_a_pass(tmp_path):
    (tmp_path / "test_a.py").write_text(
        "import unittest\n\n@unittest.skip('later')\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n")
    assert verify.observe_tests(tmp_path, test_command=[sys.executable, "-m", "unittest"])["outcome"] == "NO_TESTS_PASSED"
    assert verify.observe_tests(tmp_path, test_command=[sys.executable, "-c", "pass"])["outcome"] == "NO_TESTS_PASSED"


@pytest.mark.parametrize("count", [1, 9, 10, 20, 100])
def test_any_number_of_passing_unittests_is_a_pass(tmp_path, count):
    (tmp_path / "test_n.py").write_text("import unittest\n\nclass T(unittest.TestCase):\n" + "".join(
        f"    def test_{i}(self):\n        self.assertEqual(2 + 2, 4)\n" for i in range(count)))
    observed = verify.observe_tests(tmp_path, test_command=[sys.executable, "-m", "unittest"])
    assert (observed["outcome"], observed["pass_count"]) == ("PASSED", count)


RUNNERS = {
    "jest": ("Test Suites: 1 passed, 1 total\nTests:       5 passed, 5 total\nSnapshots:   0 total\n", "PASSED", []),
    "jest all skipped": ("Test Suites: 1 skipped, 0 of 1 total\nTests:       3 skipped, 3 total\nSnapshots:   0 total\n", "NO_TESTS", []),
    "vitest": (" Test Files  1 passed (1)\n      Tests  5 passed (5)\n", "PASSED", []),
    "vitest all skipped": (" Test Files  1 skipped (1)\n      Tests  3 skipped (3)\n", "NO_TESTS", []),
    "cargo with an empty doc-test run": ("test result: ok. 7 passed; 0 failed; 0 ignored\n\nrunning 0 tests\n\ntest result: ok. 0 passed; 0 failed\n", "PASSED", []),
    "go": ("ok  \texample/x\t0.01s\n", "PASSED", ["test_count_unknown"]),
    "mocha with a pending test": ("  5 passing (10ms)\n  1 pending\n", "PASSED", ["test_count_unknown"]),
    "ExUnit with a skip": ("5 tests, 0 failures, 1 skipped\n", "PASSED", []),
    "colored pytest": ("\x1b[33m\x1b[33m\x1b[1m1 skipped\x1b[0m\x1b[33m in 0.01s\x1b[0m\x1b[0m\n", "NO_TESTS", []),
}


@pytest.mark.parametrize("name", RUNNERS)
def test_other_runners_are_read_for_what_they_say(tmp_path, name):
    text, outcome, limitations = RUNNERS[name]
    (tmp_path / "out.txt").write_text(text, encoding="utf-8")
    observed = verify.observe_tests(tmp_path, test_command=[
        sys.executable, "-c", "import sys; sys.stdout.buffer.write(open('out.txt', 'rb').read())"])
    assert observed["outcome"].startswith(outcome), observed
    assert observed["limitations"] == limitations


def test_zero_tests_is_still_recognized():
    for text in ("Ran 0 tests in 0.000s\n\nOK\n", "collected 0 items\n", "0 tests\n", "Tests: 0 total\n"):
        count = detect_test_count(text)
        assert no_tests_discovered({"stdout": text, "stderr": "", "test_count": count, "returncode": 0}), text


# --- the Stop hook's verify (SL-07)


def test_verify_does_not_call_work_verified_when_the_diff_was_too_large(repo, monkeypatch):
    monkeypatch.setattr("skilllayer.weakened_tests._MAX_DIFF_CHARS", 100)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("VALUE = 2\n" * 50)
    report = verify.verify_repo(repo, test_command=PYTEST, baseline_head=base)
    assert (report["verdict"], report["blocked"]) == ("UNVERIFIED_INTEGRITY", False)
    assert "could not be checked" in verify.render_human_report(report)
    strict = verify.verify_repo(repo, config=verify.VerifyConfig(block_on_unverified=True), test_command=PYTEST, baseline_head=base)
    assert strict["blocked"] and "diff_too_large" in verify.render_agent_message(strict, attempt=1, max_attempts=3)
    off = verify.verify_repo(repo, config=verify.VerifyConfig(block_on_weakened_tests=False), test_command=PYTEST, baseline_head=base)
    assert off["verdict"] == "VERIFIED"


def test_a_repository_without_commits_can_still_be_verified(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "test_ok.py").write_text(OK_TEST)
    assert verify.verify_repo(tmp_path, test_command=PYTEST)["verdict"] == "VERIFIED"


# --- receipts (SL-09, SL-10)


def _receipt(repo, tmp_path):
    receipt = g.seal_receipt(g.run_gate(repo, base_ref="main", test_command=PYTEST), key=b"synthetic")
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt))
    return path


@pytest.mark.parametrize("files, refused", [
    ({".skilllayer-policy.yml": "version: 1\nprotected_paths:\n  - app.py\n"}, "other_policy"),
    ({"unrelated.txt": "x\n"}, None),
])
def test_a_receipt_judged_by_an_older_policy_is_refused(repo, tmp_path, files, refused):
    head = _commit(repo, {"app.py": "VALUE = 2\n"})
    path = _receipt(repo, tmp_path)
    _git(repo, "switch", "-q", "main")
    _commit(repo, files, "the target branch moves on")
    inputs = review_packet.load_inputs(repo, "main", head, path, key=b"synthetic")
    assert (inputs.refused, inputs.receipt is None) == (refused, refused is not None)
    if refused:
        for lang, text in (("en", "issued under another policy"), ("ru", "по другой политике")):
            assert text in review_packet.make_packet(repo, "main", head, path, lang=lang, key=b"synthetic")


def test_the_json_output_of_the_cli_is_a_valid_receipt(repo, tmp_path):
    _commit(repo, {"app.py": "VALUE = 2\n"})
    env = {**os.environ, g.RECEIPT_KEY_ENV: "synthetic"}
    for extra in (["--no-receipt"], ["--receipt-dir", str(tmp_path / "out")]):
        run = subprocess.run([sys.executable, "-m", "skilllayer", "gate", "--repo", str(repo), "--base", "main", "--json",
                              "--test-command", " ".join(PYTEST), *extra], capture_output=True, text=True, env=env)
        saved = tmp_path / "saved.json"
        saved.write_text(run.stdout)
        checked = subprocess.run([sys.executable, "-m", "skilllayer", "gate", "--verify-receipt", str(saved), "--json"],
                                 capture_output=True, text=True, env=env)
        assert (checked.returncode, json.loads(checked.stdout)["reason"]) == (0, "signature_ok")


def test_the_key_name_cannot_be_changed_and_older_receipts_stay_valid():
    sealed = g.seal_receipt({"kind": "skilllayer.gate"}, key=b"synthetic", key_id="ci")
    assert g.check_receipt(sealed, key=b"synthetic")["key_id"] == "ci"
    sealed["integrity"]["hmac"]["key_id"] = "other"
    for key in (b"synthetic", None):
        assert g.check_receipt(sealed, key=key) == {"valid": False, "reason": "key_id_mismatch"}
    del sealed["signing_key_id"]
    assert g.check_receipt(sealed)["reason"] == "digest_mismatch"
    old = {"kind": "skilllayer.gate"}  # as sealed before the key's name was signed
    sealed = g.seal_receipt(old)
    import hashlib
    import hmac
    sealed["integrity"]["hmac"] = {"alg": "HMAC-SHA256", "key_id": "ci",
                                   "value": hmac.new(b"synthetic", g._canonical(old), hashlib.sha256).hexdigest()}
    assert g.check_receipt(sealed, key=b"synthetic")["valid"]


# --- writes stay in their place (SL-06, SL-11, SL-13)


def test_a_rename_never_follows_a_link_out_of_the_project(tmp_path):
    project, outside = tmp_path / "project", tmp_path / "outside.py"
    (project / ".venv").mkdir(parents=True)
    outside.write_text("needle = 1\n")
    (project / ".venv/lib.py").write_text("needle = 1\n")
    (project / "app.py").write_text("needle = 1\n")
    (project / "out.py").symlink_to(outside)
    (project / "in.py").symlink_to(project / "app.py")
    tools = ProjectTools(project)
    assert tools.replace_token_all("needle", "thread")
    assert outside.read_text() == (project / ".venv/lib.py").read_text() == "needle = 1\n"
    assert (project / "app.py").read_text() == "thread = 1\n"
    assert (project / "in.py").is_symlink()
    assert "app.py" in str(tools.last_replace_summary) and "out.py" not in str(tools.last_replace_summary)


@pytest.mark.skipif(os.name != "posix", reason="file modes")
def test_the_vault_is_private_and_keeps_what_parallel_runs_added(tmp_path):
    stale = tmp_path / "vault.json.tmp"
    stale.write_text("old")
    stale.chmod(0o644)
    first = load_vault(tmp_path, create=True)
    vaults = [first, *(load_vault(tmp_path, create=False) for _ in range(7))]
    for number, vault in enumerate(vaults):
        vault.token("name", f"original-{number}", lambda digest, _: "t_" + digest.hex()[:12])
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda vault: save_vault(tmp_path, vault), vaults))
    assert (tmp_path / "vault.json").stat().st_mode & 0o777 == 0o600
    saved = load_vault(tmp_path, create=False)
    assert sorted(saved.reverse.values()) == [f"original-{n}" for n in range(8)]
    assert [p.name for p in tmp_path.glob("vault.json.*.tmp")] == []


def test_a_failed_vault_write_keeps_the_old_table(tmp_path, monkeypatch):
    vault = load_vault(tmp_path, create=True)
    save_vault(tmp_path, vault)
    before = (tmp_path / "vault.json").read_bytes()
    vault.token("name", "original", lambda digest, _: "t_" + digest.hex()[:12])
    monkeypatch.setattr("skilllayer.context_clean.os.fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        save_vault(tmp_path, vault)
    assert (tmp_path / "vault.json").read_bytes() == before
    assert list(tmp_path.glob("*.tmp")) == []


def test_the_packaging_audit_path_scan_runs():
    assert isinstance(find_absolute_local_path_references(), list)
