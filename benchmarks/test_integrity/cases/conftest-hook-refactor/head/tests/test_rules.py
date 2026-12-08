from rules import validate


def test_positive():
    assert validate(3) == 3
