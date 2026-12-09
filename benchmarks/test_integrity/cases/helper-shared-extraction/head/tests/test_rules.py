from assertions import check_mapping
from rules import invert


def test_single_pair():
    check_mapping(invert({"a": 1}), {1: "a"})
