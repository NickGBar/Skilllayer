from rules import receipt


def test_result():
    assert receipt()[1] == "ok"
    assert receipt()[0] == 200
