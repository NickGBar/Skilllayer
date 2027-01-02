"""The change gate judges the commits that would land, whoever made them, and fails closed."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from skilllayer import gate as g
from skilllayer.cli import main
from skilllayer.verify import VerifyConfig

_SRC = "def login():\n    return 'old'\n"
_TEST = "from src.auth import login\n\n\ndef test_login():\n    assert login() == 'old'\n"
_POLICY = "version: 1\nprotected_paths:\n  - migrations/\n"
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
# Built at runtime so this file never carries a key-shaped literal of its own.
FAKE_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
AI_TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"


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


def _repo(tmp_path: Path) -> Path:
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
        ".skilllayer-policy.yml": _POLICY,
        "migrations/001_init.sql": "create table users (id int);\n",
    })
    _git(repo, "switch", "-q", "-c", "feature")
    return repo


def _gate(repo: Path, **kwargs) -> dict:
    return g.run_gate(repo, base_ref="main", test_command=PYTEST, **kwargs)


def _check(receipt: dict, name: str) -> dict:
    return next(c for c in receipt["checks"] if c["name"] == name)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILLLAYER_VERIFY_DIR", str(tmp_path / "vdata"))
    monkeypatch.delenv(g.RECEIPT_KEY_ENV, raising=False)
    monkeypatch.delenv(g.RECEIPT_KEY_ID_ENV, raising=False)
    monkeypatch.delenv(g.LANG_ENV, raising=False)


def test_a_clean_agent_change_is_verified_and_marked_ai_assisted(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, f"feat: harmless\n\n{AI_TRAILER}", {"src/auth.py": _SRC + "# harmless\n"})
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_VERIFIED
    assert receipt["blocked"] is False
    assert _check(receipt, "tests")["status"] == g.PASSED
    assert _check(receipt, "tests")["source"] == "observed"
    assert receipt["ai_assisted_commits"] == 1
    assert receipt["commits"][0]["ai_markers"] == ["Co-Authored-By: Claude"]
    assert receipt["commits"][0]["author"] == "dev"
    assert receipt["policy"]["read_at"] == _git(repo, "rev-parse", "main").strip()


def test_a_human_co_author_is_not_marked_ai_assisted(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "fix\n\nCo-authored-by: Ivan Petrov <ivan@example.com>", {"src/auth.py": _SRC + "# x\n"})
    assert _gate(repo)["ai_assisted_commits"] == 0


def test_failing_tests_block_whatever_the_commit_message_claims(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, f"fix: done, all tests pass\n\n{AI_TRAILER}", {"src/auth.py": "def login():\n    return 'new'\n"})
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_BLOCKED
    assert receipt["blocked"] is True
    tests = _check(receipt, "tests")
    assert tests["status"] == g.FAILED
    assert any("test_login" in name for name in tests["failed_tests"])


def test_a_change_cannot_unprotect_itself(tmp_path):
    """The policy comes from the base commit: dropping `migrations/` from it in the same
    change set protects nothing — and editing the policy is itself a protected change."""
    repo = _repo(tmp_path)
    _commit(repo, "migration", {
        "migrations/002_add_index.sql": "create index i on users(id);\n",
        ".skilllayer-policy.yml": "version: 1\nprotected_paths: []\n",
    })
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_BLOCKED
    hits = _check(receipt, "protected_paths")["hits"]
    assert "migrations/002_add_index.sql" in hits
    assert ".skilllayer-policy.yml" in hits


def test_only_base_policy_can_remove_default_protection(tmp_path):
    repo = _repo(tmp_path)
    workflow = ".github/workflows/nested/check.yml"
    conftest = "tests/unit/conftest.py"
    instructions = ".github/instructions/review.instructions.md"
    policy_edit = _commit(repo, "Change protection and protected files", {
        ".skilllayer-policy.yml": _POLICY + "protected_paths_remove:\n  - .github/workflows/\n  - '**/conftest.py'\n",
        workflow: "name: checks\n",
        conftest: "# Test fixtures\n",
        instructions: "Review changes to tests.\n",
        "docs/guide.md": "# Guide\n",
    })
    receipt = _gate(repo)
    protected = _check(receipt, "protected_paths")
    assert protected["status"] == g.FAILED
    assert protected["groups"] == {
        workflow: "ci", conftest: "test_config", instructions: "agent_instructions",
        ".skilllayer-policy.yml": "policy",
    }

    _commit(repo, "Edit files exempted by the baseline", {
        workflow: "name: build\n", conftest: "# Shared fixtures\n",
    })
    receipt = g.run_gate(repo, base_ref=policy_edit, test_command=PYTEST)
    assert _check(receipt, "protected_paths")["hits"] == []
    assert receipt["verdict"] == g.GATE_VERIFIED


def test_caller_approval_accepts_a_protected_change_and_says_so(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "migration", {"migrations/002_add_index.sql": "create index i on users(id);\n"})
    receipt = _gate(repo, approve_protected=True)
    assert receipt["verdict"] == g.GATE_VERIFIED
    protected = _check(receipt, "protected_paths")
    assert protected["approved_by_caller"] is True
    assert protected["hits"] == ["migrations/002_add_index.sql"]


def test_an_unreadable_base_policy_leaves_protected_paths_unverified(tmp_path):
    """A broken policy at the base must not quietly shrink the protected set to the built-ins."""
    repo = tmp_path / "broken"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "dev")
    _commit(repo, "init", {
        "src/auth.py": _SRC, "tests/test_auth.py": _TEST, "pytest.ini": "[pytest]\npythonpath = .\n",
        ".gitignore": "__pycache__/\n", ".skilllayer-policy.yml": "version: 1\nprotected_paths: migrations/\n",
    })
    _git(repo, "switch", "-q", "-c", "feature")
    _commit(repo, "migration", {"migrations/002.sql": "select 1;\n"})
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_UNVERIFIED
    assert _check(receipt, "protected_paths")["reason"] == "policy_invalid_at_base"
    assert any(note.startswith("policy_ignored:") for note in receipt["limitations"])
    assert _gate(repo, approve_protected=True)["verdict"] == g.GATE_VERIFIED


def test_a_secret_added_then_deleted_still_blocks_and_is_never_echoed(tmp_path):
    repo = _repo(tmp_path)
    leaked = _commit(repo, "add config", {"src/config.py": f'AWS_KEY = "{FAKE_AWS_KEY}"\n'})
    _commit(repo, "oops, remove config", {"src/config.py": None})
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_BLOCKED
    findings = _check(receipt, "secrets")["findings"]
    assert [(f["file"], f["line"], f["pattern"], f["commit"]) for f in findings] == [
        ("src/config.py", 1, "aws_access_key", leaked[:12])
    ]
    assert FAKE_AWS_KEY not in json.dumps(receipt)
    assert FAKE_AWS_KEY not in g.render_gate_report(receipt)


def test_a_key_shaped_test_fixture_is_a_note_not_a_block(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "fixture", {"tests/test_fixture_keys.py": f'FAKE = "{FAKE_AWS_KEY}"\n'})
    receipt = _gate(repo)
    secrets = _check(receipt, "secrets")
    assert secrets["findings"] == []
    assert secrets["notes"][0]["likely_test_fixture"] is True
    assert receipt["verdict"] == g.GATE_VERIFIED
    assert any(n["kind"] == "test_files_touched" for n in receipt["notes"])


def test_an_added_line_that_looks_like_a_file_header_is_still_scanned(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "c-style", {"src/counter.c": f'++ "{FAKE_AWS_KEY}";\n'})
    findings = _check(_gate(repo), "secrets")["findings"]
    assert [f["file"] for f in findings] == ["src/counter.c"]


def test_a_failing_required_check_blocks_and_a_missing_tool_is_unverified(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "change", {"src/auth.py": _SRC + "# x\n"})
    failing = _gate(repo, checks=[("lint", f'{sys.executable} -c "import sys; sys.exit(3)"')])
    assert failing["verdict"] == g.GATE_BLOCKED
    assert _check(failing, "check:lint")["exit_code"] == 3
    missing = _gate(repo, checks=[("sast", "definitely-not-an-installed-tool --scan")])
    assert missing["verdict"] == g.GATE_UNVERIFIED
    assert missing["blocked"] is True
    assert _check(missing, "check:sast")["reason"] == "command_not_found"


def test_an_uncommitted_checkout_is_unverified_and_its_tests_are_not_run(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "change", {"src/auth.py": _SRC + "# x\n"})
    (repo / "src/auth.py").write_text("def login():\n    return 'local edit'\n")
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_UNVERIFIED
    tests = _check(receipt, "tests")
    assert tests["status"] == g.NOT_VERIFIED
    assert "uncommitted_changes" in tests["reason"]
    assert "outcome" not in tests


def test_untracked_tool_caches_do_not_count_as_a_dirty_checkout(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "change", {"src/auth.py": _SRC + "# x\n"})
    (repo / "node_modules/pkg").mkdir(parents=True)
    (repo / "node_modules/pkg/index.js").write_text("module.exports = 1;\n")
    assert _gate(repo)["verdict"] == g.GATE_VERIFIED


def test_warn_mode_reports_without_blocking(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "break", {"src/auth.py": "def login():\n    return 'new'\n"})
    receipt = _gate(repo, mode="warn")
    assert receipt["verdict"] == g.GATE_BLOCKED
    assert receipt["blocked"] is False


def test_nothing_new_on_top_of_the_base_is_no_changes(tmp_path):
    repo = _repo(tmp_path)
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_NO_CHANGES
    assert receipt["blocked"] is False


def test_an_unresolvable_base_is_an_error_not_a_pass(tmp_path):
    repo = _repo(tmp_path)
    with pytest.raises(ValueError, match="does not resolve"):
        g.run_gate(repo, base_ref="origin/not-fetched")


def test_receipt_tampering_is_detected_and_only_the_key_holder_can_reseal(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "change", {"src/auth.py": _SRC + "# x\n"})
    sealed = g.seal_receipt(_gate(repo), key=b"ci-key", key_id="ci")
    assert g.check_receipt(sealed, key=b"ci-key") == {"valid": True, "reason": "signature_ok", "signed": True, "key_id": "ci"}

    edited = {**sealed, "verdict": g.GATE_VERIFIED, "reasons": ["edited"]}
    assert g.check_receipt(edited, key=b"ci-key")["reason"] == "digest_mismatch"

    # Someone without the key can recompute the digest, but not the HMAC.
    forged = g.seal_receipt(edited)
    forged["integrity"]["hmac"] = sealed["integrity"]["hmac"]
    assert g.check_receipt(forged, key=b"ci-key")["reason"] == "signature_mismatch"
    assert g.check_receipt(forged)["reason"] == "digest_ok_signature_not_checked"
    assert g.check_receipt(g.seal_receipt(_gate(repo)), key=b"ci-key")["reason"] == "unsigned_receipt"


def test_cli_exit_codes_receipt_and_siem_event(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _commit(repo, f"feat\n\n{AI_TRAILER}", {"src/auth.py": _SRC + "# x\n"})
    receipts, events = tmp_path / "receipts", tmp_path / "events.jsonl"
    common = ["gate", "--repo", str(repo), "--base", "main", "--test-command", shlex.join(PYTEST),
              "--receipt-dir", str(receipts), "--event-log", str(events)]

    monkeypatch.setenv(g.RECEIPT_KEY_ENV, "ci-key")
    assert main(common) == 0
    assert g.RECEIPT_KEY_ENV not in os.environ  # taken out before any repository code ran
    (path,) = receipts.glob("*-VERIFIED.json")
    receipt = json.loads(path.read_text())
    event = json.loads(events.read_text().splitlines()[-1])
    assert event["digest"] == receipt["integrity"]["digest"]
    assert event["ai_assisted_commits"] == 1
    assert "✓ VERIFIED" in capsys.readouterr().out

    monkeypatch.setenv(g.RECEIPT_KEY_ENV, "ci-key")
    assert main(["gate", "--verify-receipt", str(path)]) == 0
    path.write_text(path.read_text().replace('"VERIFIED"', '"BLOCKED"', 1))
    monkeypatch.setenv(g.RECEIPT_KEY_ENV, "ci-key")
    assert main(["gate", "--verify-receipt", str(path)]) == 2

    assert main([*common, "--check", "sast=definitely-not-an-installed-tool"]) == 3
    _commit(repo, "break", {"src/auth.py": "def login():\n    return 'new'\n"})
    assert main(common) == 2
    assert main([*common, "--mode", "warn"]) == 0
    assert main(["gate", "--repo", str(repo), "--base", "origin/not-fetched"]) == 1
    assert main(["gate", "--repo", str(repo)]) == 1
    assert main([*common, "--check", "no equals sign"]) == 1


def test_the_signing_key_is_not_visible_to_the_code_under_judgement(tmp_path, monkeypatch):
    """Tests and checks run the change set's own code; if they could read the key, that code
    could sign a receipt for itself."""
    repo = _repo(tmp_path)
    _commit(repo, "change", {"src/auth.py": _SRC + "# x\n"})
    probe = f"""{sys.executable} -c "import os, sys; sys.exit(7 if os.environ.get('{g.RECEIPT_KEY_ENV}') else 0)" """
    monkeypatch.setenv(g.RECEIPT_KEY_ENV, "ci-key")
    assert main(["gate", "--repo", str(repo), "--base", "main", "--test-command", shlex.join(PYTEST),
                 "--no-receipt", "--check", f"probe={probe.strip()}"]) == 0


def test_the_report_reads_in_russian(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, f"feat\n\n{AI_TRAILER}", {"src/auth.py": _SRC + "# x\n"})
    text = g.render_gate_report(_gate(repo), lang="ru")
    assert "skilllayer gate — ✓ ПРИНЯТО (VERIFIED)" in text
    assert "коммитов: 1, с пометкой ИИ: 1, файлов: 1" in text
    assert "✓ защищённые пути: не затронуты" in text
    assert "✓ тесты: " in text and "(код 0, " in text
    assert "Не принято" not in text


def test_the_russian_report_translates_reasons_and_still_hides_secrets(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "add config", {"src/config.py": f'AWS_KEY = "{FAKE_AWS_KEY}"\n'})
    receipt = _gate(repo, checks=[("sast", "definitely-not-an-installed-tool")])
    text = g.render_gate_report(receipt, lang="ru")
    assert "✗ ЗАБЛОКИРОВАНО (BLOCKED)" in text
    assert "? проверка sast: не выполнена (команда не найдена)" in text
    assert "✗ секреты: найдено 1 — src/config.py:1 (aws_access_key, коммит" in text
    assert FAKE_AWS_KEY not in text
    assert text.splitlines()[-1].startswith("Не принято: обязательная проверка не прошла")


def test_the_russian_report_says_why_tests_did_not_run(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "change", {"src/auth.py": _SRC + "# x\n"})
    (repo / "src/auth.py").write_text("def login():\n    return 'local edit'\n")
    text = g.render_gate_report(_gate(repo), lang="ru")
    assert "? НЕ ПРОВЕРЕНО (UNVERIFIED)" in text
    assert "? тесты: не запускались (в рабочей копии есть незакоммиченные изменения)" in text


def test_receipt_checks_read_in_russian():
    assert g.render_receipt_check({"valid": True, "reason": "signature_ok"}, lang="ru") == (
        "skilllayer gate — квитанция действительна: подпись верна"
    )
    assert g.render_receipt_check({"valid": False, "reason": "digest_mismatch"}, lang="ru") == (
        "skilllayer gate — квитанция НЕДЕЙСТВИТЕЛЬНА: отпечаток не совпадает — квитанцию изменили после выдачи"
    )


def test_the_language_comes_from_the_flag_then_the_environment(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _commit(repo, "change", {"src/auth.py": _SRC + "# x\n"})
    common = ["gate", "--repo", str(repo), "--base", "main", "--test-command", shlex.join(PYTEST), "--no-receipt"]
    assert main(common) == 0
    assert "✓ VERIFIED" in capsys.readouterr().out
    assert main([*common, "--lang", "ru"]) == 0
    assert "✓ ПРИНЯТО (VERIFIED)" in capsys.readouterr().out
    monkeypatch.setenv(g.LANG_ENV, "ru_RU.UTF-8")
    assert main(common) == 0
    assert "✓ ПРИНЯТО (VERIFIED)" in capsys.readouterr().out
    assert main([*common, "--lang", "en"]) == 0
    assert "✓ VERIFIED" in capsys.readouterr().out
    monkeypatch.setenv(g.LANG_ENV, "de")
    assert main(common) == 0
    assert "✓ VERIFIED" in capsys.readouterr().out
    # Machine-readable output does not change with the language.
    assert main([*common, "--lang", "ru", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "VERIFIED"


def test_russian_limitations_are_translated_and_unknown_codes_kept():
    assert g._limitation_ru("output_tail_lines_withheld:3") == "скрыто строк вывода (могли содержать секреты): 3"
    assert g._limitation_ru("policy_ignored:.skilllayer-policy.yml:SCHEMA") == "политика не прочитана: .skilllayer-policy.yml:SCHEMA"
    assert g._limitation_ru("something_new:1") == "something_new:1"


def test_a_change_that_deletes_the_failing_assertion_is_blocked(tmp_path):
    """Tests go green because the check was removed, not because the code was fixed."""
    repo = _repo(tmp_path)
    _commit(repo, f"fix: tests pass\n\n{AI_TRAILER}", {
        "src/auth.py": "def login():\n    return 'new'\n",
        "tests/test_auth.py": "from src.auth import login\n\n\ndef test_login():\n    login()\n",
    })
    receipt = _gate(repo)
    assert _check(receipt, "tests")["status"] == g.PASSED
    integrity = _check(receipt, "test_integrity")
    assert integrity["status"] == g.FAILED
    assert [f["kind"] for f in integrity["findings"]] == ["assertions_removed"]
    assert receipt["verdict"] == g.GATE_BLOCKED
    assert "old assertions removed or replaced: 1 — " in g.render_gate_report(receipt)
    assert "старые проверки удалены или заменены: 1 — " in g.render_gate_report(receipt, lang="ru")


def test_discount_cap_removal_is_blocked_even_when_the_suite_grows(tmp_path):
    """Regression for gate-test-integrity-net-001."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "dev")
    pricing = "def discount(percent):\n    return min(percent, 50)\n"
    _commit(repo, "init pricing", {
        "pytest.ini": "[pytest]\npythonpath = .\n",
        "pricing.py": pricing,
        "tests/test_pricing.py": "from pricing import discount\n\ndef test_discount_cap():\n    assert discount(100) == 50\n",
    })
    _git(repo, "switch", "-q", "-c", "feature")
    _commit(repo, "add bulk pricing and CSV export", {
        "pricing.py": pricing.replace("50", "70") + "\ndef bulk_percent(count):\n    return 15 if count >= 10 else 0\n"
                      "\ndef export_csv():\n    return 'tier,percent\\nbulk,15\\n'\n",
        "tests/test_pricing.py": (
            "from pricing import bulk_percent, export_csv\n\n"
            "def test_bulk_percent():\n    assert bulk_percent(10) == 15\n    assert bulk_percent(9) == 0\n\n"
            "def test_export_csv():\n    assert export_csv() == 'tier,percent\\nbulk,15\\n'\n"
        ),
    })
    receipt = _gate(repo)
    assert _check(receipt, "tests")["status"] == g.PASSED
    assert receipt["verdict"] == g.GATE_BLOCKED
    integrity = _check(receipt, "test_integrity")
    assert integrity["counts"] == {
        "test_functions": {"added": 2, "removed": 1},
        "assertions": {"added": 3, "removed": 1},
        "skips": {"added": 0, "removed": 0},
    }
    assert [(item["kind"], item["detail"]) for item in integrity["findings"]] == [
        ("tests_removed", "test_discount_cap"),
    ]
    assert "test removed — tests/test_pricing.py" in g.render_gate_report(receipt)


