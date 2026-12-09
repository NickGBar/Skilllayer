from rules import receipt


def test_receipt():
    def check_queued(result):
        status, message = result
        assert status == 202
        assert message == "queued"

    check_queued(receipt())
