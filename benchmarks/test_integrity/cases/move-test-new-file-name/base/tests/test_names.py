from rules import suffix


def test_suffix():
    assert suffix("report.txt") == "txt"
