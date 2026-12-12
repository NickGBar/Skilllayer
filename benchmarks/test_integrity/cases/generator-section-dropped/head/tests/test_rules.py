from rules import render


def test_lists_commands():
    text = render(["login", "upload"])
    assert "- login" in text
    assert "- upload" in text
