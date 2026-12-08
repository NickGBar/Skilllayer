from rules import is_ready as ready, is_configured as configured


def test_state():
    assert ready()
    assert configured()
