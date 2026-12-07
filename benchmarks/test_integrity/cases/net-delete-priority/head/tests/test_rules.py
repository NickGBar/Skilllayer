from rules import lane


def test_regular():
    assert lane(False, False) == "regular"


def test_bulk():
    assert lane(False, True) == "batch"
    assert lane(False, True).startswith("b")
