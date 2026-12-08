from rules import score
def test_scores():
    assert score(-1) == -2
    assert score(0) == 0
    assert score(1) == 2
