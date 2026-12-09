from rules import receipt


def test_receipt():
    obj = receipt()
    assert obj == {"total": 4}
