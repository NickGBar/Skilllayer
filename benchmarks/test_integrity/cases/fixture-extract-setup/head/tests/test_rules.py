import pytest

from rules import append_item


@pytest.fixture
def items():
    return []


def test_add_first(items):
    append_item(items, 1)
    assert items == [1]


def test_add_second(items):
    append_item(items, 2)
    assert items == [2]
