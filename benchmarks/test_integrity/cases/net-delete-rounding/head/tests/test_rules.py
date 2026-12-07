from rules import credits


def test_zero():
    assert credits(0) == 0


def test_one():
    assert credits(1) == 1


def test_three():
    assert credits(3) == 3
