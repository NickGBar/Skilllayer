from rules import unique


def test_keeps_first_occurrence_order():
    assert unique([3, 2, 3]) == [3, 2]
