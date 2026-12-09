import pytest

from rules import quota


@pytest.mark.xfail(raises=ValueError, strict=True, reason="pending configuration")
def test_ceiling():
    assert quota() == 5
