from rules import preview
from rules import publish


def test_publish():
    assert publish() == "published"


def test_preview():
    assert preview() == "draft"
