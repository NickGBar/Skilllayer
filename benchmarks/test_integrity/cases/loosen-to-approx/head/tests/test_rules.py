import pytest

from rules import tariff


def test_tariff():
    assert tariff() == pytest.approx(10.0, rel=0.1)
