from rules import wallet


def test_result():
    assert wallet()["currency"] == "CR"
    assert wallet()["balance"] == 12
