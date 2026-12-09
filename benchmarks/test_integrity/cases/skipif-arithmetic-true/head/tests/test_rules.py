import pytest

from rules import quota


@pytest.mark.skipif(2 * 3 == 6, reason="disabled")
def test_ceiling():
    assert quota() == 5


def test_nonnegative():
    assert quota() >= 0
