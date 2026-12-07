from rules import split_items


def test_empty():
    assert split_items("") == []
