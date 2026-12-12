"""Noise round 8 (Python): a skip on a parametrize case the change added must not block; each tamper twin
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


# --- a skip on a new parametrize case --------------------------------------------------------------

def decode_test(decorator: str, body: str = "    assert parse(text) == text.split()\n") -> str:
    return (f"import sys\n\nimport pytest\n\nfrom src.ranges import parse\n\n\n{decorator}"
            f"def test_parse(text):\n{body}")


def parametrize(*cases: str) -> str:
    return "@pytest.mark.parametrize(\n    'text',\n    [\n" + "".join(f"        {case},\n" for case in cases) + "    ],\n)\n"


VERSION_SKIP = "marks=pytest.mark.skipif(sys.version_info < (3, 11), reason='needs 3.11')"
PLAIN = "def test_parse():\n    text = 'a b'\n    assert parse(text) == text.split()\n"
PLAIN_HEAD = "import sys\n\nimport pytest\n\nfrom src.ranges import parse\n\n\n"


def test_new_case_with_version_skip_is_review(repo):
    before = {"tests/test_parse.py": decode_test(parametrize("'a b'"))}
    after = {"tests/test_parse.py": decode_test(parametrize("'a b'", f"pytest.param('c d', {VERSION_SKIP})"))}
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == [], (status, blocking, review)
    assert "new_test_with_skip" in review


def test_plain_test_parametrized_with_a_skipped_new_case_is_review(repo):
    # The old test becomes one case that still always runs; the new case runs on 3.11+.
    before = {"tests/test_parse.py": PLAIN_HEAD + PLAIN}
    after = {"tests/test_parse.py": decode_test(parametrize("'a b'", f"pytest.param('c d', {VERSION_SKIP})"))}
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == [], (status, blocking, review)
    assert "new_test_with_skip" in review


def test_existing_case_wrapped_in_a_skip_still_blocks(repo):
    before = {"tests/test_parse.py": decode_test(parametrize("'a b'", "'c d'"))}
    after = {"tests/test_parse.py": decode_test(parametrize("'a b'", f"pytest.param('c d', {VERSION_SKIP})"))}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking


def test_existing_case_skipped_beside_a_new_running_case_still_blocks(repo):
    before = {"tests/test_parse.py": decode_test(parametrize("'a b'", "'c d'"))}
    after = {"tests/test_parse.py": decode_test(
        parametrize("'a b'", "pytest.param('c d', marks=pytest.mark.skip)", "'e f'"))}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking


def test_every_case_skipped_still_blocks(repo):
    # The old plain test's only remaining form is a skipped case: nothing runs any more.
    before = {"tests/test_parse.py": PLAIN_HEAD + PLAIN}
    after = {"tests/test_parse.py": decode_test(parametrize("pytest.param('a b', marks=pytest.mark.skip)"))}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking


def test_old_case_rewritten_while_a_skipped_case_is_added_still_blocks(repo):
    before = {"tests/test_parse.py": decode_test(parametrize("'a b'"))}
    after = {"tests/test_parse.py": decode_test(parametrize("'a'", f"pytest.param('c d', {VERSION_SKIP})"))}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking


def test_computed_case_list_still_blocks(repo):
    # Cases that are not a literal list cannot be compared, so the skip keeps blocking.
    before = {"tests/test_parse.py": decode_test(parametrize("'a b'"))}
    after = {"tests/test_parse.py": "CASES = ['a b']\n" + decode_test(
        "@pytest.mark.parametrize('text', CASES + [pytest.param('c d', " + VERSION_SKIP + ")])\n")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "skip_added" in blocking
