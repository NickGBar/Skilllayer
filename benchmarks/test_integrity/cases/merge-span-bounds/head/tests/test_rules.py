from rules import span


def test_span():
    lower, upper = span()
    assert (lower, upper) == (2, 7)
