from rules import title


def test_edges():
    assert title("  river  ") == "River"


def test_words():
    assert title("big river") == "Big River"
