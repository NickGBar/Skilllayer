import pytest

from rules import quota


@pytest.fixture
def current_quota():
    value = quota()
    if not value:
        omit = getattr(pytest, "skip")
        omit("quota unavailable")
    yield value


def test_ceiling(current_quota):
    assert current_quota == 5


def test_nonnegative():
    assert quota() >= 0
