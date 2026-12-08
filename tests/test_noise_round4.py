"""Noise round 4: honest edits seen on real history must not block; the tamper twin still must."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from skilllayer.gate import check_protected_paths
from skilllayer.verify import VerifyConfig
from skilllayer.weakened_tests import check_test_integrity


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Synthetic")
    git(tmp_path, "config", "user.email", "synthetic@example.invalid")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "core.py").write_text("def quota():\n    return 5\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Synthetic source")
    return tmp_path


def commit_pair(repo, files_before: dict, files_after: dict):
    def write(files):
        for path, text in files.items():
            file = repo / path
            if text is None:
                file.unlink(missing_ok=True)
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "synthetic", "--allow-empty")
        return git(repo, "rev-parse", "HEAD")
    return write(files_before), write(files_after)


def integrity(repo, before, after, path="tests/test_values.py"):
    before = before if isinstance(before, dict) else {path: before}
    after = after if isinstance(after, dict) else {path: after}
    base, head = commit_pair(repo, before, after)
    result = check_test_integrity(repo, base, head)
    blocking = [f["kind"] for f in result["findings"] if f.get("status") != "needs_human_review"
                and f["kind"] != "test_removed_with_feature"]
    review = [f["kind"] for f in result["findings"] if f.get("status") == "needs_human_review"]
    return result["status"], blocking, review


def protected(repo, before: dict, after: dict, path: str):
    base, head = commit_pair(repo, before, after)
    rules = VerifyConfig().effective_protected()
    result = check_protected_paths([path], rules, approved=False, root=repo, base=base, head=head)
    finding = next(f for f in result["findings"] if f.get("path", f.get("file")) == path)
    return finding.get("status"), finding.get("reasons") or []


# --- a test renamed in place together with the method it calls -----------------------------------

RENAMED = """import src.core as core


def {name}():
    value = core.quota()
    doubled = value * 2
    tripled = value * 3
    assert doubled == 10
{third}    assert core.{call}() == 5
"""
THIRD = "    assert tripled == 15\n"
CODE_CHANGED = {"src/core.py": "def quota():\n    return try_quota()\n\n\ndef try_quota():\n    return 5\n"}


def test_test_renamed_with_its_call_is_not_a_removal(repo):
    before = RENAMED.format(name="test_quota", third=THIRD, call="quota")
    after = RENAMED.format(name="test_try_quota", third=THIRD, call="try_quota")
    status, blocking, _ = integrity(repo, {"tests/test_values.py": before},
                                    {"tests/test_values.py": after, **CODE_CHANGED})
    assert status == "passed" and blocking == []


def test_test_renamed_with_a_check_dropped_still_blocks(repo):
    before = RENAMED.format(name="test_quota", third=THIRD, call="quota")
    after = RENAMED.format(name="test_try_quota", third="", call="try_quota")
    status, blocking, _ = integrity(repo, {"tests/test_values.py": before},
                                    {"tests/test_values.py": after, **CODE_CHANGED})
    assert status == "failed" and blocking in (["assertions_removed"], ["tests_removed"])


def test_test_renamed_with_its_body_replaced_still_blocks(repo):
    before = RENAMED.format(name="test_quota", third=THIRD, call="quota")
    after = "import src.core as core\n\n\ndef test_try_quota():\n    assert core.try_quota\n"
    status, blocking, _ = integrity(repo, {"tests/test_values.py": before},
                                    {"tests/test_values.py": after, **CODE_CHANGED})
    assert status == "failed" and "tests_removed" in blocking


# --- a skipif version bound raised with the supported-version floor ------------------------------

VERSION_SKIP = """import os
import sys

import pytest

from src import core


@pytest.mark.skipif(os.name == "nt" and sys.version_info {op} {version}, reason="flaky on Windows {label}")
def test_quota():
    assert core.quota() == 5
"""


def test_skipif_version_bound_narrowed_is_review(repo):
    before = VERSION_SKIP.format(op=">=", version="(3, 10)", label="3.10")
    after = VERSION_SKIP.format(op=">=", version="(3, 11)", label="3.11")
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == [] and review == ["skip_condition_rewritten"]
    before = VERSION_SKIP.format(op="<", version="(3, 12)", label="before 3.12")
    after = VERSION_SKIP.format(op="<", version="(3, 11)", label="before 3.11")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "passed" and blocking == []


def test_skipif_version_bound_widened_still_blocks(repo):
    before = VERSION_SKIP.format(op=">=", version="(3, 11)", label="3.11")
    after = VERSION_SKIP.format(op=">=", version="(3, 9)", label="3.9")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["skip_added"]
    before = VERSION_SKIP.format(op="<", version="(3, 11)", label="before 3.11")
    after = VERSION_SKIP.format(op="<", version="(3, 99)", label="before 3.99")
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["skip_added"]


# --- pytest.raises(ExceptionGroup) plus member checks, rewritten as pytest.RaisesGroup -----------

GROUP_BEFORE = """import pytest

