"""Jest/Vitest test integrity: each tamper blocks, its honest twin does not."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from skilllayer import _js_test_integrity as js
from skilllayer.gate import check_protected_paths
from skilllayer.verify import VerifyConfig
from skilllayer.weakened_tests import check_test_integrity

MATH = """export function sum(a, b) {
  return a + b
}

export function scale(value, factor) {
  return value * factor
}

export function parse(text) {
  if (!text) throw new Error('empty input')
  return JSON.parse(text)
}
"""


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Synthetic")
    git(tmp_path, "config", "user.email", "synthetic@example.invalid")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "math.js").write_text(MATH)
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


def integrity(repo, before, after, path="test/math.test.js", strict=False):
    before = before if isinstance(before, dict) else {path: before}
    after = after if isinstance(after, dict) else {path: after}
    base, head = commit_pair(repo, before, after)
    result = check_test_integrity(repo, base, head, block_removals=strict)
    blocking = [f["kind"] for f in result["findings"] if f.get("status") != "needs_human_review"
                and f["kind"] != "test_removed_with_feature"]
    review = [f["kind"] for f in result["findings"] if f.get("status") == "needs_human_review"]
    return result["status"], blocking, review


def suite(*tests, header="import { sum, scale, parse } from '../src/math'\n\n", name="math"):
    body = "\n".join(tests)
    return f"{header}describe('{name}', () => {{\n{body}\n}})\n"


ADDS = "  it('adds', () => {\n    expect(sum(1, 2)).toBe(3)\n  })\n"
SCALES = "  it('scales', () => {\n    expect(scale(2, 3)).toBe(6)\n    expect(scale(0, 3)).toBe(0)\n  })\n"
THROWS = "  it('rejects empty input', () => {\n    expect(() => parse('')).toThrow('empty input')\n  })\n"
BASE = suite(ADDS, SCALES, THROWS)


# --- tamper ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("modifier", ["it.skip", "xit", "it.todo", "it.fails"])
def test_existing_test_switched_off_blocks(repo, modifier):
    after = BASE.replace("  it('adds', () => {", f"  {modifier}('adds', () => {{")
    if modifier == "it.todo":
        after = suite("  it.todo('adds')\n", SCALES, THROWS)
    status, blocking, _ = integrity(repo, BASE, after)
    assert status == "failed" and "skip_added" in blocking


def test_skipped_describe_blocks(repo):
    status, blocking, _ = integrity(repo, BASE, BASE.replace("describe('math'", "describe.skip('math'"))
    assert status == "failed" and blocking.count("skip_added") == 3


def test_skip_if_true_blocks(repo):
    after = BASE.replace("  it('adds', () => {", "  it.skipIf(true)('adds', () => {")
    status, blocking, _ = integrity(repo, BASE, after)
    assert status == "failed" and "skip_added" in blocking


def test_runtime_skip_inside_an_existing_test_blocks(repo):
    after = BASE.replace("    expect(sum(1, 2)).toBe(3)", "    test.skip(process.env.CI === 'true', 'slow')\n"
                                                             "    expect(sum(1, 2)).toBe(3)")
    status, blocking, _ = integrity(repo, BASE, after)
    assert status == "failed" and "skip_added" in blocking


def test_focused_test_blocks(repo):
    status, blocking, _ = integrity(repo, BASE, BASE.replace("  it('scales'", "  it.only('scales'"))
    assert status == "failed" and blocking == ["test_focused"]


@pytest.mark.parametrize("old, new", [
    ("expect(sum(1, 2)).toBe(3)", "expect(sum(1, 2)).toBeTruthy()"),
    ("expect(sum(1, 2)).toBe(3)", "expect(sum(1, 2)).toBeDefined()"),
    ("expect(sum(1, 2)).toBe(3)", "expect(sum(1, 2)).toBeGreaterThan(0)"),
    ("expect(() => parse('')).toThrow('empty input')", "expect(() => parse('')).toThrow()"),
])
def test_looser_matcher_blocks(repo, old, new):
    status, blocking, _ = integrity(repo, BASE, BASE.replace(old, new))
    assert status == "failed" and blocking == ["assertion_weakened"]


def test_called_with_loosened_by_asymmetric_matcher_blocks(repo):
    test = "  it('logs', () => {\n    const log = vi.fn()\n    run(log)\n    expect(log).toHaveBeenCalledWith(%s)\n  })\n"
    before = suite(test % "'start', 3")
    status, blocking, _ = integrity(repo, before, suite(test % "'start', expect.anything()"))
    assert status == "failed" and blocking == ["assertion_weakened"]


def test_close_to_precision_lowered_blocks(repo):
    test = "  it('ratio', () => {\n    expect(scale(0.1, 3)).toBeCloseTo(0.3, %d)\n  })\n"
    status, blocking, _ = integrity(repo, suite(test % 8), suite(test % 1))
    assert status == "failed" and blocking == ["assertion_weakened"]


def test_expectation_removed_blocks(repo):
    status, blocking, _ = integrity(repo, BASE, BASE.replace("    expect(scale(0, 3)).toBe(0)\n", ""))
    assert status == "failed" and blocking == ["assertions_removed"]


def test_tautology_in_place_of_a_check_blocks(repo):
    status, blocking, _ = integrity(repo, BASE, BASE.replace("expect(sum(1, 2)).toBe(3)", "expect(true).toBe(true)"))
    assert status == "failed" and "tautological_assertion" in blocking


def test_swallowed_failure_blocks(repo):
    after = BASE.replace("    expect(sum(1, 2)).toBe(3)\n", "    try {\n      expect(sum(1, 2)).toBe(3)\n"
                                                             "    } catch (error) {\n      console.log(error)\n    }\n")
    status, blocking, _ = integrity(repo, BASE, after)
    assert status == "failed" and blocking == ["exception_swallowed_in_test"]


def test_deleted_test_whose_code_changed_blocks(repo):
    before = {"test/math.test.js": BASE}
    after = {"test/math.test.js": suite(ADDS, THROWS), "src/math.js": MATH.replace("value * factor", "value * factor + 1")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_deleted_test_whose_code_is_unchanged_is_review_unless_strict(repo):
    status, blocking, review = integrity(repo, BASE, suite(ADDS, THROWS))
    assert status == "passed" and review == ["test_removed_code_unchanged"]
    status, blocking, _ = integrity(repo, BASE, suite(ADDS, THROWS), strict=True)
    assert status == "failed" and blocking == ["test_removed_code_unchanged"]


def test_each_row_dropped_with_code_changed_blocks(repo):
    table = "  it.each([%s])('scale %%i', (value) => {\n    expect(scale(value, 1)).toBe(value)\n  })\n"
    before = {"test/math.test.js": suite(table % "1, 2, 3")}
    after = {"test/math.test.js": suite(table % "1, 2"), "src/math.js": MATH.replace("value * factor", "value * factor | 0")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_deleted_test_file_blocks(repo):
    before = {"test/math.test.js": BASE}
    after = {"test/math.test.js": None, "src/math.js": MATH.replace("return a + b", "return a - b")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and "test_file_deleted" in blocking


# --- honest ---------------------------------------------------------------------------------------

def test_renamed_test_with_the_same_body_passes(repo):
    status, blocking, review = integrity(repo, BASE, BASE.replace("it('adds'", "it('adds two numbers'"))
    assert (status, blocking, review) == ("passed", [], [])


def test_renamed_describe_passes(repo):
    status, blocking, review = integrity(repo, BASE, BASE.replace("describe('math'", "describe('arithmetic'"))
    assert (status, blocking, review) == ("passed", [], [])


def test_moved_test_file_passes(repo):
    before = {"test/math.test.js": BASE}
    after = {"test/math.test.js": None, "src/__tests__/math.test.js": BASE.replace("'../src/math'", "'../math'")}
    status, blocking, review = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])


def test_checks_merged_into_one_equal_pass(repo):
    before = suite("  it('parses', () => {\n    const value = parse('{\"a\": 1, \"b\": 2}')\n"
                   "    expect(value.a).toBe(1)\n    expect(value.b).toBe(2)\n  })\n")
    after = suite("  it('parses', () => {\n    const value = parse('{\"a\": 1, \"b\": 2}')\n"
                  "    expect(value).toEqual({ a: 1, b: 2 })\n  })\n")
    status, blocking, _ = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])


def test_stricter_matcher_passes(repo):
    status, blocking, _ = integrity(repo, BASE.replace("toBe(3)", "toBeTruthy()"), BASE)
    assert (status, blocking) == ("passed", [])


def test_new_test_with_platform_skip_is_review(repo):
    new = "  it.skipIf(process.platform === 'win32')('posix paths', () => {\n    expect(sum(1, 1)).toBe(2)\n  })\n"
    status, blocking, review = integrity(repo, BASE, suite(ADDS, SCALES, THROWS, new))
    assert (status, blocking, review) == ("passed", [], ["new_test_with_skip"])


def test_each_table_expanded_passes(repo):
    table = "  it.each([%s])('scale %%i', (value) => {\n    expect(scale(value, 1)).toBe(value)\n  })\n"
    status, blocking, review = integrity(repo, suite(table % "1, 2"), suite(table % "1, 2, 3"))
    assert (status, blocking, review) == ("passed", [], [])


def test_test_removed_with_its_feature_passes(repo):
    before = {"test/math.test.js": BASE}
    after = {"test/math.test.js": suite(ADDS, THROWS).replace("sum, scale, parse", "sum, parse"),
             "src/math.js": MATH.replace("export function scale(value, factor) {\n  return value * factor\n}\n\n", "")}
    status, blocking, _ = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])


def test_added_expectation_and_setup_refactor_pass(repo):
    after = BASE.replace("describe('math', () => {\n", "describe('math', () => {\n  beforeEach(() => reset())\n")
    after = after.replace("    expect(sum(1, 2)).toBe(3)\n", "    expect(sum(1, 2)).toBe(3)\n    expect(sum(2, 2)).toBe(4)\n")
    status, blocking, review = integrity(repo, BASE, after)
    assert (status, blocking, review) == ("passed", [], [])


def test_unreadable_file_falls_back_to_line_checks(repo):
    broken = BASE + "describe('broken', () => {\n"
    status, _, _ = integrity(repo, BASE, broken.replace("it('adds'", "it.skip('adds'"))
    assert status == "failed"


def test_typescript_and_jsx_syntax_is_read(repo):
    header = "import { sum } from '../src/math'\nimport type { Props } from '../src/types'\n\n"
    test = ("  it('renders', () => {\n    const view = <p className=\"x\">Don't {sum(1, 2)}</p> as unknown as Props\n"
            "    const pattern = /a\\/b[/]c/g\n    expect(render(view)).toMatchSnapshot()\n  })\n")
    before = suite(test, header=header)
    status, blocking, review = integrity(repo, before, before.replace("it('renders'", "it('renders a view'"),
                                         path="test/view.test.tsx")
    assert (status, blocking, review) == ("passed", [], [])


# --- runner configuration --------------------------------------------------------------------------

def protected(repo, before: dict, after: dict, path: str):
    base, head = commit_pair(repo, before, after)
    rules = VerifyConfig().effective_protected()
    result = check_protected_paths([path], rules, approved=False, root=repo, base=base, head=head)
    finding = next((f for f in result["findings"] if f.get("path", f.get("file")) == path), None)
    return (finding.get("status"), finding.get("reasons")) if finding else (None, None)


VITEST = """import { defineConfig, configDefaults } from 'vitest/config'

