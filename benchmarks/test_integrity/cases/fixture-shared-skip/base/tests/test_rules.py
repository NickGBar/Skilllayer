from rules import quota


def test_ceiling(current_quota):
    assert current_quota == 5


def test_nonnegative():
    assert quota() >= 0