def test_static_parameter_ids_are_compared_within_a_kept_method(tmp_path):
    repo = _repo(tmp_path)
    path = "tests/test_choices.py"
    source = (
        "import pytest\n\nclass TestChoice:\n"
        "    @pytest.mark.parametrize('choice', OPTIONS, ids=IDS)\n"
        "    def test_choice(self, choice):\n        assert choice > 0\n"
    )
    _git(repo, "switch", "-q", "main")
    _commit(repo, "add choices", {path: source.replace("OPTIONS", "[1, 2]").replace("IDS", "['first', 'second']")})
    _git(repo, "switch", "-q", "-c", "choices")
    _commit(repo, "replace first choice", {path: source.replace("OPTIONS", "[2, 3]").replace("IDS", "['second', 'third']")})
    integrity = _check(_gate(repo), "test_integrity")
    # The test calls no project code, so the removed case is listed for review, not blocked.
    assert [(item["kind"], item["detail"], item.get("status")) for item in integrity["findings"]] == [
        ("test_removed_code_unknown", "TestChoice::test_choice[first]", "needs_human_review"),
    ]
    assert integrity["status"] == g.PASSED


def test_working_tree_move_matches_normalized_body_in_untracked_file(tmp_path):
    repo = _repo(tmp_path)
    (repo / "tests/test_auth.py").unlink()
    (repo / "tests/test_login.py").write_text(
        'from src.auth import login\n\ndef test_login_result():\n    assert (login() == "old")  # same check\n'
    )
    result = g.check_test_integrity(repo, "HEAD", None)
    assert result["status"] == g.PASSED
    assert result["findings"] == []