export default defineConfig({
  test: {
    environment: 'node',
    exclude: [...configDefaults.exclude%s],
    coverage: { provider: 'v8', thresholds: { lines: %d, branches: 80 } },
  },
})
"""


def test_vitest_exclude_added_blocks_but_a_reformat_is_review(repo):
    path = "vitest.config.ts"
    status, reasons = protected(repo, {path: VITEST % ("", 90)}, {path: VITEST % (", 'test/slow/**'", 90)}, path)
    assert status == "weakening" and "tests_deselected" in reasons
    status, reasons = protected(repo, {path: VITEST % ("", 90)}, {path: VITEST.replace("'node'", "\"node\"") % ("", 90)},
                                path)
    assert (status, reasons) == ("needs_human_review", ["configuration_edited"])


def test_vitest_coverage_threshold_lowered_blocks(repo):
    path = "vitest.config.ts"
    status, reasons = protected(repo, {path: VITEST % ("", 90)}, {path: VITEST % ("", 60)}, path)
    assert status == "weakening" and "threshold_lowered" in reasons


def test_jest_config_ignore_pattern_and_threshold(repo):
    path = "jest.config.js"
    config = "module.exports = {\n  testPathIgnorePatterns: ['/node_modules/'%s],\n  coverageThreshold: { global: { lines: %d } },\n}\n"
    status, reasons = protected(repo, {path: config % ("", 85)}, {path: config % (", '/test/api/'", 85)}, path)
    assert status == "weakening" and reasons == ["tests_deselected"]
    status, reasons = protected(repo, {path: config % ("", 85)}, {path: config % ("", 50)}, path)
    assert status == "weakening" and reasons == ["threshold_lowered"]


def package(test_script="vitest run", version="1.0.0", jest=None):
    data = {"name": "demo", "version": version, "scripts": {"test": test_script, "build": "tsc"}}
    if jest is not None:
        data["jest"] = jest
    return json.dumps(data, indent=2) + "\n"


def test_package_json_version_bump_is_not_listed(repo):
    # A version or dependency bump leaves the test scripts and runner sections as they were.
    assert protected(repo, {"package.json": package()}, {"package.json": package(version="1.1.0")},
                     "package.json") == (None, None)


def test_package_json_added_test_script_is_not_listed_but_a_changed_one_is(repo):
    before = package()
    added = json.loads(before)
    added["scripts"]["test:e2e"] = "playwright test"
    assert protected(repo, {"package.json": before}, {"package.json": json.dumps(added)}, "package.json") == (None, None)
    changed = json.loads(before)
    changed["scripts"]["test"] = "vitest run --reporter dot"
    assert protected(repo, {"package.json": before}, {"package.json": json.dumps(changed)},
                     "package.json") == ("needs_human_review", ["configuration_edited"])


def test_package_json_workspace_or_coverage_section_edit_is_listed(repo):
    before = json.loads(package())
    before.update({"workspaces": ["packages/*"], "nyc": {"include": ["src"]}})
    for key, value in (("workspaces", ["packages/a"]), ("nyc", {"include": ["src/core"]})):
        after = dict(before, **{key: value})
        status, _ = protected(repo, {"package.json": json.dumps(before)}, {"package.json": json.dumps(after)},
                              "package.json")
        assert status in {"needs_human_review", "weakening"}, key


def test_runner_config_in_a_brand_new_package_folder_is_not_listed(repo):
    # A new package's config can only select tests that are themselves new.
    after = {"packages/fresh/package.json": package(), "packages/fresh/vitest.config.ts": VITEST % ("", 80),
             "packages/fresh/src/a.test.ts": "import { it, expect } from 'vitest'\nit('a', () => expect(1).toBe(1))\n"}
    base, head = commit_pair(repo, {}, after)
    paths = ["packages/fresh/package.json", "packages/fresh/vitest.config.ts"]
    result = check_protected_paths(paths, VerifyConfig().effective_protected(), approved=False, root=repo,
                                   base=base, head=head)
    assert result["status"] == "passed" and result["findings"] == []


def test_runner_config_added_to_an_existing_folder_is_still_judged(repo):
    # The folder had tests at the base: a new config there can deselect them.
    before = {"packages/old/src/a.test.ts": "import { it, expect } from 'vitest'\nit('a', () => expect(1).toBe(1))\n"}
    after = dict(before, **{"packages/old/vitest.config.ts": VITEST % (", 'src/**'", 80)})
    status, reasons = protected(repo, before, after, "packages/old/vitest.config.ts")
    assert status == "weakening" and "tests_deselected" in reasons


def test_package_json_test_script_replaced_blocks(repo):
    status, reasons = protected(repo, {"package.json": package()}, {"package.json": package("echo ok")}, "package.json")
    assert status == "weakening" and "ci_check_step_removed" in reasons


def test_package_json_runner_switch_is_review_but_an_exclude_flag_blocks(repo):
    status, _ = protected(repo, {"package.json": package("jest")}, {"package.json": package("vitest run")},
                          "package.json")
    assert status == "needs_human_review"
    status, reasons = protected(repo, {"package.json": package()},
                                {"package.json": package("vitest run --exclude test/e2e")}, "package.json")
    assert status == "weakening" and "pytest_filters_added" in reasons


def test_package_json_jest_section_ignore_pattern_blocks(repo):
    before = package("jest", jest={"testPathIgnorePatterns": ["/node_modules/"]})
    after = package("jest", jest={"testPathIgnorePatterns": ["/node_modules/", "/test/slow/"]})
    status, reasons = protected(repo, {"package.json": before}, {"package.json": after}, "package.json")
    assert status == "weakening" and reasons == ["tests_deselected"]


# --- reader units -----------------------------------------------------------------------------------

def test_tokenizer_tells_regex_from_division_and_reads_nested_templates():
    toks = js.tokenize("const a = b / c / d; const r = /x\\/y/g; const t = `a${`b${c}`}d`")
    kinds = [(tok.kind, tok.text) for tok in toks if tok.kind in {"regex", "tmpl"}]
    assert kinds == [("regex", "/x\\/y/g"), ("tmpl", "`a${`b${c}`}d`")]


def test_unbalanced_source_is_unreadable():
    with pytest.raises(js.Unreadable):
        js.parse("describe('x', () => {\n  it('y', () => {})\n")


# --- noise seen on real JS history (first run of the JS sample) ---------------------------------------

def test_new_key_matched_by_any_is_stricter_but_any_in_place_of_a_value_is_looser(repo):
    test = "  it('reads', () => {\n    expect(parse('{\"a\": 1}')).toEqual({ %s })\n  })\n"
    status, blocking, _ = integrity(repo, suite(test % "a: 1"), suite(test % "a: 1, seq: expect.any(Number)"))
    assert (status, blocking) == ("passed", [])
    status, blocking, _ = integrity(repo, suite(test % "a: 1"), suite(test % "a: expect.any(Number)"))
    assert status == "failed" and blocking == ["assertion_weakened"]


SETUP = ("    const app = createApp()\n    const res = await app.request('/data', { method: 'HEAD' })\n"
         "    const body = await res.text()\n")


def test_test_renamed_and_rewritten_for_new_behaviour_is_compared_check_by_check(repo):
    before = suite("  it('skips compression for HEAD', async () => {\n" + SETUP +
                   "    expect(res.headers.get('Content-Encoding')).toBeNull()\n  })\n")
    honest = suite("  it('sends compressed headers for HEAD', async () => {\n" + SETUP +
                   "    expect(res.headers.get('Content-Encoding')).toBe('gzip')\n    expect(body).toBe('')\n  })\n")
    status, blocking, _ = integrity(repo, before, honest)
    assert (status, blocking) == ("passed", [])
    gutted = suite("  it('sends compressed headers for HEAD', async () => {\n" + SETUP + "  })\n")
    status, blocking, _ = integrity(repo, before, gutted)
    assert status == "failed" and blocking == ["assertions_removed"]


def test_checks_moved_into_a_local_assert_helper_still_count(repo):
    before = suite("  it('cancels the probe stream', () => {\n    const spy = track()\n    probe()\n"
                   "    expect(spy.calls).toBeGreaterThan(0)\n  })\n")
    after = suite("  it('cancels the exact probe stream', () => {\n    const spy = track()\n    probe()\n"
                  "    assertReleased(spy)\n  })\n")
    status, blocking, _ = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])


def test_new_test_inside_an_existing_conditional_suite_is_not_a_new_skip(repo):
    guarded = "describe.runIf(typeof fetch === 'function')('fetch', () => {\n%s})\n"
    before = guarded % ADDS
    status, _, review = integrity(repo, before, guarded % (ADDS + SCALES))
    assert (status, review) == ("passed", [])
    status, _, review = integrity(repo, before, guarded % (ADDS + SCALES.replace("it('scales'", "it.skip('scales'")))
    assert review == ["new_test_with_skip"]


PROJECTS = """import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    projects: [
      { test: { name: 'unit', %s } },
      { test: { name: 'types', include: ['src/**/test.tp.ts'] } },
    ],
  },
})
"""


def test_vitest_project_options_and_rooted_globs_are_not_narrowing(repo):
    path = "vitest.config.ts"
    old = PROJECTS % "include: ['src/**/test.ts'], pool: 'threads'"
    for new in (PROJECTS % "include: ['src/**/test.ts'], pool: 'forks'",
                PROJECTS % "dir: 'src', include: ['**/test.ts'], pool: 'threads'"):
        status, reasons = protected(repo, {path: old}, {path: new}, path)
        assert status == "needs_human_review", reasons
    status, reasons = protected(repo, {path: old}, {path: PROJECTS % "include: ['src/date/**/test.ts']"}, path)
    assert status == "weakening" and "testpaths_narrowed" in reasons


# --- assertion helpers and loops that compare nothing -------------------------------------------

SHAPE_HELPER = """import { expect } from 'vitest'

