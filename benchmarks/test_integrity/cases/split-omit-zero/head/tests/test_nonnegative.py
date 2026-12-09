from rules import score

def test_nonnegative():
    assert score(1) == 2