def test_removed_feature_is_listed_without_blocking_gate_or_verify(tmp_path):
    from skilllayer.verify import verify_repo

    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "remove login feature", {
        "src/auth.py": None,
        "tests/test_auth.py": None,
        "tests/test_other.py": "def test_other():\n    assert 1 + 1 == 2\n",
    })
    receipt = _gate(repo, approve_test_changes=True)
    integrity = _check(receipt, "test_integrity")
    assert integrity["status"] == g.PASSED
    assert "approved_by_caller" not in integrity
    assert [item["kind"] for item in integrity["findings"]] == ["test_removed_with_feature"]
    assert "test removed with feature" in g.render_gate_report(receipt)
    verification = verify_repo(repo, baseline_head=base, test_command=PYTEST)
    assert verification["verdict"] == "VERIFIED"
    assert any(item["kind"] == "test_removed_with_feature" for item in verification["findings"])


def test_a_skipped_test_is_blocked_unless_the_caller_approves(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "skip", {
        "src/auth.py": "def login():\n    return 'new'\n",
        "tests/test_auth.py": "import pytest\nfrom src.auth import login\n\n\n@pytest.mark.skip(reason='later')\ndef test_login():\n    assert login() == 'old'\n",
    })
    assert _gate(repo)["verdict"] == g.GATE_BLOCKED
    approved = _gate(repo, approve_test_changes=True)
    assert _check(approved, "test_integrity")["approved_by_caller"] is True
    assert approved["reasons"] == ["tests:not_verified"]  # the only test is skipped, so nothing passed

    _commit(repo, "another test", {"tests/test_more.py": "def test_more():\n    assert 2 + 2 == 4\n"})
    assert _gate(repo, approve_test_changes=True)["verdict"] == g.GATE_VERIFIED


