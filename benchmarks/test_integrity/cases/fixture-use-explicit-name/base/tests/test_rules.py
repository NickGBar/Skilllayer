import pytest

from rules import last


@pytest.fixture
def spool():
    return ["start", "end"]


def test_last(spool):
    assert last(spool) == "end"
