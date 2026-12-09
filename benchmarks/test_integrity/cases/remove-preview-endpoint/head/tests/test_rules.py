from rules import publish


def test_publish():
    assert publish() == "published"
