from rules import clamp


def test_large():
    assert clamp(101) == 100