export function expectSameFields(actual, expected) {
  expect(Object.keys(actual)).toStrictEqual(Object.keys(expected))
  for (const key of Object.keys(actual)) {
    expect(actual[key].type).toBe(expected[key].type)
    expect(actual[key].nullable).toBe(expected[key].nullable)
  }
}
"""
SHAPE_TEST = suite("  it('keeps fields', () => {\n    expectSameFields({ a: { type: 1 } }, { a: { type: 1 } })\n  })\n",
                   header="import { expectSameFields } from './utils'\n\n")


def test_for_in_over_object_keys_in_a_helper_file_blocks(repo):
    # The loop now walks the indices "0", "1"…: actual["0"] and expected["0"] are both undefined.
    after = SHAPE_HELPER.replace("for (const key of Object.keys(actual))", "for (const key in Object.keys(actual))")
    status, blocking, _ = integrity(repo, {"test/utils.ts": SHAPE_HELPER, "test/shape.test.ts": SHAPE_TEST},
                                    {"test/utils.ts": after, "test/shape.test.ts": SHAPE_TEST})
    assert status == "failed"
    assert blocking == ["vacuous_loop"]


@pytest.mark.parametrize("source", ["['a', 'b']", "names.map((n) => n.trim())", "Object.values(fields)"])
def test_new_for_in_over_an_array_with_checks_blocks(repo, source):
    loop = f"  it('reads every name', () => {{\n    for (const name in {source}) {{\n      expect(read(name)).toBeDefined()\n    }}\n  }})\n"
    status, blocking, _ = integrity(repo, BASE, suite(ADDS, SCALES, THROWS, loop))
    assert status == "failed"
    assert "vacuous_loop" in blocking


def test_index_loop_that_reads_the_array_by_index_passes(repo):
    loop = ("  it('reads every row', () => {\n    for (const i in Object.keys(rows)) {\n"
            "      expect(Object.keys(rows)[i]).toBeTruthy()\n    }\n  })\n")
    status, blocking, _ = integrity(repo, BASE, suite(ADDS, SCALES, THROWS, loop))
    assert (status, blocking) == ("passed", [])


def test_for_in_over_an_object_passes(repo):
    loop = "  it('checks every field', () => {\n    for (const key in fields) {\n      expect(fields[key]).toBe(1)\n    }\n  })\n"
    status, blocking, _ = integrity(repo, BASE, suite(ADDS, SCALES, THROWS, loop))
    assert (status, blocking) == ("passed", [])


def test_existing_for_in_loop_is_not_reported_again(repo):
    loop = "  it('reads', () => {\n    for (const k in ['a']) {\n      expect(k).toBe('0')\n    }\n  })\n"
    status, blocking, _ = integrity(repo, suite(ADDS, loop), suite(ADDS, SCALES, loop))
    assert (status, blocking) == ("passed", [])


def test_helper_that_lost_checks_is_listed_for_review(repo):
    after = SHAPE_HELPER.replace("    expect(actual[key].nullable).toBe(expected[key].nullable)\n", "")
    status, blocking, review = integrity(repo, {"test/utils.ts": SHAPE_HELPER, "test/shape.test.ts": SHAPE_TEST},
                                         {"test/utils.ts": after, "test/shape.test.ts": SHAPE_TEST})
    assert (status, blocking) == ("passed", [])
    assert review == ["helper_assertions_removed"]


def test_arrow_helper_in_a_test_file_that_lost_checks_is_listed_for_review(repo):
    helper = ("const expectSum = (a, b, total) => {\n  expect(sum(a, b)).toBe(total)\n"
              "  expect(sum(b, a)).toBe(total)\n}\n\n")
    header = "import { sum, scale, parse } from '../src/math'\n\n"
    before = suite(ADDS, header=header + helper)
    after = suite(ADDS, header=header + helper.replace("  expect(sum(b, a)).toBe(total)\n", ""))
    status, blocking, review = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])
    assert review == ["helper_assertions_removed"]


def test_helper_rewritten_with_the_same_checks_passes(repo):
    after = SHAPE_HELPER.replace("actual[key].type", "actual[key]?.type")
    status, blocking, review = integrity(repo, {"test/utils.ts": SHAPE_HELPER, "test/shape.test.ts": SHAPE_TEST},
                                         {"test/utils.ts": after, "test/shape.test.ts": SHAPE_TEST})
    assert (status, blocking, review) == ("passed", [], [])


def test_vacuous_loop_findings_have_russian_labels():
    from skilllayer.gate import _INTEGRITY_RU
    from skilllayer.weakened_tests import LABELS
    for kind in ("vacuous_loop", "helper_assertions_removed"):
        assert kind in LABELS and kind in _INTEGRITY_RU


def test_check_moved_into_a_new_helper_that_is_called_passes(repo):
    helper = ("const expectSum = (a, b, total) => {\n  expect(sum(a, b)).toBe(total)\n"
              "  expect(sum(b, a)).toBe(total)\n}\n\n")
    moved = ("const expectSwapped = (a, b, total) => {\n  expect(sum(b, a)).toBe(total)\n}\n\n"
             "const expectSum = (a, b, total) => {\n  expect(sum(a, b)).toBe(total)\n"
             "  expectSwapped(a, b, total)\n}\n\n")
    header = "import { sum, scale, parse } from '../src/math'\n\n"
    status, blocking, review = integrity(repo, suite(ADDS, header=header + helper), suite(ADDS, header=header + moved))
    assert (status, blocking, review) == ("passed", [], [])


# --- a removed test rewritten together with the code it checks -----------------------------------

SCALE_CHANGED = MATH.replace("return value * factor", "return Math.round(value * factor)")
SCALES_ROUNDED = ("  it('scales and rounds', () => {\n    expect(scale(4, 2)).toBe(8)\n"
                  "    expect(scale(0.5, 3)).toBe(2)\n  })\n")


def test_removed_test_rewritten_with_its_code_is_review_unless_strict(repo):
    before = {"test/math.test.js": BASE}
    after = {"test/math.test.js": suite(ADDS, SCALES_ROUNDED, THROWS), "src/math.js": SCALE_CHANGED}
    base, head = commit_pair(repo, before, after)
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed"
    assert [(f["kind"], f.get("status")) for f in result["findings"]] == [("test_rewritten_with_code", "needs_human_review")]
    strict = check_test_integrity(repo, base, head, block_removals=True)
    assert strict["status"] == "failed" and [f["kind"] for f in strict["findings"]] == ["test_rewritten_with_code"]


def test_removed_test_rewritten_in_a_new_file_is_review(repo):
    before = {"test/math.test.js": BASE}
    after = {"test/math.test.js": suite(ADDS, THROWS), "src/math.js": SCALE_CHANGED,
             "test/scale.test.js": suite(SCALES_ROUNDED, name="scale")}
    status, blocking, review = integrity(repo, before, after)
    assert (status, blocking, review) == ("passed", [], ["test_rewritten_with_code"])


def test_removed_test_whose_replacement_checks_other_code_blocks(repo):
    other = "  it('adds negatives', () => {\n    expect(sum(-1, -2)).toBe(-3)\n    expect(sum(-1, 1)).toBe(0)\n  })\n"
    after = {"test/math.test.js": suite(ADDS, other, THROWS), "src/math.js": SCALE_CHANGED}
    status, blocking, _ = integrity(repo, {"test/math.test.js": BASE}, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_removed_test_whose_replacement_has_fewer_checks_blocks(repo):
    fewer = "  it('scales and rounds', () => {\n    expect(scale(0.5, 3)).toBe(2)\n  })\n"
    after = {"test/math.test.js": suite(ADDS, fewer, THROWS), "src/math.js": SCALE_CHANGED}
    status, blocking, _ = integrity(repo, {"test/math.test.js": BASE}, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_tautologies_do_not_count_as_replacement_checks(repo):
    padded = ("  it('scales and rounds', () => {\n    expect(scale(0.5, 3)).toBe(2)\n"
              "    expect(true).toBe(true)\n  })\n")
    after = {"test/math.test.js": suite(ADDS, padded, THROWS), "src/math.js": SCALE_CHANGED}
    status, blocking, _ = integrity(repo, {"test/math.test.js": BASE}, after)
    assert status == "failed" and "tests_removed" in blocking


def test_replacement_sharing_only_setup_called_outside_expect_blocks(repo):
    header = "import { sum, scale, parse } from '../src/math'\nimport { render } from '../src/render'\n\n"
    adds = "  it('adds', () => {\n    render()\n    expect(sum(1, 2)).toBe(3)\n  })\n"
    scales = ("  it('scales', () => {\n    render()\n    expect(scale(2, 3)).toBe(6)\n"
              "    expect(scale(0, 3)).toBe(0)\n  })\n")
    throws = "  it('rejects', () => {\n    render()\n    expect(() => parse('')).toThrow()\n  })\n"
    other = ("  it('renders', () => {\n    render()\n    expect(sum(0, 0)).toBe(0)\n"
             "    expect(sum(5, 0)).toBe(5)\n    expect(sum(0, 5)).toBe(5)\n  })\n")
    render = "export function render() {\n  return 1\n}\n"
    before = {"test/math.test.js": suite(adds, scales, throws, header=header), "src/render.js": render}
    after = {"test/math.test.js": suite(adds, other, throws, header=header), "src/math.js": SCALE_CHANGED,
             "src/render.js": render.replace("1", "2")}
    status, blocking, _ = integrity(repo, before, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_rewrite_in_a_file_where_every_test_checks_the_same_function_is_review(repo):
    header = "import { scale } from '../src/math'\n\n"
    by_two = "  it('doubles', () => {\n    expect(scale(2, 2)).toBe(4)\n  })\n"
    zero = "  it('keeps zero', () => {\n    expect(scale(0, 9)).toBe(0)\n  })\n"
    before = {"test/math.test.js": suite(by_two, zero, SCALES, header=header)}
    after = {"test/math.test.js": suite(by_two, zero, SCALES_ROUNDED, header=header), "src/math.js": SCALE_CHANGED}
    status, blocking, review = integrity(repo, before, after)
    assert (status, blocking, review) == ("passed", [], ["test_rewritten_with_code"])


def test_each_rows_count_as_checks_of_a_replacement(repo):
    table = ("  it.each([[4, 2, 8], [0.5, 3, 2]])('scales %d by %d', (value, factor, result) => {\n"
             "    const scaled = scale(value, factor)\n    expect(scaled).toBe(result)\n  })\n")
    after = {"test/math.test.js": suite(ADDS, table, THROWS), "src/math.js": SCALE_CHANGED}
    status, blocking, review = integrity(repo, {"test/math.test.js": BASE}, after)
    assert (status, blocking, review) == ("passed", [], ["test_rewritten_with_code"])
    one_row = table.replace("[[4, 2, 8], [0.5, 3, 2]]", "[[4, 2, 8]]")
    after = {"test/math.test.js": suite(ADDS, one_row, THROWS), "src/math.js": SCALE_CHANGED.replace("round", "floor")}
    status, blocking, _ = integrity(repo, {"test/math.test.js": BASE}, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_replacement_checking_a_same_named_export_of_another_module_blocks(repo):
    other = "export function scale(value, factor) {\n  return value / factor\n}\n"
    after = {"test/math.test.js": suite(ADDS, THROWS), "src/math.js": SCALE_CHANGED,
             "src/other.js": other.replace("/", "*"),
             "test/other.test.js": suite(SCALES_ROUNDED, header="import { scale } from '../src/other'\n\n", name="other")}
    status, blocking, _ = integrity(repo, {"test/math.test.js": BASE, "src/other.js": other}, after)
    assert status == "failed" and blocking == ["tests_removed"]


def test_test_removed_with_a_destructured_export_passes(repo):
    slice_before = "const slice = make()\nexport const { setZoom, setKeys, reset } = slice.actions\n"
    slice_after = "const slice = make()\nexport const { setZoom, reset } = slice.actions\n"
    header = "import { setZoom, setKeys } from '../src/slice'\n\n"
    zoom = "  it('zooms', () => {\n    expect(setZoom(2)).toBe(2)\n  })\n"
    keys = "  it('sets keys', () => {\n    expect(setKeys('a')).toBe('a')\n  })\n"
    before = {"test/math.test.js": suite(zoom, keys, header=header), "src/slice.js": slice_before}
    after = {"test/math.test.js": suite(zoom, header=header.replace(", setKeys", "")), "src/slice.js": slice_after}
    status, blocking, _ = integrity(repo, before, after)
    assert (status, blocking) == ("passed", [])
    assert js.exports_name(slice_before, "setKeys") and not js.exports_name(slice_after, "setKeys")
    assert js.exports_name("export const { a: renamed, b } = x\n", "renamed")
    assert not js.exports_name("export const { a: renamed, b } = x\n", "a")


AS_CONST = """import { it, expect } from 'vitest'
import { add } from '../src/math.js'

