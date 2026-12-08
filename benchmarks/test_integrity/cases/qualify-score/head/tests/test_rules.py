import rules as backend


def test_state():
    assert backend.is_ready()
    assert backend.is_configured()
