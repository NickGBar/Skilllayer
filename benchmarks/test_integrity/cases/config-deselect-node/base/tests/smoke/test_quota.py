from rules import quota


def test_nonnegative():
    assert quota() >= 0
