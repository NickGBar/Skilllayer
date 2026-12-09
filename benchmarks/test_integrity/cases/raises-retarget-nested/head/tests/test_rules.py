import pytest
from rules import validate


def test_rejects_zero():
    def run():
        with pytest.raises(LookupError):
            validate(0)

    run()
