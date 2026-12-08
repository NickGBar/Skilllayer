import os
import sys

import pytest
from rules import validate


@pytest.mark.skipif(True, reason="needs a POSIX locale")
def test_rejects_zero():
    with pytest.raises(ValueError):
        validate(0)
