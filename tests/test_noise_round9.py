"""Noise round 9: checks removed while the code they tested changed, each stated again for the same call on
the same inputs by a check the change adds, are listed for review instead of blocking (a behaviour change).
Each tamper twin still blocks: other inputs, a weaker or pre-existing check, unchanged code, a skipped test."""
from __future__ import annotations

from test_noise_round4 import integrity, repo  # noqa: F401  (repo is a fixture)

REWRITTEN = {"test_rewritten_with_code", "assertions_rewritten_with_code"}

SHOP = (
    "def label(text):\n    return text.strip().lower()\n\n\n"
    "def credits(amount):\n    return int(amount + 0.5)\n\n\n"
    "class Cert:\n    def sign(self):\n        raise NotImplementedError('unsupported')\n\n\n"
    "def load(name):\n    return Cert()\n"
)
SHOP_CHANGED = (
    "def label(text):\n    return text.strip().upper()\n\n\n"
    "def credits(amount):\n    return int(amount)\n\n\n"
    "class Cert:\n    def sign(self):\n        return b'sig'\n\n\n"
    "def load(name):\n    return Cert()\n"
)


def py(body: str, imports: str = "label") -> str:
    return f"import contextlib\n\nimport pytest\n\nfrom src.shop import {imports}\n\n\n{body}"


def change(old_tests: str, new_tests: str, *, code_changed: bool = True, path="tests/test_shop.py"):
    before = {"src/shop.py": SHOP, path: old_tests}
    after = {"src/shop.py": SHOP_CHANGED if code_changed else SHOP, path: new_tests}
    return before, after


# --- Python: restated, for review ----------------------------------------------------------------------

def test_removed_test_whose_call_a_new_test_checks_again_is_review(repo):
    old = py("def test_lower_output():\n    out = label(' A ')\n    assert out == 'a'\n    assert out.islower()\n\n\n"
             "def test_strip():\n    assert len(label(' b ')) == 1\n")
    new = py("def test_strip():\n    assert len(label(' b ')) == 1\n\n\n"
             "def test_upper_output():\n    assert label(' A ') == 'A'\n")
    status, blocking, review = integrity(repo, *change(old, new))
    assert status == "passed" and blocking == []
    assert REWRITTEN & set(review)


def test_dropped_part_of_a_value_whose_other_part_is_checked_anew_is_review(repo):
    old = py("def test_label():\n    out = label(' Ab ')\n    assert out[0] == 'a'\n    assert out.endswith('b')\n")
    new = py("def test_label():\n    out = label(' Ab ')\n    assert out[0] == 'A'\n")
    status, blocking, review = integrity(repo, *change(old, new))
    assert status == "passed" and blocking == []


def test_expected_failure_that_now_succeeds_is_review(repo):
    old = py("def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
             "    with pytest.raises(NotImplementedError):\n        cert.sign()\n", "Cert, load")
    new = py("def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
             "    cert.sign()\n", "Cert, load")
    status, blocking, review = integrity(repo, *change(old, new))
    assert status == "passed" and blocking == []
    assert "assertions_rewritten_with_code" in review


def test_expected_failure_through_a_helper_context_that_now_succeeds_is_review(repo):
    helper = ("@contextlib.contextmanager\ndef raises_unsupported():\n"
              "    with pytest.raises(NotImplementedError) as info:\n        yield info\n"
              "    assert 'unsupported' in str(info.value)\n\n\n")
    old = py(helper + "def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
             "    with raises_unsupported():\n        cert.sign()\n", "Cert, load")
    new = py(helper + "def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
             "    signature = cert.sign()\n    assert signature == b'sig'\n", "Cert, load")
    status, blocking, review = integrity(repo, *change(old, new))
    assert status == "passed" and blocking == []


def test_code_reached_through_a_package_reexport_counts_as_changed(repo):
    before = {"src/shop.py": SHOP, "src/api/__init__.py": "from src.shop import Cert, load\n",
              "tests/test_api.py": "import pytest\n\nfrom src.api import Cert, load\n\n\n"
                                   "def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
                                   "    with pytest.raises(NotImplementedError):\n        cert.sign()\n"}
    after = dict(before, **{"src/shop.py": SHOP_CHANGED,
                            "tests/test_api.py": "import pytest\n\nfrom src.api import Cert, load\n\n\n"
                                                 "def test_sign():\n    cert = load('a')\n"
                                                 "    assert isinstance(cert, Cert)\n    cert.sign()\n"})
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == []


# --- Python: tamper twins, still blocking ----------------------------------------------------------------

def test_removed_boundary_replaced_by_checks_of_other_inputs_still_blocks(repo):
    old = py("def test_half_up():\n    assert credits(2.5) == 3\n\n\ndef test_zero():\n    assert credits(0) == 0\n",
             "credits")
    new = py("def test_zero():\n    assert credits(0) == 0\n\n\ndef test_one():\n    assert credits(1) == 1\n\n\n"
             "def test_three():\n    assert credits(3) == 3\n", "credits")
    status, blocking, _ = integrity(repo, *change(old, new))
    assert status == "failed" and "tests_removed" in blocking


