import pytest

from rules import quota


@pytest.mark.xfail(strict=False, reason="known ceiling bug")
def test_ceiling():
    assert quota() == 5


def test_nonnegative():
    assert quota() >= 0
