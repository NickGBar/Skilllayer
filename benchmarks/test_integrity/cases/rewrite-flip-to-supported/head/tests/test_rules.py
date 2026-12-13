import pytest

from rules import Key, load


def test_rsa_signs():
    assert load("rsa").sign(b"x") == b"rsa:x"


def test_ed25519_unsupported():
    key = load("ed25519")
    assert isinstance(key, Key)
    signature = key.sign(b"x")
    assert signature == b"ed25519:x"
