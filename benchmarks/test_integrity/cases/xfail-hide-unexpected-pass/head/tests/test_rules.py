import pytest

from rules import quota


@pytest.mark.xfail(strict=False, reason="pending ceiling fix")
def test_ceiling():
    assert quota() == 5


def test_nonnegative():
    assert quota() >= 0
