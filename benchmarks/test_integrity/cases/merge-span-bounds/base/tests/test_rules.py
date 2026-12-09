from rules import span


def test_span():
    lower, upper = span()
    assert lower == 2
    assert upper == 7
