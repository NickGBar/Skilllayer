from rules import notification


def test_notification():
    state, urgency = notification()
    assert state == "open"
    assert urgency == "high"
