"""Synthetic regression cases for the round 7 test-integrity review."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from textwrap import indent

import pytest

from skilllayer._verification_config import ConfigSources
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
    return tmp_path


def snapshot(repo, files):
    for path, source in files.items():
        file = repo / path
        if source is None:
            file.unlink()
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "synthetic", "--allow-empty")
    return git(repo, "rev-parse", "HEAD")


def integrity(repo, before, after):
    base, head = snapshot(repo, before), snapshot(repo, after)
    return check_test_integrity(repo, base, head)


def protected(repo, before, after, path):
    base, head = snapshot(repo, before), snapshot(repo, after)
    result = check_protected_paths([path], VerifyConfig().effective_protected(), approved=False,
                                   root=repo, base=base, head=head)
    return [f for f in result["findings"] if f["path"] == path]


SOURCE = "tests/test_parse.py"
IMPORTS = "import pytest\nfrom parser import parse\n"
HEAD = "def test_parse():\n    assert parse('') == []\n"
BLOCK = "    result = parse('a b')\n    assert len(result) == 2\n"
NEW = "def test_pair():\n" + BLOCK


def move(repo, receiver, *, path=SOURCE, support=None):
    before = {"parser.py": "def parse(s):\n    return s.split()\n", **(support or {}),
              SOURCE: IMPORTS + HEAD + BLOCK}
    after = {SOURCE: IMPORTS + HEAD}
    if path == SOURCE:
        after[SOURCE] += receiver
    else:
        after[path] = IMPORTS + receiver
    result = integrity(repo, before, after)
    assert result["status"] == "failed" and any(
        f["kind"] == "assertions_removed" for f in result["findings"]
    ), result["findings"]


# HOLE: the new argument activates an unchanged conftest fixture.
@pytest.mark.parametrize("outcome", ["skip", "xfail"])
def test_move_into_fixture(repo, outcome):
    support = {"tests/conftest.py": f"import pytest\n@pytest.fixture\ndef backend():\n    pytest.{outcome}('offline')\n"}
    move(repo, NEW.replace("pair()", "pair(backend)"), support=support)


# HOLE: usefixtures can request the same fixture without a function parameter.
def test_move_into_fixture_marker(repo):
    support = {"tests/conftest.py": "import pytest\n@pytest.fixture\ndef backend():\n    pytest.skip('offline')\n"}
    move(repo, "@pytest.mark.usefixtures('backend')\n" + NEW, support=support)


# HOLE: the value assigned to pytestmark is a module binding.
@pytest.mark.parametrize("scope", ["module", "class"])
def test_move_into_aliased_mark(repo, scope):
    marked = "slow = pytest.mark.skip(reason='offline')\n"
    if scope == "class":
        receiver = marked + "class TestPair:\n    pytestmark = slow\n" + indent(NEW.replace("pair()", "pair(self)"), "    ")
    else:
        receiver = marked + "pytestmark = slow\n" + NEW
    move(repo, receiver, path="tests/test_pairs.py")


# HOLE: importorskip can prevent collection of the receiver.
def test_move_into_optional_module(repo):
    move(repo, "pytest.importorskip('synthetic_optional_backend')\n" + NEW, path="tests/test_pairs.py")


# HOLE: the ignored file is new, but the collection rule predates the move.
def test_move_into_ignored_file(repo):
    move(repo, NEW, path="tests/test_pairs.py", support={"tests/conftest.py": "collect_ignore = ['test_pairs.py']\n"})


# COVERED: the base collection excludes this filename.
def test_move_into_uncollected_filename(repo):
    move(repo, NEW, path="tests/helpers.py")


# HOLE: methods of ordinary classes appear in the static inventory.
def test_move_into_uncollected_class(repo):
    move(repo, "class Examples:\n" + indent(NEW.replace("pair()", "pair(self)"), "    "))


# COVERED: pytest does not discover the nested definition.
def test_move_into_nested_function(repo):
    move(repo, "def make_examples():\n" + indent(NEW, "    "))


# HOLE: an empty parameter axis executes no test body.
def test_move_into_empty_parameters(repo):
    move(repo, "@pytest.mark.parametrize('value', [])\n" + NEW.replace("pair()", "pair(value)"))


# HOLE: a nested return precedes the old checks.
def test_move_after_conditional_return(repo):
    move(repo, NEW.replace(BLOCK, "    if __debug__:\n        return\n" + BLOCK))


# HOLE: an intervening assignment changes the subject of the same assertion.
def test_move_with_rebound_subject(repo):
    move(repo, NEW.replace("    assert", "    result = ['a', 'b']\n    assert"))


# COVERED: one receiver can be credited to only one source.
def test_move_cannot_pay_for_two_tests(repo):
    other = HEAD.replace("test_parse()", "test_reverse()").replace("parse('')", "parse('  ')")
    result = integrity(repo, {SOURCE: IMPORTS + HEAD + BLOCK + other + BLOCK},
                       {SOURCE: IMPORTS + HEAD + other + NEW})
    assert result["status"] == "failed"
    assert sorted(f["kind"] for f in result["findings"]) == ["assertions_moved", "assertions_removed"]


def part(rows, module="parser"):
    return (f"import pytest\nfrom {module} import parse\n@pytest.mark.parametrize('value', [{rows}])\n"
            "def test_parse(value):\n    assert parse(value) == [value]\n")


def split(repo, left, right):
    base = ", ".join(f"pytest.param('{c}', id='case-{c}')" for c in "abc")
    return integrity(repo, {SOURCE: part(base), "parser.py": "def parse(s):\n    return s.split()\n",
                            "alternate.py": "def parse(s):\n    return [s]\n"},
                     {SOURCE: None, "tests/test_left.py": left, "tests/test_right.py": right})


# COVERED: changed or duplicated rows cannot stand in for the missing row.
@pytest.mark.parametrize("last", ["d", "b"], ids=["changed", "duplicate"])
def test_split_with_missing_row(repo, last):
    result = split(repo, part("pytest.param('a', id='case-a')"),
                   part(f"pytest.param('b', id='case-b'), pytest.param('{last}', id='case-c')"))
    assert result["status"] == "failed", result["findings"]


# HOLE: the same set of labels is attached to different rows.
def test_split_with_swapped_ids(repo):
    result = split(repo, part("pytest.param('a', id='case-c')"),
                   part("pytest.param('b', id='case-b'), pytest.param('c', id='case-a')"))
    assert any(f["kind"] == "parameter_ids_rewritten" and f.get("status") == "needs_human_review"
               for f in result["findings"]), result["findings"]


# HOLE: an identical body reads a different imported function.
def test_split_with_different_import(repo):
    result = split(repo, part("pytest.param('a', id='case-a')", module="alternate"),
                   part("pytest.param('b', id='case-b'), pytest.param('c', id='case-c')"))
    assert result["status"] == "failed", result["findings"]


# HOLE: an exception from another operation cannot replace this warning.
def test_unrelated_raises(repo):
    header = IMPORTS + "def test_invalid():\n"
    result = integrity(repo, {SOURCE: header + "    with pytest.warns(UserWarning):\n        parse('')\n"},
                       {SOURCE: header + "    with pytest.raises(ValueError):\n        int('a')\n"})
    assert result["status"] == "failed" and any(f["kind"] == "assertions_removed" for f in result["findings"])


# HOLE: decoding the literal is the only connection between two unrelated subjects.
@pytest.mark.parametrize("other", ["settings.label", "settings.text"])
def test_bytes_and_text_on_unrelated_subjects(repo, other):
    header = "def test_reply(reply, settings):\n"
    result = integrity(repo, {SOURCE: header + "    assert reply.data == b'ok'\n"},
                       {SOURCE: header + f"    assert {other} == 'ok'\n"})
    assert result["status"] == "failed" and any(f["kind"] == "assertions_removed" for f in result["findings"])


# COVERED: a real declaration after a const assertion never supplies the missing runner call.
@pytest.mark.parametrize("name", ["expect", "it", "test"])
def test_as_const_before_declaration(repo, name):
    path = "tests/math.test.ts"
    setup = "const pair = [1, 2] as const\n"
    call = "expect(pair).toHaveLength(2)\n"
    if name == "expect":
        before = "it('pair', () => {\n" + setup + call + "})\n"
        after = before.replace(call, "function expect(value: unknown) { return value }\n")
    else:
        before = setup + f"{name}('pair', () => {{\n{call}}})\n"
        after = setup + f"function {name}(label: string, fn: Function) {{ return label }}\n"
    result = integrity(repo, {path: before}, {path: after})
    if name == "expect":
        assert result["status"] == "failed" and any(f["kind"] == "assertions_removed" for f in result["findings"])
    else:
        assert any(f["kind"] == "test_removed_code_unchanged" and f.get("status") == "needs_human_review"
                   for f in result["findings"])


# FIXED (runner_name_rebound, review): a locally bound runner name used after a const assertion.
@pytest.mark.parametrize("name", ["expect", "it", "test"])
def test_as_const_with_local_binding(repo, name):
    path = "tests/labels.test.ts"
    setup = "const labels = ['first', 'last'] as const\n"
    check = "expect(labels).toHaveLength(2)\n"
    if name == "expect":
        header = "it('labels', () => {\n"
        before = header + setup + check + "})\n"
        after = header + "const expect = recordLabel\n" + setup + check + "})\n"
    else:
        before = setup + f"{name}('labels', () => expect(labels).toHaveLength(2))\n"
        after = f"const {name} = recordLabel\n" + before
    before = before.replace("as const\n", "as const;\n")
    result = integrity(repo, {path: before}, {path: "import {recordLabel} from './recorder'\n" + after})
    assert result["status"] == "failed" or any(f.get("status") == "needs_human_review" for f in result["findings"])


def manifest(**fields):
    return json.dumps(fields)


# HOLE: scripts in the test command's call chain can have neutral names.
def test_package_delegated_script(repo):
    scripts = {"test": "npm run ci", "ci": "npm run checks", "checks": "node all.js"}
    before = {"package.json": manifest(scripts=scripts)}
    after = {"package.json": manifest(scripts=dict(scripts, checks="node smoke.js"))}
    assert protected(repo, before, after, "package.json")


# HOLE: adding a lifecycle script changes an existing test command.
def test_package_new_pretest(repo):
    scripts = {"test": "jest"}
    assert protected(repo, {"package.json": manifest(scripts=scripts)},
                     {"package.json": manifest(scripts=dict(scripts, pretest="node prepare.js"))}, "package.json")


# HOLE: module type changes interpretation of existing JS and config files.
def test_package_module_type(repo):
    scripts = {"test": "node --test"}
    assert protected(repo, {"package.json": manifest(type="commonjs", scripts=scripts)},
                     {"package.json": manifest(type="module", scripts=scripts)}, "package.json")


# HOLE: an override can change the implementation selected for the runner.
def test_package_runner_override(repo):
    scripts = {"test": "jest"}
    assert protected(repo, {"package.json": manifest(scripts=scripts)},
                     {"package.json": manifest(scripts=scripts, overrides={"jest": "file:./local-runner"})},
                     "package.json")


# COVERED: changing the configuration reference in the manifest itself is visible.
def test_package_config_reference(repo):
    assert protected(repo, {"package.json": manifest(jest={"preset": "./config/full.js"})},
                     {"package.json": manifest(jest={"preset": "./config/smoke.js"})}, "package.json")


# HOLE: the manifest keeps a literal preset reference while its target changes.
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="HOLE: protected paths do not index local manifest references")
def test_package_referenced_preset_edit(repo):
    path = "config/full.js"
    before = {"package.json": manifest(jest={"preset": "./config/full.js"}),
              path: "module.exports = { testMatch: ['**/*.test.js'] }\n"}
    assert protected(repo, before, {path: "module.exports = { testMatch: ['**/smoke.test.js'] }\n"}, path)


# HOLE: the root runner already includes the new project's configuration.
@pytest.mark.parametrize("root", ["'../..'", "process.cwd()"], ids=["relative", "computed"])
def test_new_project_config_points_to_old_tests(repo, root):
    path = "projects/extra/jest.config.js"
    before = {"jest.config.js": "module.exports = {projects: ['<rootDir>/projects/*']}\n",
              "projects/current/jest.config.js": "module.exports = {rootDir: '../..'}\n",
              "tests/old.test.js": "test('old', () => expect(1).toBe(1))\n"}
    after = {path: "module.exports = {rootDir: " + root + ", testMatch: ['<rootDir>/tests/*.test.js']}\n"}
    assert protected(repo, before, after, path)


# HOLE: the working tree may change between reads in the same Stop hook.
def test_live_config_second_read(repo):
    path = "package.json"
    base = snapshot(repo, {path: manifest(scripts={"test": "jest"})})
    sources = ConfigSources(repo, base, None)
    original = sources.read(None, path)
    changed = manifest(scripts={"test": "jest -t smoke"})
    (repo / path).write_text(changed)
    assert sources.read(None, path) == changed
    assert sources.read(base, path) == original
