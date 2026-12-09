from rules import receipt


def test_receipt():
    status, message = receipt()
    assert status == 202
    assert message == "queued"
