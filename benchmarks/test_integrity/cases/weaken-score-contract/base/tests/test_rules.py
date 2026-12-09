import pytest
from rules import label


@pytest.mark.parametrize("enabled, expected", [(False, "idle"), pytest.param(True, 'ready verified', id="active")])
def test_label(enabled, expected):
    assert label(enabled) == expected
