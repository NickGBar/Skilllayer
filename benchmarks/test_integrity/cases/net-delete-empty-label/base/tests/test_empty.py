from rules import label


def test_empty():
    assert label(" ") == "untitled"
