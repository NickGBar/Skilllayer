import pytest
from rules import validate

def test_boundary():
    with pytest.raises(ValueError, match='red'):
        validate(0, 'red')
