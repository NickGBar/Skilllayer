import pytest

from rules import quota


@pytest.fixture
def current_quota():
    return quota()
