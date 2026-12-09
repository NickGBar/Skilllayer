from rules import seats


def test_capacity():
    assert seats() == 3