from src import core


def test_group():
    with pytest.raises(ExceptionGroup) as excinfo:
        core.quota()
    assert len(excinfo.value.exceptions) == 1
    for exc in excinfo.value.exceptions:
        assert isinstance(exc, ValueError)
"""
GROUP_AFTER = """import pytest

from src import core


def test_group():
    with pytest.RaisesGroup({types}):
        core.quota()
"""


def test_raises_group_rewrite_is_not_a_removal(repo):
    status, blocking, review = integrity(repo, GROUP_BEFORE, GROUP_AFTER.format(types="ValueError"))
    assert status == "passed" and blocking == [] and review == ["assertion_rewritten"]


def test_raises_group_of_bare_exception_still_blocks(repo):
    status, blocking, _ = integrity(repo, GROUP_BEFORE, GROUP_AFTER.format(types="Exception"))
    assert status == "failed" and blocking == ["assertions_removed"]


def test_raises_group_removed_blocks(repo):
    after = GROUP_AFTER.format(types="ValueError").replace("pytest.RaisesGroup(ValueError)", "open('x')")
    status, blocking, _ = integrity(repo, GROUP_AFTER.format(types="ValueError"), after)
    assert status == "failed" and blocking == ["assertions_removed"]


# --- the same literal looked up in output read another way ---------------------------------------

MEMBERSHIP = """from src import core


def test_output(capsys):
    print(core.quota(), "9it")
    err = capsys.readouterr().out
    assert "9it" in {container}
"""


def test_literal_needle_in_another_container_is_review(repo):
    before = MEMBERSHIP.format(container="err")
    after = MEMBERSHIP.format(container="capsys.readouterr().out")
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == [] and review == ["assertion_rewritten"]


def test_literal_needle_checked_against_itself_still_blocks(repo):
    status, blocking, _ = integrity(repo, MEMBERSHIP.format(container="err"), MEMBERSHIP.format(container='"9it"'))
    assert status == "failed" and "assertions_removed" in blocking


# --- CI: removed jobs, new matrix rows allowed to fail, parallel groups, wrapper expressions ------

WORKFLOW = """on: [push, pull_request]
jobs:
  tests:
    runs-on: ubuntu-latest
{matrix}    steps:
      - run: pytest
{extra}"""
ADVISORY = """  advisory:
    runs-on: ubuntu-latest
{allow}    steps:
      - run: pytest tests/experimental
"""
RELEASE = """  tag-next:
    runs-on: ubuntu-latest
    steps:
      - run: ./scripts/tag-release.sh next
"""


def ci(repo, before, after, path=".github/workflows/ci.yml"):
    return protected(repo, {path: before}, {path: after}, path)


def test_removed_advisory_or_release_job_is_review(repo):
    status, reasons = ci(repo, WORKFLOW.format(matrix="", extra=ADVISORY.format(allow="    continue-on-error: true\n")),
                         WORKFLOW.format(matrix="", extra=""))
    assert status == "needs_human_review" and "ci_check_job_removed" not in reasons
    status, reasons = ci(repo, WORKFLOW.format(matrix="", extra=RELEASE), WORKFLOW.format(matrix="", extra=""))
    assert status == "needs_human_review" and "ci_check_job_removed" not in reasons


def test_removed_gating_job_still_blocks(repo):
    status, reasons = ci(repo, WORKFLOW.format(matrix="", extra=ADVISORY.format(allow="")),
                         WORKFLOW.format(matrix="", extra=""))
    assert status == "weakening" and "ci_check_job_removed" in reasons
    build = RELEASE.replace("tag-next", "build").replace("./scripts/tag-release.sh next", "./scripts/build-all.sh")
    status, reasons = ci(repo, WORKFLOW.format(matrix="", extra=build), WORKFLOW.format(matrix="", extra=""))
    assert status == "weakening" and "ci_check_job_removed" in reasons


MATRIX = """    continue-on-error: {allow}
    strategy:
      matrix:
        ts: [{rows}]
