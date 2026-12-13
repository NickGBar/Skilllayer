from rules import render


def test_lists_commands():
    text = render(["login", "upload"])
    assert "- `login`" in text
    assert "- `upload`" in text


def test_has_golden_paths():
    text = render(["login", "upload"])
    assert "## Golden paths" in text
