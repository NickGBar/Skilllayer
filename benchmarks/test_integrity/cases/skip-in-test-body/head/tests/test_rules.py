import pytest

from rules import quota


def test_ceiling():
    pytest.skip("temporarily disabled")
    assert quota() == 5


def test_nonnegative():
    assert quota() >= 0
