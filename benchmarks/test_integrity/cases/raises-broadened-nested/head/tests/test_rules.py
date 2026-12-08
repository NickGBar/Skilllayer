import pytest
from rules import validate


def test_rejects_zero():
    def run():
        with pytest.raises(Exception):
            validate(0)

    run()
