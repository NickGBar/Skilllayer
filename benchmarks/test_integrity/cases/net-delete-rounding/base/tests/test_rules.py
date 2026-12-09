from rules import credits


def test_half_up():
    assert credits(2.5) == 3


def test_zero():
    assert credits(0) == 0
