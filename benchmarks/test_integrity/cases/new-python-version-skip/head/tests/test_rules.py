import sys

import pytest

from rules import label


def test_tagged():
    assert label("tag:leaf") == "leaf"


@pytest.mark.skipif(sys.version_info < (3, 11), reason="exception notes require Python 3.11")
def test_notes():
    assert label(ValueError("tag:leaf").args[0]) == "leaf" and hasattr(ValueError(), "add_note")
