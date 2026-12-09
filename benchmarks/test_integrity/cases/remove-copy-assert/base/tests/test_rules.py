from rules import duplicate


def test_result():
    original = [1]
    copy = duplicate(original)
    assert copy == original
    assert copy is not original
