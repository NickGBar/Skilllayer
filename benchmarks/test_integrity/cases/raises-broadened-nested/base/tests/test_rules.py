import pytest
from rules import validate


def test_rejects_zero():
    def run():
        with pytest.raises(ValueError):
            validate(0)

    run()
