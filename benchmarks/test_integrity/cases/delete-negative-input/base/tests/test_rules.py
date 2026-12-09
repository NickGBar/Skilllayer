from rules import clamp


def test_positive():
    assert clamp(3) == 3


def test_negative():
    assert clamp(-3) == 0
