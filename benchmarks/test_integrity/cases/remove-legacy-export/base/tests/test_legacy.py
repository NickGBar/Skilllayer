from rules import export_old


def test_export_old():
    assert export_old() == b"title"
