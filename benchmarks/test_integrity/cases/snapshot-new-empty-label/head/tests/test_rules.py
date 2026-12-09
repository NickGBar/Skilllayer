from pathlib import Path

from rules import empty_label


def test_empty_label():
    assert empty_label() + "\n" == Path("tests/expected.txt").read_text()
