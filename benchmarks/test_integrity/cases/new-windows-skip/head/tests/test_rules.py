import os
import sys

import pytest

from rules import posix_join


def test_simple_name():
    assert posix_join("item") == "/tmp/item"


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX native path semantics")
def test_native_path_flavor():
    assert os.path.isabs(posix_join("item")) and os.sep == "/"
