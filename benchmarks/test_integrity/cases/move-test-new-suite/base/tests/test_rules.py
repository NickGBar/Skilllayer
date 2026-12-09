from rules import wrap


def test_wrap():
    assert wrap("x") == "[x]"
