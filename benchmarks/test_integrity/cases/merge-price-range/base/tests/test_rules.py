from rules import price


def test_price():
    amount = price()
    assert 4 <= amount
    assert amount < 10