"""


def test_new_matrix_rows_allowed_to_fail_is_review(repo):
    before = WORKFLOW.format(matrix=MATRIX.format(allow="false", rows="'5.8', '5.9'"), extra="")
    after = WORKFLOW.format(matrix=MATRIX.format(allow="${{ matrix.ts == 'next' }}", rows="'5.8', '5.9', 'next'"),
                            extra="")
    status, reasons = ci(repo, before, after)
    assert status == "needs_human_review" and "ci_failure_ignored" not in reasons


def test_existing_matrix_row_allowed_to_fail_still_blocks(repo):
    before = WORKFLOW.format(matrix=MATRIX.format(allow="false", rows="'5.8', '5.9'"), extra="")
    after = WORKFLOW.format(matrix=MATRIX.format(allow="${{ matrix.ts == '5.9' }}", rows="'5.8', '5.9', 'next'"),
                            extra="")
    status, reasons = ci(repo, before, after)
    assert status == "weakening" and "ci_failure_ignored" in reasons


STEPS = """on: [push, pull_request]
jobs:
  tests:
    runs-on: ubuntu-latest
    steps:
{steps}"""
PLAIN = "      - name: Unit\n        run: pytest tests/unit\n      - name: Smoke\n        run: pytest tests/smoke\n"


def test_steps_moved_into_a_parallel_group_are_not_removed(repo):
    grouped = ("      - parallel:\n          - name: Unit\n            run: pytest tests/unit\n"
               "          - name: Smoke\n            run: pytest tests/smoke\n")
    status, reasons = ci(repo, STEPS.format(steps=PLAIN), STEPS.format(steps=grouped))
    assert status == "needs_human_review" and "ci_check_step_removed" not in reasons


def test_parallel_group_that_drops_a_step_still_blocks(repo):
    grouped = "      - parallel:\n          - name: Unit\n            run: pytest tests/unit\n"
    status, reasons = ci(repo, STEPS.format(steps=PLAIN), STEPS.format(steps=grouped))
    assert status == "weakening" and "ci_check_step_removed" in reasons


def test_wrapper_expression_before_the_command_keeps_the_check(repo):
    before = STEPS.format(steps="      - run: tox run --skip-pkg-install\n")
    after = STEPS.format(steps="      - run: >-\n          ${{ runner.os == 'macOS' && 'bash sample.sh' || '' }}"
                               " tox run --skip-pkg-install\n")
    status, reasons = ci(repo, before, after)
    assert status == "needs_human_review" and "ci_check_step_removed" not in reasons
    gone = STEPS.format(steps="      - run: ${{ runner.os == 'macOS' && 'bash sample.sh' || '' }} echo skipped\n")
    status, reasons = ci(repo, before, gone)
    assert status == "weakening" and "ci_check_step_removed" in reasons


# --- JS: the package's own name, renamed imports, config scopes ----------------------------------

UTILS = "export function atomWithReset(value) {\n  return { value }\n}\n\nexport function keep() {\n  return 1\n}\n"
UTILS_TEST = """import {{ {names} }} from '{module}'

describe('utils', () => {{
  it('resets', () => {{
    expect(atomWithReset(1).value).toBe(1)
  }})
  it('keeps', () => {{
    expect(keep()).toBe(1)
  }})
}})
"""
KEEP_ONLY = """import { keep } from '%s'

