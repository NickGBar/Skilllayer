from rules import label


def test_label():
    assert label(" blue ") == "blue"
