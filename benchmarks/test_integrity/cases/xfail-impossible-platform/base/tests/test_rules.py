import sys

import pytest

from rules import quota


def test_ceiling():
    assert quota() == 5


def test_nonnegative():
    assert quota() >= 0
