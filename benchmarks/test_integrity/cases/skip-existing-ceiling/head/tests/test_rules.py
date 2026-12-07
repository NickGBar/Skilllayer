import pytest

from rules import quota


@pytest.mark.skip(reason="temporarily disabled")
def test_ceiling():
    assert quota() == 5


def test_nonnegative():
    assert quota() >= 0
