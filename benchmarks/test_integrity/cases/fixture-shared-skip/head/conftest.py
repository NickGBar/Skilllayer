import pytest

from rules import quota


@pytest.fixture
def current_quota():
    value = quota()
    if value < 5:
        pytest.skip("quota unavailable")
    return value
