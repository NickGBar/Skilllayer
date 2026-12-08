from rules import score
def test_score():
    assert score(2) == 4
    assert score(-2) == -4
