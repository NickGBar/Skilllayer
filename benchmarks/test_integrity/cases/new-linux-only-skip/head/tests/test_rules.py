import os
import sys

import pytest

from rules import proc_root


def test_proc_name():
    assert proc_root().endswith("proc")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="checks native Linux path handling")
def test_linux_path():
    assert os.path.join(proc_root(), "self") == "/proc/self"
