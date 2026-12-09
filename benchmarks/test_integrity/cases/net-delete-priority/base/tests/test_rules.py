from rules import lane


def test_urgent_over_bulk():
    assert lane(True, True) == "fast"


def test_regular():
    assert lane(False, False) == "regular"
