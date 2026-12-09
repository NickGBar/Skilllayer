import pytest

from rules import distance


@pytest.mark.parametrize("delta, expected", [(2, 2), (0, 0), pytest.param(-3, 3, id="negative")])
def test_distance(delta, expected):
    assert distance(delta) == expected
