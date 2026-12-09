from rules import label


def test_normal_name():
    assert label(" Blue ") == "blue"
