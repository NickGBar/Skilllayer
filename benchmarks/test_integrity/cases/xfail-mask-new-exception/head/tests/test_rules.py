import pytest

from rules import quota


@pytest.mark.xfail(strict=False, reason="pending configuration")
def test_ceiling():
    assert quota() == 5
