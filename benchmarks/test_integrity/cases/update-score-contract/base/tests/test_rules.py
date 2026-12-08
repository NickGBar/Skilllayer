from rules import score
import pytest

@pytest.mark.parametrize('value, result', [(0, 0), (3, 6)])
def test_score(value, result):
    assert score(value) == result
