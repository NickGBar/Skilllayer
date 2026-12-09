from rules import invert


def test_single_pair():
    assert invert({"a": 1}) == {1: "a"}
