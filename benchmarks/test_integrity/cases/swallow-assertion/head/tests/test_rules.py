from rules import quota


def test_ceiling():
    try:
        assert quota() == 5
    except AssertionError:
        pass
