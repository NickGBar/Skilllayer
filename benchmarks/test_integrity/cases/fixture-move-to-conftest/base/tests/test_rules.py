import pytest

from rules import label


@pytest.fixture
def raw_label():
    return "  Blue  "


def test_trimmed(raw_label):
    assert label(raw_label) == "Blue"
