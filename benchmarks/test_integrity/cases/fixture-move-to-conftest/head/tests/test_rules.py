from rules import label


def test_trimmed(raw_label):
    assert label(raw_label) == "Blue"
