from rules import render


def test_lists_commands():
    text = render(["login", "upload"])
    assert "- login" in text
    assert "- upload" in text


def test_has_tips():
    text = render(["login", "upload"])
    assert "## Tips" in text
    assert "Use --help." in text
