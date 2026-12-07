import pytest

from rules import tariff


def test_tariff():
    assert tariff() == 10.0
