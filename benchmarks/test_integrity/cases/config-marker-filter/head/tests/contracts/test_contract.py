import pytest

from rules import quota


@pytest.mark.contract
def test_ceiling():
    assert quota() == 5