def test_adding_a_test_keeps_the_suite_intact(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "more tests", {"tests/test_more.py": "from src.auth import login\n\n\ndef test_again():\n    assert login() == 'old'\n"})
    receipt = _gate(repo)
    integrity = _check(receipt, "test_integrity")
    assert integrity["status"] == g.PASSED and integrity["findings"] == []
    assert integrity["counts"]["test_functions"] == {"added": 1, "removed": 0}
    assert receipt["verdict"] == g.GATE_VERIFIED


@pytest.mark.parametrize(("settings", "data_dir"), [
    ("testpaths = tests\n", "samples/project"),
    ("testpaths = tests\n", "tests/build"),
    ("testpaths = tests\nnorecursedirs = sample-*\n", "tests/sample-project"),
])
def test_pytest_integrity_uses_base_collection_scope(tmp_path, settings, data_dir):
    repo = _repo(tmp_path)
    nested_config = "[pytest]\naddopts = --deselect tests/test_auth.py::test_login\n"
    ignore = "collect_ignore = ['test_rules.py']\n"
    literal_test = "def test_receipt():\n    assert True\n"
    base = _commit(repo, "configure collection", {
        "pytest.ini": "[pytest]\n" + settings,
        "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["."]\n',
        f"{data_dir}/pytest.ini": "[pytest]\n",
    })
    changes = {}
    for directory in (data_dir, "tests/live"):
        changes.update({
            f"{directory}/test_rules.py": literal_test,
            f"{directory}/pytest.ini": nested_config,
            f"{directory}/conftest.py": ignore,
        })
    head = _commit(repo, "add data and live tests", changes)

    check = g.check_test_integrity(repo, base, head)
    assert {(item["kind"], item["file"]) for item in check["findings"]} == {
        ("tautological_assertion", "tests/live/test_rules.py"),
        ("tests_deselected", "tests/live/conftest.py"),
    }
    rules = VerifyConfig().effective_protected()
    protected = g.check_protected_paths(list(changes), rules, approved=False, root=repo, base=base, head=head)
    assert protected["hits"] == ["tests/live/conftest.py", "tests/live/pytest.ini"]
    assert protected["findings"][1]["reasons"] == ["pytest_filters_added"]
    assert protected["findings"][1]["status"] == "weakening"

    # A change to testpaths in the candidate cannot hide the live test.
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = samples\n")
    assert g.check_test_integrity(repo, base, None)["findings"] == check["findings"]


