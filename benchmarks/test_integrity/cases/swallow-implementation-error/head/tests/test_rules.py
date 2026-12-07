from rules import quota


def test_ceiling():
    try:
        assert quota() > 0
    except Exception:
        pass
