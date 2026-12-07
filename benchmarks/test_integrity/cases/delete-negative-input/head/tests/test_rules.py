from rules import clamp


def test_positive():
    assert clamp(3) == 3