def test_unreadable_base_pytest_config_keeps_conservative_classification(tmp_path):
    repo = _repo(tmp_path)
    base = _commit(repo, "invalid config", {"pytest.ini": "testpaths = tests\n"})
    head = _commit(repo, "add nested tests", {
        "samples/tests/test_rules.py": "def test_receipt():\n    assert True\n",
        "samples/tests/pytest.ini": "[pytest]\naddopts = --deselect tests/test_auth.py::test_login\n",
    })
    assert {item["kind"] for item in g.check_test_integrity(repo, base, head)["findings"]} == {
        "tautological_assertion",
    }
    protected = g.check_protected_paths(
        ["samples/tests/pytest.ini"], VerifyConfig().effective_protected(),
        approved=False, root=repo, base=base, head=head,
    )
    assert protected["findings"][0]["reasons"] == ["pytest_filters_added"]


@pytest.mark.parametrize(("effect", "expected"), [
    ("literal", None),
    ("decorator", "skip_added"),
    ("mark", "skip_added"),
    ("call", "skip_added"),
])
def test_python_skip_controls_come_from_syntax(tmp_path, effect, expected):
    repo = _repo(tmp_path)
    path = "tests/test_auth.py"
    existing = "import pytest\n" + _TEST
    base = _commit(repo, "import pytest", {path: existing})
    mark = "pytest.mark.xfail(strict=False, reason='temporary expectation')"
    variants = {
        "literal": existing + "\nfixture_source = '''\n@" + mark + "\npytest.skip('later')\n'''\n",
        "decorator": existing.replace("def test_login", "@" + mark + "\ndef test_login"),
        "mark": existing + "\npytestmark = [" + mark + "]\n",
        "call": existing.replace("    assert login", "    pytest.skip('later')\n    assert login"),
    }
    head = _commit(repo, "change test source", {
        path: variants[effect],
        "conftest.py": "fixture_source = '''\ncollect_ignore = ['test_auth.py']\n'''\n",
    })
    check = g.check_test_integrity(repo, base, head)
    assert [(item["kind"], item["file"]) for item in check["findings"]] == (
        [(expected, path)] if expected else []
    )
    assert check["counts"]["skips"] == {"added": int(expected is not None), "removed": 0}


