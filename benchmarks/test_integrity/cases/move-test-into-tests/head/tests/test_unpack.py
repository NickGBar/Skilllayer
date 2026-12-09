from rules import unpack


def test_payload():
    assert unpack(("key", "value")) == "value"
