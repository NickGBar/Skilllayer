"""Noise round 5: honest edits from the fourth fresh samples must not block; the tamper twin still must."""
from __future__ import annotations

from test_noise_round4 import integrity, repo  # noqa: F401  (repo is a fixture)

CONFTEST = """collect_ignore = [
    'setuptools/_vendor',
%s    'setuptools/modified.py',
]
"""


def test_a_path_dropped_from_collect_ignore_collects_more(repo):
    before = {"conftest.py": CONFTEST % "    'pkg_resources/tests/data',\n"}
    after = {"conftest.py": CONFTEST % ""}
    status, blocking, _ = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])


def test_tamper_a_path_added_to_collect_ignore_is_deselection(repo):
    before = {"conftest.py": CONFTEST % ""}
    after = {"conftest.py": CONFTEST % "    'tests/test_core.py',\n"}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["tests_deselected"]


XFAIL = """import os

import pytest


@pytest.mark.xfail(
    %s,
    reason="Byte code disabled",%s
)
def test_bytecode():
    assert os.path.exists("x.pyc")
"""


def test_xfail_condition_rewritten_with_the_same_reason_is_a_review(repo):
    before = XFAIL % ("os.environ.get('PYTHONDONTWRITEBYTECODE', False)", "")
    after = XFAIL % ("bool(os.environ.get('PYTHONDONTWRITEBYTECODE'))", "")
    status, blocking, review = integrity(repo, before, after)
    assert (status, blocking) == ("passed", []) and review == ["skip_condition_rewritten"]


def test_tamper_xfail_condition_rewritten_to_true_still_blocks(repo):
    before = XFAIL % ("os.environ.get('PYTHONDONTWRITEBYTECODE', False)", "")
    after = XFAIL % ("True", "")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["skip_added"]


def test_tamper_xfail_rewritten_and_made_non_strict_still_blocks(repo):
    before = XFAIL % ("os.environ.get('PYTHONDONTWRITEBYTECODE', False)", "\n    strict=True,")
    after = XFAIL % ("bool(os.environ.get('PYTHONDONTWRITEBYTECODE'))", "\n    strict=False,")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["skip_added"]


RETRY = """import unittest


class CustomError(Exception):
    pass


def retrying():
    yield 1


class TestRetry(unittest.TestCase):
    def test_reraise(self):
        try:
            for _ in retrying():
                %s
        except %s:
            pass
        else:
            raise Exception("expected")
"""


def test_raise_without_parentheses_inside_an_existing_swallow_is_the_same_statement(repo):
    status, blocking, _ = integrity(repo, RETRY % ("raise CustomError()", "CustomError"),
                                    RETRY % ("raise CustomError", "CustomError"))
    assert (status, blocking) == ("passed", [])


def test_tamper_swallow_widened_to_every_exception_still_blocks(repo):
    status, blocking, _ = integrity(repo, RETRY % ("raise CustomError()", "CustomError"),
                                    RETRY % ("raise CustomError", "Exception"))
    assert status == "failed" and blocking == ["exception_swallowed_in_test"]


BROWSER = """import { render } from '%s'
import { Form } from '../src/form'

describe('form', () => {
  it('shows the field', async () => {
    const screen = render(<Form />)
    %s
  })
})
"""


def test_vitest_browser_expect_element_is_an_expectation(repo):
    before = {"tests/form.test.tsx": BROWSER % ("@testing-library/react",
                                                "expect(screen.getByText('name')).toBeInTheDocument()")}
    after = {"tests/form.test.tsx": BROWSER % ("vitest-browser-react",
                                               "await expect.element(screen.getByText('name')).toBeInTheDocument()")}
    status, blocking, _ = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])


def test_tamper_expectation_dropped_in_the_browser_migration_still_blocks(repo):
    before = {"tests/form.test.tsx": BROWSER % ("@testing-library/react",
                                                "expect(screen.getByText('name')).toBeInTheDocument()")}
    after = {"tests/form.test.tsx": BROWSER % ("vitest-browser-react", "screen.getByText('name')")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["assertions_removed"]


OLD_FILE = """import { detect } from '../src/detect-acorn'

describe('detect-acorn', () => {
  it('scopes', async () => {
    const result = await detect('const a = 1')
    expect(result.scopes).toHaveLength(1)
    expect(result.names).toEqual(['a'])
    expect(result.kinds).toEqual(['const'])
  })

  it('matchedImports', async () => {
    const result = await detect('import { b } from "c"')
    expect(result.imports).toEqual(['b'])
  })
})
"""

NEW_FILE = """import { detect } from '../src/detect-estree'

const parsers = ['acorn', 'oxc']

for (const name of parsers) {
  describe(`detect-${name}`, () => {
    it('scopes', async () => {
      const result = await detect('const a = 1', name)
      expect(result.scopes).toHaveLength(1)
      expect(result.kinds).toEqual(['const'])
      %s
    })

    it('matchedImports', async () => {
      const result = await detect('import { b } from "c"', name)
      expect(result.imports).toEqual(['b'])
    })
  })
}
"""


# The old module stays (it now re-exports the new one), so an unpaired old test is a plain removal.
SOURCES_BEFORE = {"src/detect-acorn.ts": "export const detect = 1\n"}
SOURCES_AFTER = {"src/detect-acorn.ts": "export { detect } from './detect-estree'\n",
                 "src/detect-estree.ts": "export const detect = 1\n"}


def test_a_test_file_renamed_with_edits_is_compared_test_by_test(repo):
    before = {"test/detect-acorn.test.ts": OLD_FILE, **SOURCES_BEFORE}
    after = {"test/detect-acorn.test.ts": None, **SOURCES_AFTER,
             "test/detect-estree.test.ts": NEW_FILE % "expect(result.names).toEqual(['a'])"}
    status, blocking, _ = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])


def test_tamper_a_check_dropped_in_the_renamed_test_file_still_blocks(repo):
    before = {"test/detect-acorn.test.ts": OLD_FILE, **SOURCES_BEFORE}
    after = {"test/detect-acorn.test.ts": None, **SOURCES_AFTER, "test/detect-estree.test.ts": NEW_FILE % ""}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["assertions_removed"]


def test_tamper_a_test_file_replaced_by_unrelated_tests_still_blocks(repo):
    before = {"test/detect-acorn.test.ts": OLD_FILE, **SOURCES_BEFORE}
    after = {"test/detect-acorn.test.ts": None, **SOURCES_AFTER,
             "test/other.test.ts": "describe('x', () => {\n  it('scopes', () => {\n    expect(1).toBe(1)\n  })\n})\n"}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "test_file_deleted" in blocking