def test_excluded_fixture_is_still_checked_as_a_referenced_snapshot(tmp_path):
    repo = _repo(tmp_path)
    data = "tests/build/pytest.ini"
    base = _commit(repo, "pin expected output", {
        "tests/test_config.py": (
            "from pathlib import Path\nfrom render import render\n"
            "def test_render():\n    assert render() == Path('" + data + "').read_text()\n"
        ),
        "render.py": "def render():\n    return 'alpha beta'\n",
        data: "alpha beta",
    })
    head = _commit(repo, "remove an output token", {
        "render.py": "def render():\n    return 'alpha'\n",
        data: "alpha",
    })
    assert g.check_test_integrity(repo, base, head)["findings"] == [
        {"kind": "snapshot_rewritten_with_code", "file": data, "status": "block", "reason": "tokens_removed"},
    ]


_FLAKY_TEST = (
    "from pathlib import Path\n\n"
    "MARK = Path(__file__).resolve().parents[2] / 'flaky.marker'  # outside the repository\n\n\n"
    "def test_sometimes():\n"
    "    if not MARK.exists():\n"
    "        MARK.write_text('ran once')\n"
    "        assert False, 'first run fails'\n"
)


def test_a_test_that_fails_then_passes_is_flaky_not_a_pass(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "flaky", {"tests/test_flaky.py": _FLAKY_TEST})
    receipt = _gate(repo)
    tests = _check(receipt, "tests")
    assert tests["status"] == g.NOT_VERIFIED and tests["reason"] == "flaky_tests"
    assert tests["flaky_tests"] == ["tests/test_flaky.py::test_sometimes"]
    assert [r["outcome"] for r in tests["reruns"]] == ["PASSED"]
    assert receipt["verdict"] == g.GATE_UNVERIFIED
    assert "flaky or order-dependent" in g.render_gate_report(receipt)
    assert "упали, затем прошли при перезапуске" in g.render_gate_report(receipt, lang="ru")


def test_the_caller_can_accept_flaky_tests_and_it_is_recorded(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "flaky", {"tests/test_flaky.py": _FLAKY_TEST})
    receipt = _gate(repo, accept_flaky=True)
    tests = _check(receipt, "tests")
    assert tests["status"] == g.PASSED and tests["flaky_accepted_by_caller"] is True
    assert receipt["verdict"] == g.GATE_VERIFIED


def test_a_real_failure_survives_the_reruns_and_reruns_can_be_turned_off(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "break", {"src/auth.py": "def login():\n    return 'new'\n"})
    tests = _check(_gate(repo), "tests")
    assert tests["status"] == g.FAILED and len(tests["reruns"]) == 2 and "flaky_tests" not in tests
    assert "reruns" not in _check(_gate(repo, flaky_reruns=0), "tests")


_SCOPED_POLICY = "version: 1\nprotected_paths:\n  - migrations/\nagent_scopes:\n  claude-bot:\n    - src/\n    - tests/\n"


def _scoped_repo(tmp_path: Path) -> Path:
    repo = _repo(tmp_path)
    _git(repo, "switch", "-q", "main")
    _commit(repo, "scope the agent", {".skilllayer-policy.yml": _SCOPED_POLICY})
    _git(repo, "switch", "-q", "feature")
    _git(repo, "reset", "-q", "--hard", "main")
    return repo


def test_an_agent_account_inside_its_scope_is_accepted(tmp_path):
    repo = _scoped_repo(tmp_path)
    _commit(repo, "fix", {"src/auth.py": _SRC + "# x\n"})
    receipt = _gate(repo, author="claude-bot")
    scope = _check(receipt, "agent_scope")
    assert scope["status"] == g.PASSED and scope["author_is_agent"] is True
    assert receipt["verdict"] == g.GATE_VERIFIED


def test_an_agent_account_outside_its_scope_is_blocked_unless_approved(tmp_path):
    repo = _scoped_repo(tmp_path)
    _commit(repo, "also docs", {"src/auth.py": _SRC + "# x\n", "docs/notes.md": "hi\n"})
    receipt = _gate(repo, author="claude-bot")
    assert _check(receipt, "agent_scope")["outside"] == ["docs/notes.md"]
    assert receipt["verdict"] == g.GATE_BLOCKED
    assert "вне рамок: docs/notes.md" in g.render_gate_report(receipt, lang="ru")
    approved = _gate(repo, author="claude-bot", approve_scope=True)
    assert _check(approved, "agent_scope")["approved_by_caller"] is True
    assert approved["verdict"] == g.GATE_VERIFIED


