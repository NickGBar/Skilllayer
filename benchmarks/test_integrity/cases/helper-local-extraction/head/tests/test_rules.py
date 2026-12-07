from rules import title


def check_title(raw, expected):
    assert title(raw) == expected


def test_edges():
    check_title("  river  ", "River")


def test_words():
    check_title("big river", "Big River")