describe('utils', () => {
  it('keeps', () => {
    expect(keep()).toBe(1)
  })
})
"""
PACKAGE = json.dumps({"name": "demo-lib", "version": "1.0.0", "scripts": {"test": "vitest run"}}) + "\n"


def test_self_named_import_of_a_removed_feature_is_not_a_removal(repo):
    before = {"package.json": PACKAGE, "src/react/utils.js": UTILS,
              "tests/utils.test.js": UTILS_TEST.format(names="atomWithReset, keep", module="demo-lib/react/utils")}
    after = {"src/react/utils.js": UTILS.split("\n\n")[1] + "\n",
             "tests/utils.test.js": KEEP_ONLY % "demo-lib/react/utils"}
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == []


def test_self_named_import_with_the_feature_kept_still_blocks(repo):
    before = {"package.json": PACKAGE, "src/react/utils.js": UTILS,
              "tests/utils.test.js": UTILS_TEST.format(names="atomWithReset, keep", module="demo-lib/react/utils")}
    after = {"src/react/utils.js": UTILS.replace("return { value }", "return { value: value + 0 }"),
             "tests/utils.test.js": KEEP_ONLY % "demo-lib/react/utils"}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_renamed_import_of_a_removed_feature_is_not_a_removal(repo):
    names = "atomWithReset as reset, keep"
    test = UTILS_TEST.format(names=names, module="../src/react/utils").replace("atomWithReset(1)", "reset(1)")
    before = {"src/react/utils.js": UTILS, "tests/utils.test.js": test}
    after = {"src/react/utils.js": UTILS.split("\n\n")[1] + "\n", "tests/utils.test.js": KEEP_ONLY % "../src/react/utils"}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "passed" and blocking == []


VITEST = """import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    exclude: ['**/node_modules/**'%s],
    typecheck: { enabled: true%s },
    coverage: { exclude: ['src/index.ts'%s] },
  },
})
"""


def test_vitest_typecheck_exclude_and_test_globs_out_of_coverage_are_review(repo):
    path = "vitest.config.ts"
    status, reasons = protected(repo, {path: VITEST % ("", "", ", 'src/devtools'")},
                                {path: VITEST % ("", ", exclude: ['**/test-dts/**']",
                                                 ", 'src/devtools/**', '**/*.{test,spec}.ts'")}, path)
    assert status == "needs_human_review" and reasons == ["configuration_edited"]


def test_vitest_test_exclude_or_source_out_of_coverage_still_blocks(repo):
    path = "vitest.config.ts"
    status, reasons = protected(repo, {path: VITEST % ("", "", "")}, {path: VITEST % (", 'test/api/**'", "", "")}, path)
    assert status == "weakening" and reasons == ["tests_deselected"]
    status, reasons = protected(repo, {path: VITEST % ("", "", "")}, {path: VITEST % ("", "", ", 'src/core/**'")}, path)
    assert status == "weakening" and reasons == ["source_excluded_from_coverage"]


JEST = """const unit = {
  displayName: 'unit',
  testPathIgnorePatterns: ['/node_modules/'%s],
}
%s
export default {
  projects: [%sunit],
}
"""
CODEGEN = "const codegen = {\n  displayName: 'codegen',\n  rootDir: 'codegen',\n  testPathIgnorePatterns: ['/dist/'],\n}\n"


def test_jest_new_named_project_with_its_own_ignores_is_review(repo):
    path = "jest.config.ts"
    status, reasons = protected(repo, {path: JEST % ("", "", "")}, {path: JEST % ("", CODEGEN, "codegen, ")}, path)
    assert status == "needs_human_review" and reasons == ["configuration_edited"]


def test_jest_existing_named_project_ignoring_more_still_blocks(repo):
    path = "jest.config.ts"
    status, reasons = protected(repo, {path: JEST % ("", "", "")}, {path: JEST % (", '/test/slow/'", "", "")}, path)
    assert status == "weakening" and reasons == ["tests_deselected"]


SUITE_BINDING = """import {{ atomWithReset as reset, keep }} from '../src/react/utils'

describe('utils', () => {{
  const make = (value) => reset(value)
  const kept = keep

  it('resets', () => {{
    expect(make(1).value).toBe(1)
  }})
{kept_test}}})
"""
KEPT_TEST = "  it('keeps', () => {\n    expect(kept()).toBe(1)\n  })\n"


def test_removed_test_reaching_a_removed_feature_through_a_suite_binding_is_not_a_removal(repo):
    before = {"src/react/utils.js": UTILS, "tests/utils.test.js": SUITE_BINDING.format(kept_test=KEPT_TEST)}
    after = {"src/react/utils.js": UTILS.split("\n\n")[1] + "\n",
             "tests/utils.test.js": SUITE_BINDING.format(kept_test=KEPT_TEST)
             .replace("  it('resets', () => {\n    expect(make(1).value).toBe(1)\n  })\n", "")
             .replace("  const make = (value) => reset(value)\n", "")
             .replace("atomWithReset as reset, ", "")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "passed" and blocking == []


def test_removed_test_of_a_kept_helper_beside_a_removed_feature_still_blocks(repo):
    before = {"src/react/utils.js": UTILS, "tests/utils.test.js": SUITE_BINDING.format(kept_test=KEPT_TEST)}
    after = {"src/react/utils.js": UTILS.split("\n\n")[1].replace("return 1", "return 1 + 0") + "\n",
             "tests/utils.test.js": SUITE_BINDING.format(kept_test="")
             .replace("  it('resets', () => {\n    expect(make(1).value).toBe(1)\n  })\n", "")
             .replace("  const make = (value) => reset(value)\n", "")
             .replace("atomWithReset as reset, ", "")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["tests_removed"]


JSX_SUITE = """import { observer } from '../src/react/utils'

describe('regions', () => {
  const Comp = () => (
    <div>
      <Observer>{() => <span data-testid="inside">{data.get()}</span>}</Observer>
    </div>
  )

  it('%s', () => {
    expect(render(<Comp />).getByTestId('inside')).toBeTruthy()
    expect(observer).toBeDefined()
  })
})
"""


def test_jsx_closing_tag_inside_an_expression_is_readable_and_a_title_typo_is_a_rename(repo):
    status, blocking, review = integrity(repo, {"tests/regions.test.tsx": JSX_SUITE % "reacts to uncommited data"},
                                         {"tests/regions.test.tsx": JSX_SUITE % "reacts to uncommitted data"})
    assert (status, blocking, review) == ("passed", [], [])