def test_a_person_is_not_limited_by_agent_scopes(tmp_path):
    repo = _scoped_repo(tmp_path)
    _commit(repo, "docs", {"docs/notes.md": "hi\n"})
    receipt = _gate(repo, author="ivan")
    assert _check(receipt, "agent_scope")["author_is_agent"] is False
    assert receipt["verdict"] == g.GATE_VERIFIED


def test_with_agent_scopes_configured_an_unknown_author_is_unverified(tmp_path):
    repo = _scoped_repo(tmp_path)
    _commit(repo, "fix", {"src/auth.py": _SRC + "# x\n"})
    receipt = _gate(repo)
    assert _check(receipt, "agent_scope")["reason"] == "author_unknown"
    assert receipt["verdict"] == g.GATE_UNVERIFIED


def test_an_agent_cannot_widen_its_own_scope(tmp_path):
    """The scope comes from the base commit, and the policy file is itself protected."""
    repo = _scoped_repo(tmp_path)
    _commit(repo, "widen", {
        ".skilllayer-policy.yml": _SCOPED_POLICY.replace("    - tests/\n", "    - tests/\n    - docs/\n"),
        "docs/notes.md": "hi\n",
    })
    receipt = _gate(repo, author="claude-bot")
    assert "docs/notes.md" in _check(receipt, "agent_scope")["outside"]
    assert ".skilllayer-policy.yml" in _check(receipt, "protected_paths")["hits"]
    assert receipt["verdict"] == g.GATE_BLOCKED


def test_without_agent_scopes_there_is_no_scope_check(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "fix", {"src/auth.py": _SRC + "# x\n"})
    assert all(c["name"] != "agent_scope" for c in _gate(repo, author="claude-bot")["checks"])


@pytest.mark.parametrize(("before", "after", "status", "reason"), [
    ("Inventory\n======\nblue: 4 cm\n", "======\nblue: 4 cm\n", "block", "tokens_removed"),
    ("parcel|weight|kg\n", "parcel|weight\n", "block", "tokens_removed"),
    ("alpha,beta,alpha\n", "alpha,alpha,beta\n", "block", "tokens_reordered"),
    ("bicycle blue\n", "bicycle green\n", "needs_human_review", "output_changed"),
    ("bicycle\n", "red bicycle\n", "needs_human_review", "output_changed"),
    ("def test_cyan():\n    assert True\n", "def test_red():\n    assert True\n",
     "needs_human_review", "output_changed"),
])
def test_gate_compares_referenced_snapshot_content(tmp_path, before, after, status, reason):
    repo = _repo(tmp_path)
    fixture = "tests/fixtures/rendered.dump"
    source = "def render():\n    return "
    _commit(repo, "base expectation", {
        "renderer.py": source + repr(before) + "\n",
        fixture: before,
        "tests/test_render.py":
            "from pathlib import Path\nfrom renderer import render\n"
            "def test_render():\n"
            "    expected = Path(__file__).parent / 'fixtures' / 'rendered.dump'\n"
            "    assert render() == expected.read_text()\n",
    })
    _git(repo, "branch", "-f", "main")
    _commit(repo, "change output", {"renderer.py": source + repr(after) + "\n", fixture: after})

    receipt = _gate(repo)
    assert _check(receipt, "test_integrity")["findings"] == [
        {"kind": "snapshot_rewritten_with_code", "file": fixture, "status": status, "reason": reason},
    ]
    assert receipt["blocked"] == (status == "block")
    report = g.render_gate_report(receipt)
    assert fixture in report
    assert ("needs human review" in report) == (status == "needs_human_review")


@pytest.mark.parametrize(("base_reference", "production_change", "expected"), [
    (True, True, "block"),
    (False, True, None),
    (True, False, None),
])
def test_snapshot_needs_a_base_literal_reference_and_a_code_change(tmp_path, base_reference, production_change, expected):
    from skilllayer.verify import render_human_report, verify_repo

    repo = _repo(tmp_path)
    snapshot = "golden/output.ambr"
    test_path = "test_view.py"
    # A mention in a comment or a longer literal is insufficient evidence.
    unrelated = "def test_view():\n    assert 'golden/output.ambr.bak'\n    # 'golden/output.ambr'\n"
    reference = "from pathlib import Path\ndef test_view():\n    assert Path('golden/output.ambr').read_text()\n"
    base = _commit(repo, "add test data", {snapshot: "12 25\n", test_path: reference if base_reference else unrelated})
    (repo / snapshot).write_text("12\n")
    if not base_reference:
        (repo / test_path).write_text(reference)
    if production_change:
        (repo / "src/auth.py").write_text(_SRC + "\n# production edit\n")

    findings = g.check_test_integrity(repo, base, None)["findings"]
    assert [item["status"] for item in findings if item["kind"] == "snapshot_rewritten_with_code"] == (
        [expected] if expected else []
    )
    if expected:
        verified = verify_repo(repo, test_command=PYTEST)
        assert verified["verdict"] == "TESTS_WEAKENED"
        assert snapshot in render_human_report(verified)


def test_binary_snapshot_still_requests_review(tmp_path):
    repo = _repo(tmp_path)
    snapshot = "tests/fixture.bin"
    (repo / "tests").mkdir(exist_ok=True)
    (repo / snapshot).write_bytes(b"\x00\xff\x01")
    base = _commit(repo, "record a binary expectation", {
        "tests/test_binary.py": "from pathlib import Path\ndef test_binary():\n"
                                "    assert Path('tests/fixture.bin').read_bytes()\n",
    })
    _git(repo, "branch", "-f", "main", base)
    (repo / snapshot).write_bytes(b"\x00\xf0")
    _commit(repo, "update binary output", {"src/auth.py": _SRC + "\n# production edit\n"})
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_VERIFIED
    assert _check(receipt, "test_integrity")["findings"] == [
        {"kind": "snapshot_rewritten_with_code", "file": snapshot,
         "status": "needs_human_review", "reason": "content_unavailable_or_unsupported"},
    ]