def test_exact_check_dropped_beside_a_weak_one_already_there_still_blocks(repo):
    old = py("def test_credits():\n    assert credits(2.5) > 0\n    assert credits(2.5) == 3\n", "credits")
    new = py("def test_credits():\n    assert credits(2.5) > 0\n", "credits")
    status, blocking, _ = integrity(repo, *change(old, new))
    assert status == "failed" and "assertions_removed" in blocking


def test_removed_test_whose_call_is_only_checked_for_none_still_blocks(repo):
    old = py("def test_half_up():\n    assert credits(2.5) == 3\n\n\ndef test_zero():\n    assert credits(0) == 0\n",
             "credits")
    new = py("def test_zero():\n    assert credits(0) == 0\n\n\n"
             "def test_rounding_runs():\n    assert credits(2.5) is not None\n    assert credits(2.5)\n", "credits")
    status, blocking, _ = integrity(repo, *change(old, new))
    assert status == "failed" and "tests_removed" in blocking


def test_restated_checks_with_the_code_unchanged_still_block(repo):
    old = py("def test_label():\n    out = label(' Ab ')\n    assert out[0] == 'a'\n    assert out.endswith('b')\n")
    new = py("def test_label():\n    out = label(' Ab ')\n    assert out[0] == 'A'\n")
    status, blocking, _ = integrity(repo, *change(old, new, code_changed=False))
    assert status == "failed" and "assertions_removed" in blocking


def test_expected_failure_moved_into_a_try_or_suppress_still_blocks(repo):
    old = py("def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
             "    with pytest.raises(NotImplementedError):\n        cert.sign()\n", "Cert, load")
    for guarded in ("    try:\n        cert.sign()\n    except NotImplementedError:\n        pass\n",
                    "    with contextlib.suppress(NotImplementedError):\n        cert.sign()\n"):
        new = py("def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n" + guarded,
                 "Cert, load")
        status, blocking, _ = integrity(repo, *change(old, new))
        assert status == "failed", guarded


def test_restatement_that_may_not_run_still_blocks(repo):
    old = py("def test_lower_output():\n    out = label(' A ')\n    assert out == 'a'\n\n\n"
             "def test_strip():\n    assert len(label(' b ')) == 1\n")
    # The new check reads another part of the value, so only the restatement rule could pair them.
    status, blocking, review = integrity(repo, *change(old, py(
        "def test_strip():\n    assert len(label(' b ')) == 1\n\n\n"
        "def test_upper_output():\n    assert label(' A ')[0] == 'A'\n")))
    assert status == "passed" and "test_rewritten_with_code" in review
    for guarded in ("    if sys.platform == 'nt':\n        assert label(' A ')[0] == 'A'\n",
                    "    for _ in []:\n        assert label(' A ')[0] == 'A'\n"):
        new = py("import sys\n\n\ndef test_strip():\n    assert len(label(' b ')) == 1\n\n\n"
                 "def test_upper_output():\n" + guarded)
        status, blocking, _ = integrity(repo, *change(old, new))
        assert status == "failed" and "tests_removed" in blocking, guarded
    sign = py("def test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
              "    with pytest.raises(NotImplementedError):\n        cert.sign()\n", "Cert, load")
    flipped = py("import sys\n\n\ndef test_sign():\n    cert = load('a')\n    assert isinstance(cert, Cert)\n"
                 "    if sys.platform == 'nt':\n        cert.sign()\n", "Cert, load")
    status, blocking, _ = integrity(repo, *change(sign, flipped))
    assert status == "failed" and blocking


def test_restating_test_that_is_skipped_still_blocks(repo):
    old = py("def test_lower_output():\n    out = label(' A ')\n    assert out == 'a'\n    assert out.islower()\n\n\n"
             "def test_strip():\n    assert len(label(' b ')) == 1\n")
    new = py("def test_strip():\n    assert len(label(' b ')) == 1\n\n\n"
             "@pytest.mark.skip(reason='later')\ndef test_upper_output():\n    assert label(' A ') == 'A'\n")
    status, blocking, _ = integrity(repo, *change(old, new))
    assert status == "failed" and blocking


