from rules import cents


def test_converts_three_whole_units():
    assert cents(3) == 300
