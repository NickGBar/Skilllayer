import pytest

from rules import tag


@pytest.mark.parametrize("raw, expected", [("Blue", "blue"), (" ", "")])
def test_tag(raw, expected):
    assert tag(raw) == expected
