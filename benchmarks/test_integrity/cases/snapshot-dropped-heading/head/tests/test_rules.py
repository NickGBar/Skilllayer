from pathlib import Path

from rules import heading


def test_heading():
    assert heading() + "\n" == Path("tests/expected.txt").read_text()
