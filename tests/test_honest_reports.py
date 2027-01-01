"""What a report says when something was not checked, where a failed check points, and pinned CI examples."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from skilllayer import gate, review_comment, review_map, review_packet
from skilllayer.review_comment import _EN, _RU
from skilllayer.verify import observe_tests
from skilllayer.weakened_tests import LABELS, check_test_integrity, describe

ROOT = Path(__file__).resolve().parents[1]
QUIET = {"en": "Nothing left to point at", "ru": "Больше нечего отметить"}


def comment(lang="en", checks=None, **change):
    item = review_map.Changed("a.py", "a.py", 1, 0, "M", "code")
    found = review_map.ReviewMap([item])
    found.order = [(item, 0, [], 0)]
    for name, value in change.items():
        setattr(found, name, value)
    receipt = None if checks is None else {"checks": checks}
    return review_comment.render(review_packet.PacketInputs(
        "a" * 40, "b" * 40, "a" * 40, found, None, receipt, None if receipt else "no_receipt", False), lang).body


# --- the comment does not call an unread change quiet

@pytest.mark.parametrize("lang", ["en", "ru"])
@pytest.mark.parametrize("note", ["too_large", "failed", "no_source"])
def test_comment_says_links_were_not_computed(lang, note):
    body = comment(lang, links_note=note)
    text = review_map._RU if lang == "ru" else review_map._EN
    assert text["limits"][note] in body and QUIET[lang] not in body


@pytest.mark.parametrize("change", [{"unreadable": ["broken.py"]}, {"other_code": 2}])
def test_comment_names_files_it_could_not_read(change):
    body = comment(**change)
    assert QUIET["en"] not in body and ("`broken.py`" in body or "other languages: 2" in body)


def test_comment_is_quiet_only_when_everything_was_read():
    assert QUIET["en"] in comment() and QUIET["ru"] in comment("ru")


def test_comment_of_a_project_over_the_limit(tmp_path, monkeypatch, capsys):
    base, _ = commits(tmp_path, {"a.py": "def f():\n    return 1\n", "b.py": "from a import f\n"},
                      {"a.py": "def h():\n    return 1\n"})
    monkeypatch.setattr("skilllayer._code_links.MAX_FILES", 1)
    from skilllayer.cli import main
    assert main(["review-comment", "--repo", str(tmp_path), "--base", base, "--lang", "en"]) == 0
    out = capsys.readouterr().out
    assert "the project is too large" in out and QUIET["en"] not in out


# --- a failed check says where

def integrity(*findings):
    return {"name": "test_integrity", "status": "failed", "findings": list(findings)}


def test_comment_shows_file_line_and_reason():
    check = integrity({"kind": "assertion_weakened", "file": "tests/test_a.py", "line": 7, "count": 2},
                      {"kind": "assertion_rewritten", "file": "tests/test_a.py", "line": 9, "status": "needs_human_review"})
    assert "- `test_integrity`: assertion weakened by 2: `tests/test_a.py:7`." in comment(checks=[check])
    assert "- `test_integrity`: проверка ослаблена на 2: `tests/test_a.py:7`." in comment("ru", checks=[check])
    assert "test_a.py:9" not in comment(checks=[check])  # listed for review, not why the check failed


@pytest.mark.parametrize("lang, note", [
    ("en", "line 255 is before the change, the new checks start at line 257"),
    ("ru", "строка 255 — до изменения, новые проверки — со строки 257"),
])
def test_comment_says_which_line_is_of_the_old_file(lang, note):
    lost = {"kind": "assertions_removed", "file": "tests/test_a.py", "line": 255, "count": 1}
    check = integrity({**lost, "new_line": 257})
    labels = gate._INTEGRITY_RU if lang == "ru" else gate._INTEGRITY_EN
    assert f"`tests/test_a.py:255` ({note})." in comment(lang, checks=[check])
    assert note in gate._integrity_lines({**check, "counts": {}}, "-", labels, "integrity")  # the same words
    for strange in ("<b>", True, None):
        assert "`tests/test_a.py:255`." in comment(lang, checks=[integrity({**lost, "new_line": strange})])


@pytest.mark.parametrize("check, row", [
    ({"name": "secrets", "findings": [{"file": "a.env", "line": 3, "pattern": "x"}]}, "looks like a secret: `a.env:3`."),
    ({"name": "protected_paths", "findings": [{"kind": "protected_path_modified", "path": "ci.yml", "group": "ci"}]},
     "protected file changed: `ci.yml`."),
    ({"name": "agent_scope", "outside": ["infra/x.tf"]}, "outside the agent's scope: `infra/x.tf`."),
    ({"name": "tests", "exit_code": 1, "failed_tests": ["tests/test_a.py::test_x"]}, "failed: `tests/test_a.py::test_x`."),
    ({"name": "check:lint", "exit_code": 2}, "exit code 2."),
])
def test_comment_places_of_every_check(check, row):
    assert f"- `{check['name']}`: {row}" in comment(checks=[{**check, "status": "failed"}])


def test_comment_shows_three_places_and_counts_the_rest():
    body = comment(checks=[integrity(*({"kind": "skip_added", "file": "t.py", "line": n} for n in range(1, 6)))])
    assert "`t.py:3`" in body and "`t.py:4`" not in body and "(+2)" in body


@pytest.mark.parametrize("check", [
    {"name": "test_integrity", "findings": "text"}, {"name": "secrets", "findings": [1, None]},
    {"name": "tests", "failed_tests": [None], "exit_code": "1"}, {"name": "a`b", "exit_code": 1},
    {"name": "test_integrity", "findings": [{"kind": "<b>new</b>", "file": "t.py"}]},
    {"name": "check:x", "exit_code": True},
])
def test_comment_survives_a_strange_receipt(check):
    body = comment(checks=[{**check, "status": "failed"}])
    assert "\n- `a" not in body.split("###")[0] and "<b>" not in body


def test_comment_keeps_receipt_text_inside_code_spans():
    body = comment(checks=[{"name": "secrets", "status": "failed",
                            "findings": [{"file": "a`\n## @team <img>", "line": 1}]}])
    row = next(line for line in body.splitlines() if "looks like a secret" in line)
    assert row.count("`") == 4 and "\n## @team" not in body


# --- pytest that could not start

def commits(path, before, after):
    def git(*args):
        return subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    shas = []
    for files in (before, after):
        for name, text in files.items():
            file = path / name
            if text is None:
                file.unlink()
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "x")
        shas.append(git("rev-parse", "HEAD"))
    return shas


TEST = "def test_a():\n    assert 1 == 1\n"


def test_pytest_usage_error_is_unverified_with_its_reason(tmp_path):
    base, _ = commits(tmp_path, {"pytest.ini": "[pytest]\naddopts = --no-such-plugin-option\n", "tests/test_a.py": TEST},
                      {"a.py": "x = 1\n"})
    receipt = gate.run_gate(tmp_path, base_ref=base)
    check = next(item for item in receipt["checks"] if item["name"] == "tests")
    assert receipt["verdict"] == gate.GATE_UNVERIFIED and check["status"] == gate.NOT_VERIFIED
    assert check["verdict"] == "UNVERIFIED_ENVIRONMENT" and "--no-such-plugin-option" in check["summary"]
    assert "reruns" not in check


@pytest.mark.parametrize("command, outcome", [
    ([sys.executable, "-m", "pytest", "tests/missing.py"], "ENVIRONMENT_MISMATCH"),
    ([sys.executable, "-c", "raise SystemExit(4)"], "COMMAND_ERROR"),  # another runner's 4 means what it likes
    ([sys.executable, "-c", "print('pytest: 1 failed'); raise SystemExit(4)"], "FAILED_TESTS"),
])
def test_only_pytests_own_exit_code_four(tmp_path, command, outcome):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text(TEST)
    assert observe_tests(tmp_path, test_command=command)["outcome"] == outcome


def test_failing_and_erroring_tests_are_still_failures(tmp_path):
    (tmp_path / "test_a.py").write_text("def test_a():\n    assert 1 == 2\n")
    assert observe_tests(tmp_path, test_command=[sys.executable, "-m", "pytest", "-q"])["outcome"] == "FAILED_TESTS"


# --- sentences about removed tests and replaced checks

RUN = ("import subprocess, sys, pathlib\nP = pathlib.Path(__file__).parents[1] / 'scripts' / 'tool.py'\n\n\n"
       "def test_tool():\n    assert subprocess.run([sys.executable, str(P)]).returncode == 0\n")
LOAD = ("import importlib.util\nfrom pathlib import Path\n\nspec = importlib.util.spec_from_file_location("
        "'tool', Path(__file__).parents[1] / 'scripts/tool.py')\ntool = importlib.util.module_from_spec(spec)\n\n\n"
        "def test_tool():\n    assert tool.run() == 1\n")
IMPORT = "from cart import total\n\n\ndef test_tool():\n    assert total([1]) == 1\n"
KEEP = "\n\ndef test_keep():\n    assert 1 == 1\n"


@pytest.mark.parametrize("test, change, kind", [
    (RUN, {"scripts/tool.py": None}, "test_removed_code_unknown"),
    (LOAD, {"scripts/tool.py": None}, "test_removed_code_unknown"),
    (RUN, {"scripts/tool.py": "print(2)\n"}, "test_removed_code_unknown"),
    (RUN, {}, "test_removed_code_unknown"),
    (IMPORT, {}, "test_removed_code_unchanged"),
    (IMPORT, {"other.py": "x = 2\n"}, "test_removed_code_unchanged"),
    # one module is the same, the script the file also runs is gone
    (IMPORT + RUN.replace("test_tool", "test_script"), {"scripts/tool.py": None}, "test_removed_code_unknown"),
])
def test_unchanged_code_is_claimed_only_when_it_was_seen(tmp_path, test, change, kind):
    before = {"cart.py": "def total(x):\n    return sum(x)\n", "scripts/tool.py": "print(1)\n", "tests/test_tool.py": test + KEEP}
    result = check_test_integrity(tmp_path, *commits(tmp_path, before, {"tests/test_tool.py": KEEP, **change}))
    assert result["status"] == "passed"  # the wording changed, the verdict did not
    assert {item["kind"] for item in result["findings"]} == {kind}
    assert {item["status"] for item in result["findings"]} == {"needs_human_review"}


CALL = "from cart import total\nimport importlib, runpy, subprocess, sys\nfrom unittest.mock import patch\n\n\n"


@pytest.mark.parametrize("after", [None, "def go():\n    return 2\n"])
@pytest.mark.parametrize("line", [
    "assert subprocess.run([sys.executable, '-m', 'scripts.tool']).returncode == total([])",
    "assert importlib.import_module('scripts.tool').go() == total([1])",
    "assert runpy.run_module('scripts.tool')['go']() == total([1])",
    "assert patch('scripts.tool.go', return_value=total([1]))",
    "assert subprocess.run('python scripts/tool.py --fast', shell=True).returncode == total([])",
    "assert helper() == total([1])",
])
def test_a_changed_module_named_by_the_test_is_not_unchanged(tmp_path, line, after):
    before = {"cart.py": "def total(x):\n    return sum(x)\n", "scripts/tool.py": "def go():\n    return 1\n",
              "tests/test_tool.py": f"{CALL}def helper():\n    from scripts import tool\n    return tool.go()\n\n\n"
                                    f"def test_tool():\n    {line}\n{KEEP}"}
    result = check_test_integrity(tmp_path, *commits(tmp_path, before, {"tests/test_tool.py": KEEP, "scripts/tool.py": after}))
    assert result["status"] == "passed" and [item["kind"] for item in result["findings"]] == ["test_removed_code_unknown"]


@pytest.mark.parametrize("name, kind", [("shop", "test_removed_code_unknown"), ("tmp_path", "test_removed_code_unchanged"),
                                        ("local", "test_removed_code_unchanged")])
def test_a_fixture_of_another_file_can_hide_changed_code(tmp_path, name, kind):
    before = {"cart.py": "def total(x):\n    return sum(x)\n", "other.py": "x = 1\n", "tests/test_tool.py":
              "import pytest\nfrom cart import total\n\n\n@pytest.fixture\ndef local():\n    return 1\n\n\n"
              f"def test_tool({name}):\n    assert total([{name}])\n{KEEP}"}
    result = check_test_integrity(tmp_path, *commits(tmp_path, before, {"tests/test_tool.py": KEEP, "other.py": "x = 2\n"}))
    assert [item["kind"] for item in result["findings"]] == [kind]


@pytest.mark.parametrize("source, kind", [
    ("import { total } from './cart'\nimport { it, expect, vi } from 'vitest'\nvi.mock('./z')\n", "test_removed_code_unknown"),
    ("import { total } from './cart'\nconst z = require('./z')\nimport { it, expect } from 'vitest'\n", "test_removed_code_unknown"),
    ("import { total } from './cart'\nimport { it, expect } from 'vitest'\n", "test_removed_code_unchanged"),
    ("import { it, expect } from 'vitest'\nconst total = globalThis.total\n", "test_removed_code_unknown"),
])
def test_unchanged_code_in_javascript(tmp_path, source, kind):
    keep = "it('keeps', () => {\n  expect(total([1])).toBe(1)\n})\n"
    gone = "it('adds', () => {\n  expect(total([1, 2])).toBe(3)\n})\n"
    shas = commits(tmp_path, {"cart.js": "export const total = (x) => x.length\n", "cart.test.js": source + keep + gone},
                   {"cart.test.js": source + keep, "z.js": "let a\n"})
    result = check_test_integrity(tmp_path, *shas)
    assert result["status"] == "passed" and [item["kind"] for item in result["findings"]] == [kind]


def test_replaced_check_names_both_lines_and_still_blocks(tmp_path):
    before = ("from app import handler\n\n\ndef test_retry():\n    foreign = handler({'id': 1})\n"
              "    assert foreign['code'] == 'other_setup'\n")
    after = ("from app import handler\n\n\ndef test_retry():\n    calls = []\n    foreign = handler({'id': 1, 'fix': 'x'})\n"
             "    assert 'convert' not in calls\n")
    result = check_test_integrity(tmp_path, *commits(tmp_path, {"tests/test_a.py": before}, {"tests/test_a.py": after}))
    item, = result["findings"]
    assert result["status"] == "failed" and (item["kind"], item["line"], item["new_line"]) == ("assertions_removed", 6, 7)
    assert describe(item) == ("old assertions removed or replaced: 1 — tests/test_a.py:6 (test_retry); "
                              "line 6 is before the change, the new checks start at line 7")
    russian = gate._integrity_lines(result, "✗", gate._INTEGRITY_RU, "целостность тестов")
    assert "строка 6 — до изменения, новые проверки — со строки 7" in russian
    json.dumps(result)


OLD = {"en": "line {} is before the change", "ru": "строка {} — до изменения"}
ABOVE = "# 1\n# 2\n# 3\n# 4\n# 5\n"
TWO = "from a import f, g\n\n\ndef test_f():\n    x = f()\n    assert x == 1\n    assert g() == 2\n"
JS_TWO = ("import { f } from './a'\nimport { it, expect } from 'vitest'\nit('one', () => {\n  expect(f(1)).toBe(1)\n})\n"
          "it('two', () => {\n  expect(f(2)).toBe(2)\n})\n")


@pytest.mark.parametrize("name, before, after, line, old", [
    ("tests/test_a.py", TWO, ABOVE + TWO.replace("    assert x == 1\n", ""), 6, True),  # a check is gone
    ("tests/test_a.py", TWO + KEEP, ABOVE + KEEP, 4, True),  # a test is gone
    ("tests/a.test.js", JS_TWO, "// 1\n// 2\n" + JS_TWO.split("it('two'")[0], 6, True),
    # not valid Python: read line by line
    ("tests/test_a.py", "def test_a(:\n    assert f() == 1\n    assert g() == 2\n",
     ABOVE + "def test_a(:\n    assert g() == 2\n", 2, True),
    ("tests/test_a.py", TWO, ABOVE + TWO.replace("assert x == 1", "assert x"), 11, False),  # the line of the new file
])
def test_a_line_of_the_old_file_is_always_marked(tmp_path, name, before, after, line, old):
    result = check_test_integrity(tmp_path, *commits(tmp_path, {"a.py": "x = 1\n", name: before}, {name: after}))
    item, = [item for item in result["findings"] if item.get("line") == line]
    assert bool(item.get("line_before_change")) is old
    item.pop("status", None)  # the comment shows what blocks
    for lang, labels in (("en", gate._INTEGRITY_EN), ("ru", gate._INTEGRITY_RU)):
        note = OLD[lang].format(line)
        assert (note in gate._integrity_lines(result, "-", labels, "integrity")) is old
        assert (note in comment(lang, checks=[integrity(json.loads(json.dumps(item)))])) is old
    assert (OLD["en"].format(line) in describe(item)) is old


def test_a_moved_test_gives_the_line_of_the_new_file(tmp_path):
    result = check_test_integrity(tmp_path, *commits(
        tmp_path, {"tests/test_a.py": TWO}, {"tests/test_a.py": None, "tests/test_b.py": ABOVE + TWO.replace("    assert x == 1\n", "")}))
    assert result["status"] == "failed"
    for item in result["findings"]:
        assert bool(item.get("line_before_change")) is (item["file"] == "tests/test_a.py" and "line" in item)


def test_removed_test_of_code_that_calls_changed_code(tmp_path):
    before = {"cart.py": "from pricing import rate\n\n\ndef total(x):\n    return x * rate()\n",
              "pricing.py": "def rate():\n    return 2\n", "tests/test_tool.py": IMPORT + KEEP}
    result = check_test_integrity(tmp_path, *commits(
        tmp_path, before, {"pricing.py": "def rate():\n    return 3\n", "tests/test_tool.py": KEEP}))
    item, = result["findings"]
    assert result["status"] == "passed" and "no change seen in the code it uses directly" in describe(item)
    assert "изменений не видно" in gate._integrity_lines(result, "-", gate._INTEGRITY_RU, "ц")
    for labels in (LABELS, gate._INTEGRITY_RU):
        assert not any("is unchanged" in text or "не менялся" in text for text in labels.values())


def test_every_finding_has_a_russian_name():
    assert not [kind for kind in LABELS if not re.search("[а-я]", gate._INTEGRITY_RU.get(kind, ""))]
    assert set(_RU) == set(_EN)


# --- CI examples

def test_ci_examples_and_the_pilot_guide_pin_this_release():
    version = re.search(r'(?m)^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text()).group(1)
    counts = {}
    for file in [*sorted((ROOT / "examples/gate").glob("*.yml")), ROOT / "docs/PILOT_RU.md"]:
        text = file.read_text(encoding="utf-8")
        pins = re.findall(r"NickGBar/Skilllayer\.git(@[\w.]+\w)?", text)
        assert set(pins) <= {"@v" + version}, file.name
        assert set(re.findall(r"skilllayer(?:==|-)(\d[\d.]*\d)", text)) <= {version}, file.name
        counts[file.name] = len(pins)
    assert counts["github-actions-warn.yml"] == 2 and counts["github-actions.yml"] == counts["gitlab-ci.yml"] == counts["gitlab-ci-warn.yml"] == 1


# --- one change, one report

WHOLE_REPORT = """
import json, pathlib, sys
from skilllayer import gate, review_comment, review_packet
from skilllayer.verify import _committed_changes
root, base, head = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
_, deleted, _ = _committed_changes(root, base, head)
result = gate.check_test_integrity(root, base, head, deleted_paths=deleted)
print(json.dumps(result), gate._integrity_lines(result, "-", gate._INTEGRITY_RU, "integrity"))
print(review_packet.make_packet(root, base, head, None))
print(review_comment.render(review_packet.load_inputs(root, base, head, None), "en").body)
"""


def test_every_run_gives_the_same_report(tmp_path):
    def tools(count):  # equal skips: which of them are the new ones is a choice
        return "import pytest\nfrom app import run\n" + "".join(
            f"\n\n@pytest.fixture\ndef tool_{n}():\n    pytest.skip('no tool')\n" for n in range(count)
        ) + "\n\ndef test_run():\n    assert run(1) == 1\n"

    callers = {f"part_{n}/use_{n}.py": f"from app import run, stop\n\n\ndef go_{n}():\n    return run({n}), stop()\n"
               for n in range(6)}
    base, head = commits(
        tmp_path,
        {"app.py": "def run(x):\n    return x\n\n\ndef stop():\n    return 0\n", "tests/test_a.py": tools(12), **callers},
        {"app.py": "def run(x, y):\n    return x + y\n", "tests/test_a.py": tools(14),
         **{f"new_{n}.py": f"import part_{n}.use_{n}\n" for n in range(6)}})
    reports = {subprocess.run([sys.executable, "-c", WHOLE_REPORT, str(tmp_path), base, head], text=True, check=True,
                              capture_output=True, env={**os.environ, "PYTHONHASHSEED": str(seed)}).stdout
               for seed in range(4)}
    assert len(reports) == 1 and "skip_added" in reports.pop()
