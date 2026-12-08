from rules import score

def test_score():
    assert score(1) == 2

def test_strict():
    assert score(1, strict=True) == 3