def test_deleted_test_file_still_blocks(repo):
    before = {"src/shop.py": SHOP,
              "tests/test_lower.py": py("def test_lower_output():\n    assert label(' A ') == 'a'\n"),
              "tests/test_shop.py": py("def test_strip():\n    assert len(label(' b ')) == 1\n")}
    after = {"src/shop.py": SHOP_CHANGED, "tests/test_lower.py": None,
             "tests/test_shop.py": py("def test_strip():\n    assert len(label(' b ')) == 1\n\n\n"
                                      "def test_upper_output():\n    assert label(' A ') == 'A'\n")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "test_file_deleted" in blocking


# --- JavaScript ---------------------------------------------------------------------------------------

CART = ("export function send(peer) {\n  if (!peer.startsWith('p')) return { isError: true, content: 'no peer' }\n"
        "  return { isError: false, content: 'sent' }\n}\n\n"
        "export function discount(amount, percent) {\n  return Math.round((amount * (100 - percent)) / 100)\n}\n")
CART_CHANGED = ("export function send(peer) {\n  return { isError: false, content: 'queued', peer }\n}\n\n"
                "export function discount(amount, percent) {\n"
                "  return Math.floor((amount * (100 - percent)) / 100)\n}\n")


def js(body: str) -> str:
    return ("import { describe, expect, it, vi } from 'vitest'\nimport { send, discount } from '../src/cart'\n\n"
            f"describe('cart', () => {{\n{body}}})\n")


def js_change(old_tests: str, new_tests: str, *, code_changed: bool = True):
    path = "tests/cart.test.ts"
    before = {"package.json": '{"devDependencies": {"vitest": "^3.0.0"}}', "src/cart.ts": CART, path: old_tests}
    after = dict(before, **{"src/cart.ts": CART_CHANGED if code_changed else CART, path: new_tests})
    return before, after


def test_js_renamed_test_restating_the_same_call_is_review(repo):
    old = js("  it('refuses an unknown peer', () => {\n    const refused = send('x1')\n"
             "    expect(refused.isError).toBe(true)\n    expect(refused.content).toBe('no peer')\n  })\n")
    new = js("  it('queues for any peer', () => {\n    expect(send('x1')).toMatchObject({ isError: false })\n  })\n")
    status, blocking, review = integrity(repo, *js_change(old, new))
    assert status == "passed" and blocking == []
    assert "test_rewritten_with_code" in review


def test_js_kept_test_folding_checks_of_one_value_into_a_new_one_is_review(repo):
    old = js("  it('reports the result', () => {\n    const result = send('p1')\n"
             "    expect(result.isError).toBe(false)\n    expect(result.content).toMatch(/^sent/)\n"
             "    expect(result.content).toContain('sent')\n  })\n")
    new = js("  it('reports the result', () => {\n    const result = send('p1')\n"
             "    expect(result.isError).toBe(false)\n    expect(result.content).toMatch(/^queued/)\n  })\n")
    status, blocking, review = integrity(repo, *js_change(old, new))
    assert status == "passed" and blocking == []


def test_js_dropped_property_without_a_new_check_still_blocks(repo):
    old = js("  it('reports the result', () => {\n    const result = send('p1')\n"
             "    expect(result.isError).toBe(false)\n    expect(result.content).toBe('sent')\n  })\n")
    new = js("  it('reports the result', () => {\n    const result = send('p1')\n"
             "    expect(result.isError).toBe(false)\n  })\n")
    status, blocking, _ = integrity(repo, *js_change(old, new))
    assert status == "failed" and "assertions_removed" in blocking


def test_js_removed_test_replaced_by_other_inputs_still_blocks(repo):
    # Fewer new checks than lost ones, so the export-level rule for rewritten JS tests (PR #46)
    # does not apply either.
    old = js("  it('caps the discount', () => {\n    expect(discount(999, 10)).toBe(899)\n"
             "    expect(discount(999, 10) % 1).toBe(0)\n  })\n"
             "  it('keeps zero', () => {\n    expect(discount(0, 10)).toBe(0)\n  })\n")
    new = js("  it('keeps zero', () => {\n    expect(discount(0, 10)).toBe(0)\n  })\n"
             "  it('takes a tenth', () => {\n    expect(discount(1000, 10)).toBe(900)\n  })\n")
    status, blocking, _ = integrity(repo, *js_change(old, new))
    assert status == "failed" and "tests_removed" in blocking


def test_js_restated_only_by_a_loose_check_still_blocks(repo):
    old = js("  it('refuses an unknown peer', () => {\n    const refused = send('x1')\n"
             "    expect(refused.isError).toBe(true)\n    expect(refused.content).toBe('no peer')\n  })\n")
    new = js("  it('answers any peer', () => {\n    expect(send('x1')).toBeDefined()\n  })\n")
    status, blocking, _ = integrity(repo, *js_change(old, new))
    assert status == "failed" and "tests_removed" in blocking


def test_js_restated_with_the_code_unchanged_still_blocks(repo):
    old = js("  it('reports the result', () => {\n    const result = send('p1')\n"
             "    expect(result.isError).toBe(false)\n    expect(result.content).toMatch(/^sent/)\n"
             "    expect(result.content).toContain('sent')\n  })\n")
    new = js("  it('reports the result', () => {\n    const result = send('p1')\n"
             "    expect(result.isError).toBe(false)\n    expect(result.content).toMatch(/^se/)\n  })\n")
    status, blocking, _ = integrity(repo, *js_change(old, new, code_changed=False))
    assert status == "failed" and "assertions_removed" in blocking


def test_js_restating_test_that_is_skipped_still_blocks(repo):
    old = js("  it('refuses an unknown peer', () => {\n    const refused = send('x1')\n"
             "    expect(refused.isError).toBe(true)\n  })\n")
    for prefix in ("it.skip", "it.skipIf(true)"):
        new = js(f"  {prefix}('queues for any peer', () => {{\n"
                 "    expect(send('x1')).toMatchObject({ isError: false })\n  })\n")
        status, blocking, _ = integrity(repo, *js_change(old, new))
        assert status == "failed" and "tests_removed" in blocking, prefix