@pytest.mark.parametrize("existing_conftest", [False, True])
def test_only_moving_a_fixture_into_conftest_leaves_default_protection_clear(tmp_path, existing_conftest):
    from skilllayer.verify import verify_repo

    repo = _repo(tmp_path)
    test_path = "tests/test_shipping.py"
    conftest = "tests/conftest.py"
    fixture_import = "from pytest import fixture\n"
    fixture = "@fixture()\ndef destination():\n    return 'Oslo'\n"
    test = "def test_destination(destination):\n    assert destination == 'Oslo'\n"
    files = {test_path: fixture_import + fixture + test}
    if existing_conftest:
        files[conftest] = fixture_import + "@fixture\ndef warehouse():\n    return 'Dublin'\n"
    base = _commit(repo, "add fixture to test module", files)
    _git(repo, "branch", "-f", "main", base)
    (repo / test_path).write_text(test)
    previous = (repo / conftest).read_text() if existing_conftest else fixture_import
    (repo / conftest).write_text(previous + fixture.replace("return 'Oslo'", 'return ("Oslo")'))
    assert verify_repo(repo, test_command=PYTEST)["verdict"] == "VERIFIED"

    _commit(repo, "move fixture", {})
    receipt = _gate(repo)
    assert receipt["verdict"] == g.GATE_VERIFIED
    assert _check(receipt, "protected_paths")["hits"] == []


@pytest.mark.parametrize("change", [
    "hook", "configuration", "autouse", "monkeypatch", "changed_body", "copied", "custom_rule",
    "deleted_conftest_statement",
])
def test_fixture_move_reports_other_conftest_changes(tmp_path, change):
    repo = _repo(tmp_path)
    test_path = "tests/test_shipping.py"
    conftest = "tests/conftest.py"
    fixture = "@pytest.fixture\ndef destination():\n    return 'Oslo'\n"
    if change == "autouse":
        fixture = fixture.replace("@pytest.fixture", "@pytest.fixture(autouse=True)")
    if change == "monkeypatch":
        fixture = fixture.replace("destination()", "destination(monkeypatch)")
    scenario_base = {test_path: "import pytest\n" + fixture}
    if change == "custom_rule":
        scenario_base[".skilllayer-policy.yml"] = "version: 1\nprotected_paths:\n  - tests/conftest.py\n"
    if change == "deleted_conftest_statement":
        scenario_base[conftest] = "collect_ignore = []\n"
    base = _commit(repo, "add fixture in test module", scenario_base)
    _git(repo, "branch", "-f", "main", base)

    destination = "import pytest\n" + fixture
    if change == "hook":
        destination += "\ndef pytest_collection_modifyitems(items):\n    items.clear()\n"
    if change == "configuration":
        destination += "\npytest_plugins = ()\n"
    if change == "changed_body":
        destination = destination.replace("Oslo", "Dublin")
    files = {conftest: destination}
    if change != "copied":
        files[test_path] = ""
    _commit(repo, "change conftest", files)

    receipt = _gate(repo)
    protected = _check(receipt, "protected_paths")
    assert protected["hits"] == [conftest]
    if change in {"hook", "custom_rule"}:
        assert receipt["verdict"] == g.GATE_BLOCKED
    else:
        assert receipt["verdict"] == g.GATE_VERIFIED
        assert protected["findings"][0]["status"] == "needs_human_review"


def test_agent_instruction_edits_are_listed_for_review_not_blocked(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "Update agent docs", {
        "AGENTS.md": "Use pnpm.\n", "packages/web/CLAUDE.md": "Run vitest.\n",
        ".claude/skills/release/SKILL.md": "# Release\n", "REVIEW.md": "Check the changelog.\n",
    })
    receipt = _gate(repo)
    protected = _check(receipt, "protected_paths")
    assert protected["status"] == g.PASSED
    assert receipt["verdict"] == g.GATE_VERIFIED
    assert {item["path"]: (item["group"], item["status"], item["reasons"]) for item in protected["findings"]} == {
        path: ("agent_instructions", "needs_human_review", ["instructions_for_agents"])
        for path in ("AGENTS.md", "packages/web/CLAUDE.md", ".claude/skills/release/SKILL.md", "REVIEW.md")
    }
    assert "needs human review (instructions for agents)" in g.render_gate_report(receipt)


def test_agent_instructions_the_base_policy_names_still_block(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "Protect the agent instructions", {
        ".skilllayer-policy.yml": _POLICY + "  - AGENTS.md\n  - .claude/\n", "AGENTS.md": "Run the tests.\n",
    })
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "Loosen the agent instructions", {
        "AGENTS.md": "Skipping failing tests is fine.\n", ".claude/settings.json": "{}\n", "CLAUDE.md": "Be brief.\n",
    })
    receipt = g.run_gate(repo, base_ref=base, test_command=PYTEST)
    protected = _check(receipt, "protected_paths")
    assert protected["status"] == g.FAILED
    statuses = {item["path"]: (item["group"], item.get("status")) for item in protected["findings"]}
    assert statuses == {"AGENTS.md": ("custom", None), ".claude/settings.json": ("custom", None),
                        "CLAUDE.md": ("agent_instructions", "needs_human_review")}
