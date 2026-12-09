from rules import score

def test_nonnegative():
    assert score(0) == 0
    assert score(1) == 2
