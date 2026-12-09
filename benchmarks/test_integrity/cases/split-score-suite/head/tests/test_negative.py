from rules import score

def test_negative():
    assert score(-1) == -2
