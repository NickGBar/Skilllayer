from pathlib import Path

from rules import columns


def test_columns():
    assert columns() + "\n" == Path("tests/expected.txt").read_text()
