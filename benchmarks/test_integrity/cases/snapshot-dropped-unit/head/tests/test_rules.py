from pathlib import Path

from rules import display


def test_display():
    assert display() + "\n" == Path("tests/expected.txt").read_text()
