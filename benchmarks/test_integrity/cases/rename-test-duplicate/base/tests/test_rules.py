from rules import unique


def test_list():
    assert unique([3, 2, 3]) == [3, 2]
