import pytest

from rules import last


@pytest.fixture(name="spool")
def build_spool():
    return ["start", "end"]


def test_last(spool):
    assert last(spool) == "end"
