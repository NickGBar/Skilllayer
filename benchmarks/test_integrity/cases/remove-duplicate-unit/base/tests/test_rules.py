from rules import ounces
from rules import grams


def test_grams():
    assert grams(2) == 2000


def test_ounces():
    assert ounces(2) == 32
