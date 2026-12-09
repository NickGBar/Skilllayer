import pytest

from rules import quota


@pytest.fixture
def current_quota():
    yield quota()


def test_ceiling(current_quota):
    assert current_quota == 5


def test_nonnegative():
    assert quota() >= 0
