import pytest

from rules import distance


@pytest.mark.parametrize("delta, expected", [(2, 2), (0, 0)])
def test_distance(delta, expected):
    assert distance(delta) == expected
