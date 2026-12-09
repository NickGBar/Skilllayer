from rules import export_text


def test_export_text():
    assert export_text() == "title"
