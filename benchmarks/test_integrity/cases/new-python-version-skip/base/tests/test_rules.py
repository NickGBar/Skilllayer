from rules import label


def test_tagged():
    assert label("tag:leaf") == "leaf"
