from rules import split_items


def test_two_items():
    assert split_items("a b") == ["a", "b"]
