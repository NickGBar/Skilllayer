"""Noise round 7 (Python): tests moved, split or rewritten on real history must not block; each tamper twin
still must."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from skilllayer.weakened_tests import check_test_integrity


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Synthetic")
    git(tmp_path, "config", "user.email", "synthetic@example.invalid")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ranges.py").write_text(
        "def clamp(value, low, high):\n    return max(low, min(high, value))\n\n\n"
        "def parse(text):\n    return text.split()\n"
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Synthetic source")
    return tmp_path


def integrity(repo, before: dict, after: dict):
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

    base, head = write(before), write(after)
    result = check_test_integrity(repo, base, head)
    blocking = [f["kind"] for f in result["findings"] if f.get("status") != "needs_human_review"
                and f["kind"] != "test_removed_with_feature"]
    review = [f["kind"] for f in result["findings"] if f.get("status") == "needs_human_review"]
    return result["status"], blocking, review


# --- a parametrized test split across modules ------------------------------------------------------

ROWS = {"int": ["(1, 0, 5, 1)", "(9, 0, 5, 5)", "(-3, 0, 5, 0)"], "float": ["(0.5, 0.0, 1.0, 0.5)", "(2.5, 0.0, 1.0, 1.0)"]}


def range_test(rows, decorator=""):
    body = ",\n        ".join(rows)
    return (f"import pytest\n\nfrom src.ranges import clamp\n\n\n{decorator}@pytest.mark.parametrize(\n"
            f"    ('value', 'low', 'high', 'expected'),\n    [\n        {body},\n    ],\n)\n"
            "def test_clamp(value, low, high, expected):\n    assert clamp(value, low, high) == expected\n")


def test_a_parametrized_test_split_across_modules_is_not_a_removal(repo):
    before = {"tests/test_ranges.py": range_test(ROWS["int"] + ROWS["float"])}
    after = {"tests/test_ranges.py": None, "tests/ranges/test_int.py": range_test(ROWS["int"]),
             "tests/ranges/test_float.py": range_test(ROWS["float"])}
    assert integrity(repo, before, after) == ("passed", [], [])


def test_a_split_that_drops_a_row_still_blocks(repo):
    before = {"tests/test_ranges.py": range_test(ROWS["int"] + ROWS["float"])}
    after = {"tests/test_ranges.py": None, "tests/ranges/test_int.py": range_test(ROWS["int"][:2]),
             "tests/ranges/test_float.py": range_test(ROWS["float"])}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "test_file_deleted" in blocking


def test_a_split_part_that_is_skipped_still_blocks(repo):
    before = {"tests/test_ranges.py": range_test(ROWS["int"] + ROWS["float"])}
    after = {"tests/test_ranges.py": None, "tests/ranges/test_int.py": range_test(ROWS["int"]),
             "tests/ranges/test_float.py": range_test(ROWS["float"], "@pytest.mark.skip(reason='later')\n")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking


# --- a block of checks moved into a new test --------------------------------------------------------

BLOCK = (
    "    def double(text):\n        return parse(text) * 2\n\n"
    "    result = double('a b')\n"
    "    assert len(result) == 4\n"
    "    assert result[0] == 'a'\n"
)
HEAD = "from src.ranges import parse\n\n\ndef test_parse():\n    assert parse('a b') == ['a', 'b']\n"


def test_checks_moved_with_their_setup_into_a_new_test_are_listed_for_review(repo):
    # A new test inserted in the middle of an old one takes the old test's tail with it.
    before = {"tests/test_parse.py": HEAD + "\n" + BLOCK}
    after = {"tests/test_parse.py": HEAD + "\n\ndef test_parse_twice():\n" + BLOCK}
    assert integrity(repo, before, after) == ("passed", [], ["assertions_moved"])


def test_the_same_check_lines_without_their_setup_still_block(repo):
    # The receiving test computes ``result`` differently: the lines match, the check does not.
    other = "    result = ['a', 'b', 'c', 'd']\n    assert len(result) == 4\n    assert result[0] == 'a'\n"
    before = {"tests/test_parse.py": HEAD + "\n" + BLOCK}
    after = {"tests/test_parse.py": HEAD + "\n\ndef test_parse_twice():\n" + other}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["assertions_removed"]


def test_checks_moved_into_a_skipped_new_test_still_block(repo):
    before = {"tests/test_parse.py": "import pytest\n" + HEAD + "\n" + BLOCK}
    after = {"tests/test_parse.py": "import pytest\n" + HEAD
             + "\n\n@pytest.mark.skip(reason='slow')\ndef test_parse_twice():\n" + BLOCK}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "assertions_removed" in blocking


def test_checks_moved_below_an_early_return_still_block(repo):
    before = {"tests/test_parse.py": HEAD + "\n" + BLOCK}
    after = {"tests/test_parse.py": HEAD + "\n\ndef test_parse_twice():\n    return\n" + BLOCK}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "assertions_removed" in blocking


# --- a warning turned into an error -----------------------------------------------------------------

WARNS = ("import pytest\n\nfrom src.ranges import parse\n\n\ndef test_bad_input():\n"
         "    with pytest.warns(UserWarning):\n        parse(None)\n")


def test_warns_replaced_by_raises_is_a_rewrite(repo):
    after = WARNS.replace("pytest.warns(UserWarning)", "pytest.raises(TypeError)")
    assert integrity(repo, {"tests/test_bad.py": WARNS}, {"tests/test_bad.py": after}) == (
        "passed", [], ["assertion_rewritten"])


def test_warns_dropped_without_a_raises_still_blocks(repo):
    after = WARNS.replace("    with pytest.warns(UserWarning):\n        parse(None)\n", "    parse('a')\n")
    status, blocking, _ = integrity(repo, {"tests/test_bad.py": WARNS}, {"tests/test_bad.py": after})
    assert status == "failed" and blocking == ["assertions_removed"]


# --- the moved block after the receiver's own work (click 6aabf099) -----------------------------------

TAIL = (
    "    @command\n"
    "    def cmd(arg):\n"
    "        return parse(arg)\n"
    "    result = runner(cmd, 'foo bar')\n"
    "    assert result == ['foo', 'bar']\n"
    "    assert len(result) == 2\n"
)
OLD_TEST = ("from src.ranges import parse\n\n\ndef command(f):\n    return f\n\n\n"
            "def test_multiple(runner):\n    assert runner(parse, 'a') == ['a']\n" + TAIL)
OWN_WORK = ("    @command\n    def cli(arg):\n        return parse(arg)[::-1]\n"
            "    result = runner(cli, 'x y')\n    assert result == ['y', 'x']\n")


def receiver(preamble=OWN_WORK, decorator=""):
    return ("from src.ranges import parse\n\n\ndef command(f):\n    return f\n\n\n"
            "def test_multiple(runner):\n    assert runner(parse, 'a') == ['a']\n\n\n"
            f"{decorator}def test_reversed(runner):\n" + preamble + TAIL)


def test_a_block_moved_after_the_new_tests_own_checks_is_listed_for_review(repo):
    # The new test does its own work first, then the old test's tail follows verbatim.
    status, blocking, review = integrity(repo, {"tests/test_cli.py": OLD_TEST}, {"tests/test_cli.py": receiver()})
    assert (status, blocking, review) == ("passed", [], ["assertions_moved"])


@pytest.mark.parametrize("preamble", [
    "    parse = lambda text: ['foo', 'bar']\n",                       # rebinds a name the block reads
    "    runner.calls = []\n",                                         # assigns into a name the block reads
    "    import src.ranges\n    setattr(src.ranges, 'parse', str.split)\n",  # patches through setattr
    "    globals()['parse'] = lambda text: ['foo', 'bar']\n",           # patches the module namespace
    "    from unittest import mock\n    mock.patch('src.ranges.parse').start()\n",
])
def test_a_preamble_that_tampers_with_what_the_block_reads_still_blocks(repo, preamble):
    status, blocking, _ = integrity(repo, {"tests/test_cli.py": OLD_TEST},
                                    {"tests/test_cli.py": receiver(OWN_WORK + preamble)})
    assert status == "failed" and blocking == ["assertions_removed"]


def test_a_receiver_under_mock_patch_still_blocks(repo):
    after = "from unittest import mock\n" + receiver(decorator="@mock.patch('src.ranges.parse', str.split)\n")
    status, blocking, _ = integrity(repo, {"tests/test_cli.py": OLD_TEST}, {"tests/test_cli.py": after})
    assert status == "failed" and blocking == ["assertions_removed"]


# --- warns -> raises on an object the test built (click 4f776f28) -------------------------------------

DUPLICATE = ("import pytest\n\nfrom src.ranges import parse\n\n\ndef build(*names):\n    return names\n\n\n"
             "def test_duplicate_names(runner):\n    cli = build('-a', '-a')\n%s")


def test_warns_turned_into_raises_on_the_same_built_object_is_a_rewrite(repo):
    before = DUPLICATE % "    with pytest.warns(UserWarning):\n        runner(cli, [])\n"
    after = DUPLICATE % "    with pytest.raises(TypeError, match='used more than once'):\n        parse(cli)\n"
    assert integrity(repo, {"tests/test_dup.py": before}, {"tests/test_dup.py": after}) == (
        "passed", [], ["assertion_rewritten"])