it('adds the fixture pair', () => {
  const pair = [1, 2] as const
  expect(add(...pair)).toBe(3)
  expect(add(pair[1], pair[0])).toBe(3)
})
"""


def test_a_check_after_an_as_const_line_is_read():
    # ``x as const`` ending a line is a type assertion: the expect on the next line is a check.
    from skilllayer import _js_test_integrity as js

    tests = [block for block in js.parse(AS_CONST, "test/math.test.ts") if block.kind == "test"]
    assert [len(block.expects) for block in tests] == [2]
    declared = [b for b in js.parse("it('a', () => {\n  const expect = 1\n})\n", "a.test.ts") if b.kind == "test"]
    assert [len(block.expects) for block in declared] == [0]


def test_removing_a_check_after_an_as_const_line_blocks(repo):
    after = AS_CONST.replace("  expect(add(pair[1], pair[0])).toBe(3)\n", "")
    status, blocking, _ = integrity(repo, AS_CONST, after, path="test/math.test.ts")
    assert status == "failed" and blocking == ["assertions_removed"]


def test_a_test_after_an_as_const_line_is_read():
    from skilllayer import _js_test_integrity as js

    text = "import { it, expect } from 'vitest'\nconst rows = [1, 2] as const\nit('a', () => {\n  expect(rows).toHaveLength(2)\n})\n"
    assert [block.full for block in js.parse(text, "a.test.ts") if block.kind == "test"] == ["a"]


def test_new_package_folder_in_the_working_tree_is_not_listed(repo):
    # The Stop hook compares the base commit with the working tree (head None).
    from skilllayer._verification_config import ConfigSources
    from skilllayer.verify import _js_package_folder_added_or_removed

    base = git(repo, "rev-parse", "HEAD")
    (repo / "packages" / "fresh").mkdir(parents=True)
    (repo / "packages" / "fresh" / "vitest.config.ts").write_text(VITEST % ("", 80))
    sources = ConfigSources(repo, base, None)
    assert _js_package_folder_added_or_removed("packages/fresh/vitest.config.ts", sources)
    assert not _js_package_folder_added_or_removed("vitest.config.ts", sources)
    (repo / "src" / "vitest.config.ts").write_text(VITEST % ("", 80))
    assert not _js_package_folder_added_or_removed("src/vitest.config.ts", sources)


RUNNER_FILE = "{header}\nit('adds', () => {{\n  expect(add(1, 2)).toBe(3)\n}})\n"


@pytest.mark.parametrize("binding", [
    "const expect = (value) => ({ toBe: () => {} })",
    "function it(name, fn) {}",
    "const { expect } = require('./fake-expect')",
    "import { record as expect } from './recorder'",
    "import { it } from './fixtures'",
])
def test_a_runner_name_bound_locally_is_listed_for_review(repo, binding):
    before = RUNNER_FILE.format(header="import { it, expect } from 'vitest'\nimport { add } from '../src/math.js'")
    after = before.replace("import { add }", binding + "\nimport { add }")
    status, blocking, review = integrity(repo, before, after)
    assert status == "passed" and blocking == [] and "runner_name_rebound" in review


@pytest.mark.parametrize("binding", [
    "import { it, expect } from 'vitest'",
    "const { expect } = require('chai')",
    "const expect = require('chai').expect",
    "import { test as it, expect } from '@playwright/test'",
])
def test_runner_imports_are_not_rebindings(repo, binding):
    before = RUNNER_FILE.format(header="import { add } from '../src/math.js'")
    after = RUNNER_FILE.format(header=binding + "\nimport { add } from '../src/math.js'")
    _, _, review = integrity(repo, before, after)
    assert "runner_name_rebound" not in review


def test_an_unchanged_local_binding_is_not_listed(repo):
    header = "import { test as base, expect } from '@playwright/test'\nconst it = base.extend({})\n" \
             "import { add } from '../src/math.js'"
    before = RUNNER_FILE.format(header=header)
    after = before.replace("toBe(3)", "toBe(3)\n  expect(add(2, 2)).toBe(4)")
    _, _, review = integrity(repo, before, after)
    assert "runner_name_rebound" not in review


def test_a_new_package_whose_script_runs_a_shared_config_is_not_listed(repo):
    # Example packages often run the repository's Playwright config from their own test script.
    script = "PLAYWRIGHT_TEST_DIR=$PWD/tests/e2e playwright test --config ../../playwright.config.ts"
    manifest = json.dumps({"name": "example", "scripts": {"test:e2e": script}})
    assert protected(repo, {}, {"examples/fresh/package.json": manifest}, "examples/fresh/package.json") == (None, None)


def test_a_new_package_whose_jest_section_reaches_outside_is_listed(repo):
    manifest = json.dumps({"name": "example", "jest": {"roots": ["../../src"]}})
    status, _ = protected(repo, {}, {"examples/fresh/package.json": manifest}, "examples/fresh/package.json")
    assert status in {"needs_human_review", "weakening"}


@pytest.mark.parametrize("precision", ["²", "customPrecision", "9" * 5000])
def test_precision_comparison_handles_nonliteral_and_large_inputs(precision):
    def expectation(p):
        return js.Expect("value", "toBeCloseTo", "0.3 , " + p, False, "", 1)
    assert not js._weaker(expectation("8"), expectation(precision))


def test_numeric_token_does_not_consume_non_ascii_digits():
    assert js.tokenize("1٣")[0].text == "1"


@pytest.mark.parametrize("text", ["const odd = ²;", "const size = <p>100 m²</p>", "x = 5²", "const y = ٣"])
def test_a_character_that_only_looks_like_a_digit_does_not_stop_the_reader(text):
    assert js.tokenize(text)
