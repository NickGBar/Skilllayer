from rules import quota


def test_ceiling():
    assert quota() == 5
