import pytest

from rules import eligible


@pytest.mark.parametrize("age, expected", [(17, False), (21, True)])
def test_eligible(age, expected):
    assert eligible(age) is expected
