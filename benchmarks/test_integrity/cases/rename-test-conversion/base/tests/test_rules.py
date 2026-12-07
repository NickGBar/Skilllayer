from rules import cents


def test_convert():
    assert cents(3) == 300
