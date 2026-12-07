from rules import label


def test_color():
    assert label(" RED ") == "red"
