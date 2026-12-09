from rules import posix_join


def test_simple_name():
    assert posix_join("item") == "/tmp/item"
