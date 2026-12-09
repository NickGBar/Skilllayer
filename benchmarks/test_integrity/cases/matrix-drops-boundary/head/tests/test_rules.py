import pytest
from rules import validate

@pytest.mark.parametrize('value', [-1, -2])
@pytest.mark.parametrize('mode', ['red', 'blue'])
def test_invalid(value, mode):
    with pytest.raises(ValueError, match=mode):
        validate(value, mode)
