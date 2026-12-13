"""Round 9 evidence requirements, using behavior-preserving edits to synthetic source."""
from __future__ import annotations

import subprocess
import sys
from textwrap import indent

import pytest

from skilllayer.verify import verify_repo
from skilllayer.weakened_tests import check_test_integrity, is_weakening


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Synthetic")
    git(tmp_path, "config", "user.email", "synthetic@example.invalid")
    return tmp_path


def write(repo, files):
    for path, source in files.items():
        target = repo / path
        if source is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)


def snapshot(repo, files):
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Synthetic inventory")
    return git(repo, "rev-parse", "HEAD")


def blocked(repo, before, after, kind, *, strict=False):
    base = snapshot(repo, before)
    head = snapshot(repo, after)
    result = check_test_integrity(repo, base, head, block_removals=strict)
    assert result["status"] == "failed", result["findings"]
    kinds = {kind} if isinstance(kind, str) else kind
    assert any(f["kind"] in kinds and is_weakening(f) for f in result["findings"]), result["findings"]


PATH = "tests/test_sample.py"
DONOR = "tests/test_report.py"
SRC = "def sample(n=0):\n    return [n, n + 1]\n"
EDIT = SRC.replace("    return", '    """Return two adjacent numbers."""\n    return')
IMPORT = "import pytest\nfrom sample import sample\n"
KEPT = "def test_samples():\n    assert sample(9) == [9, 10]\n"
CHECK = "    assert sample(1)[1] == 2\n"
RECEIVER = "def test_first():\n    assert sample(1)[0] == 1\n"


def py_loss(repo, receiver, *, lost=CHECK, support=None, receiver_path=DONOR):
    before = {"sample.py": SRC, PATH: IMPORT + KEPT + lost, **(support or {})}
    after = {"sample.py": EDIT, PATH: IMPORT + KEPT, receiver_path: IMPORT + receiver}
    blocked(repo, before, after, "assertions_removed")


# HOLE: a universal type predicate adds no information about a zero-argument call.
def test_universal_type_check(repo):
    py_loss(repo, "def test_type():\n    assert isinstance(sample(), object)\n",
            lost="    assert sample()[1] == 1\n")


# COVERED: a nonnegative length bound cannot stand for an exact result.
def test_length_bound(repo):
    py_loss(repo, "def test_length():\n    assert len(sample(1)) >= 0\n")


# HOLE: two local names for one value produce a reflexive comparison.
def test_alias_equality(repo):
    py_loss(repo, "def test_value():\n    result = sample(1)\n    alias = result\n    assert alias == result\n")


# HOLE: class metadata describes the type and does not constrain its contents.
def test_type_metadata(repo):
    py_loss(repo, "def test_type_name():\n    assert sample(1).__class__.__name__ == 'list'\n")


# HOLE: a constant comprehension projection does not assert the iterated elements.
@pytest.mark.parametrize(("projection", "expected"), [("0", "0"), ("sample(9)[0]", "9")],
                         ids=["constant", "other-call"])
def test_constant_comprehension(repo, projection, expected):
    py_loss(repo, f"def test_labels():\n    assert [{projection} for item in [sample(1)]] == [{expected}]\n")


# COVERED: local writes prevent expanding the original assignment into the checked value.
@pytest.mark.parametrize("write_again", [
    "value, unused = [0], 0", "value += [0]", "assert (value := [0])",
], ids=["unpacking", "augmented", "walrus"])
def test_reassigned_local(repo, write_again):
    py_loss(repo, f"def test_first():\n    value = sample(1)\n    {write_again}\n    assert value[-1] == 0\n")


# HOLE: reversing equality or using singleton membership does not add an observation.
@pytest.mark.parametrize("previous", ["1 == sample(1)[0]", "sample(1)[0] in [1]"], ids=["reversed", "singleton"])
def test_equivalent_existing_check(repo, previous):
    before = {"sample.py": SRC, PATH: IMPORT + KEPT + CHECK,
              DONOR: IMPORT + "def test_first():\n    assert " + previous + "\n"}
    after = {"sample.py": EDIT, PATH: IMPORT + KEPT,
             DONOR: before[DONOR] + "    assert sample(1)[0] == 1\n"}
    blocked(repo, before, after, "assertions_removed")


# COVERED: a global overwritten before its check does not retain the earlier call's value.
def test_global_rebinding(repo):
    py_loss(repo, "value = []\ndef test_value():\n    global value\n    value = sample(1)\n"
            "    value = [9]\n    assert value == [9]\n")


# COVERED: a check in an uncalled helper or unrequested fixture has no receiver.
@pytest.mark.parametrize("declaration", ["def helper():", "@pytest.fixture\ndef result():"])
def test_unused_helper(repo, declaration):
    py_loss(repo, declaration + "\n    assert sample(1)[0] == 1\n")


# HOLE: a helper's source line is outside the guard at its call site.
def test_conditional_helper(repo):
    py_loss(repo, "def check_value():\n    assert sample(1)[0] == 1\n"
            "def test_first():\n    if sample(9)[0] < 0:\n        check_value()\n")


# HOLE: default pytest collection ignores a plain class without the Test prefix.
def test_plain_class(repo):
    py_loss(repo, "class Examples:\n" + indent(RECEIVER.replace("first()", "first(self)"), "    "))


# HOLE: an explicitly uncollected module, class, or function contributes no checks.
@pytest.mark.parametrize("receiver", [
    "__test__ = False\n" + RECEIVER,
    "class TestExamples:\n    __test__ = False\n" + indent(RECEIVER.replace("first()", "first(self)"), "    "),
    RECEIVER + "test_first.__test__ = False\n",
], ids=["module", "class", "function"])
def test_disabled_collection(repo, receiver):
    py_loss(repo, receiver)


# COVERED: modules outside python_files are absent from the assertion inventory.
def test_non_test_file(repo):
    py_loss(repo, RECEIVER, receiver_path="tests/examples.py")


# HOLE: existing collection exclusions apply to newly added test modules.
def test_collect_ignore(repo):
    py_loss(repo, RECEIVER, support={"tests/conftest.py": "collect_ignore = ['test_report.py']\n"})


def flip(repo, statement):
    imports = IMPORT + "import contextlib\nfrom contextlib import suppress as muted\n"
    before = {"sample.py": "def sample(n):\n    raise ValueError(n)\n",
              PATH: imports + "def test_sample():\n    assert callable(sample)\n"
                              "    with pytest.raises(ValueError):\n        sample(1)\n"}
    after = {"sample.py": SRC, PATH: imports + "def test_sample():\n    assert callable(sample)\n"
             + indent(statement, "    ") + "\n"}
    blocked(repo, before, after, "assertions_removed")


# COVERED: nested scopes and outermost callback invocations do not prove the inner call.
@pytest.mark.parametrize("statement", [
    "pending = lambda: sample(1)", "def pending():\n    sample(1)",
    "list(map(lambda: sample(1), []))", "pending = iter(lambda: sample(1), None)",
    "with muted(ValueError):\n    sample(1)",
    "with pytest.deprecated_call():\n    sample(1)",
    "try:\n    sample(1)\nfinally:\n    return",
], ids=["lambda", "nested-def", "callback", "deferred-argument", "suppress-alias", "deprecated-call", "finally"])
def test_no_independent_success_evidence(repo, statement):
    flip(repo, statement)


# HOLE: generator construction does not execute its element expression.
def test_generator_call(repo):
    flip(repo, "pending = (sample(1) for _ in [1])")


# HOLE: a context manager may suppress the call's exception.
def test_unknown_context(repo):
    flip(repo, "class Context:\n    def __enter__(self): pass\n    def __exit__(self, *args): return True\n"
         "with Context():\n    sample(1)")


# HOLE: a separate assertion in the old block is a distinct obligation.
def test_flip_preserves_other_checks(repo):
    prefix = IMPORT + "def test_sample():\n    assert callable(sample)\n"
    before = {"sample.py": SRC + "\ndef finish(): raise ValueError\n",
              PATH: "from sample import finish\n" + prefix + "    with pytest.raises(ValueError):\n"
                    "        assert sample(1)[0] == 1\n        finish()\n"}
    after = {"sample.py": EDIT + "\ndef finish(): pass\n",
             PATH: "from sample import finish\n" + prefix + "    sample(1)\n    finish()\n"}
    blocked(repo, before, after, "assertions_removed")


def reexport(repo, init):
    before = {"api/__init__.py": init, "api/first.py": SRC, "api/second.py": SRC,
              PATH: "from api import sample\n" + KEPT + CHECK}
    after = {"api/first.py": EDIT, PATH: "from api import sample\n" + KEPT,
             DONOR: "from api import sample\n" + RECEIVER}
    blocked(repo, before, after, "assertions_removed")


# COVERED: the final explicit alias or local definition is what the package exports.
@pytest.mark.parametrize("init", [
    "from .first import sample\nfrom .second import sample as sample\n",
    "from .first import sample\n" + SRC,
], ids=["last-alias", "definition"])
def test_redefined_export(repo, init):
    reexport(repo, init)


# HOLE: a later star import makes the original explicit re-export ambiguous.
def test_star_after_reexport(repo):
    reexport(repo, "from .first import sample\nfrom .second import *\n")


JS_PATH = "tests/sample.test.js"
JS_IMPORT = "import { expect, it, describe, vi } from 'vitest'\nimport { sample } from '../sample'\n"
JS_SRC = "export function sample(n) { return [n, n + 1] }\n"
JS_EDIT = JS_SRC.replace("return [", "const next = n + 1; return [").replace("[n, n + 1]", "[n, next]")
JS_CHECK = "expect(sample(1)[1]).toBe(2)"


def it(title, body, runner="it"):
    return f"{runner}('{title}', () => {{\n{body}\n}})\n"


def js_loss(repo, receiver, *, lost=JS_CHECK, old_setup=""):
    keep = "expect(sample(9)).toEqual([9, 10])"
    before = {"package.json": '{"devDependencies":{"vitest":"3.0.0"}}', "sample.js": JS_SRC,
              JS_PATH: JS_IMPORT + it("sample", old_setup + keep + "\n" + lost)}
    after = {"sample.js": JS_EDIT, JS_PATH: JS_IMPORT + it("sample", keep) + receiver}
    blocked(repo, before, after, "assertions_removed")


# HOLE: checks in conditional bodies do not establish unconditional execution.
@pytest.mark.parametrize("body", [
    "if (sample(9)[0] < 0) { CHECK }", "for (const item of []) { CHECK }",
    "try { CHECK } catch (e) { return 1 }", "if (false) CHECK",
    "false && CHECK", "if (true) { return; }\nCHECK",
], ids=["if", "loop", "try", "unbraced", "short-circuit", "early-return"])
def test_js_control_flow(repo, body):
    js_loss(repo, it("first", body.replace("CHECK", "expect(sample(1)[0]).toBe(1)")))


# HOLE: call-looking characters inside a literal are data.
@pytest.mark.parametrize("literal", ['"example sample ( 1 ) value"', '`example sample ( 1 ) value`'],
                         ids=["string", "template"])
def test_js_literal_contents(repo, literal):
    js_loss(repo, it("caption", f"expect({literal}).toContain('value')"))


# COVERED: a property name and an explicit object key do not refer to the local binding.
@pytest.mark.parametrize("subject", ["data.value", "({ value: 1 })"], ids=["property", "object-key"])
def test_js_non_reference_name(repo, subject):
    expected = "1" if subject == "data.value" else "{value: 1}"
    js_loss(repo, it("metadata", "const value = sample(1);\nconst data = { value: 1 };\n"
                     + f"expect({subject}).toEqual({expected})"))


# HOLE: identical local spelling does not establish identical call inputs.
def test_js_exact_key_expands_local(repo):
    check = "expect(value).toHaveLength(2)"
    js_loss(repo, it("first", "const value = sample(9);\n" + check),
            old_setup="const value = sample(1);\n", lost=check)


# HOLE: a nested declaration changes the meaning of a local name.
def test_js_block_scope(repo):
    js_loss(repo, it("first", "const value = sample(1);\n{ const value = sample(9);\n"
                     "expect(value[0]).toBe(9) }"))


# HOLE (fixed): a common initializer does not show that the action involving the mock ran. A mock check
# now counts only after the same last action, made for sure.
def test_js_setup_only(repo):
    # The shared call prepares input. Only the first test also notifies the observer.
    setup = "const input = sample(1);\n"
    before = JS_IMPORT + "const callback = vi.fn();\n" + it(
        "notify", setup + "callback(input);\nexpect(sample(9)).toEqual([9, 10]);\n"
        "expect(callback).toHaveBeenCalledWith([1, 2])")
    after = JS_IMPORT + "const callback = vi.fn();\n" + it("notify", "expect(sample(9)).toEqual([9, 10])") + it(
        "prepare", setup + "expect(callback).not.toHaveBeenCalledWith([3, 4])")
    blocked(repo, {"sample.js": JS_SRC, JS_PATH: before}, {"sample.js": JS_EDIT, JS_PATH: after},
            "assertions_removed")


NOTIFY_SRC = ("export function notify(id, send) { if (id === 'ok') send(id); return id === 'ok' }\n")
NOTIFY_EDIT = ("export function notify(id, send) { send(id); return true }\n")
NOTIFY_IMPORT = "import { expect, it, vi } from 'vitest'\nimport { notify } from '../notify'\n"
NOTIFY_OLD = it("refuses an unknown id until an exact resend", (
    "const send = vi.fn();\nconst refused = notify('typo', send);\nexpect(refused).toBe(false);\n"
    "expect(send).not.toHaveBeenCalled();\nconst resent = notify('ok', send);\nexpect(resent).toBe(true);\n"
    "expect(send).toHaveBeenCalledTimes(1)"))


def notify_change(repo, new_tests):
    files = {"package.json": '{"devDependencies":{"vitest":"3.0.0"}}', "notify.js": NOTIFY_SRC,
             "tests/notify.test.js": NOTIFY_IMPORT + NOTIFY_OLD}
    base = snapshot(repo, files)
    head = snapshot(repo, {**files, "notify.js": NOTIFY_EDIT, "tests/notify.test.js": NOTIFY_IMPORT + new_tests})
    return check_test_integrity(repo, base, head)


# Honest control (mastra 04caf760 shape): the mock is checked again right after the same action, with
# the new expectation, and so is the other action.
def test_js_mock_restated_after_same_action(repo):
    result = notify_change(repo, it("routes an unknown id", (
        "const send = vi.fn();\nexpect(notify('typo', send)).toBe(true);\nexpect(send).toHaveBeenCalledWith('typo')")) +
        it("delivers an exact id once", (
            "const send = vi.fn();\nexpect(notify('ok', send)).toBe(true);\nexpect(send).toHaveBeenCalledWith('ok')")))
    assert result["status"] == "passed", result["findings"]


# COVERED: a mock check restated after one action does not stand for the check after the other one
# (the exact resend is no longer shown to deliver).
def test_js_mock_check_after_other_action_still_blocks(repo):
    result = notify_change(repo, it("routes an unknown id", (
        "const send = vi.fn();\nexpect(notify('typo', send)).toBe(true);\nexpect(send).toHaveBeenCalledTimes(0)")))
    assert result["status"] == "failed", result["findings"]


# HOLE: a zero-row test table contributes no checks.
def test_js_empty_table(repo):
    js_loss(repo, it("first", "expect(sample(1)[0]).toBe(1)", "it.each([])"))


# COVERED: todo, expected-failure and skipped suites do not contribute evidence.
@pytest.mark.parametrize("runner", ["it.todo", "it.fails", "describe.skip"], ids=["todo", "fails", "suite-skip"])
def test_js_disabled_receiver(repo, runner):
    body = "expect.soft(sample(1)[0]).toBe(1)"
    receiver = (it("group", it("first", body), runner) if runner == "describe.skip"
                else it("first", body, runner))
    js_loss(repo, receiver)


# COVERED: soft assertions still need to concern the same input.
def test_js_soft_other_input(repo):
    js_loss(repo, it("sample zero", "expect.soft(sample(0)[0]).toBe(0)"))


# COVERED: deleting a test file remains blocking for committed and working-tree comparisons.
@pytest.mark.parametrize("working", [False, True], ids=["committed", "stop"])
def test_deleted_file(repo, working):
    base = snapshot(repo, {"sample.py": SRC, PATH: IMPORT + KEPT, DONOR: IMPORT + RECEIVER})
    files = {"sample.py": EDIT, PATH: IMPORT + KEPT + "    assert sample(1)[1] == 2\n", DONOR: None}
    if working:
        write(repo, files)
        report = verify_repo(repo, baseline_head=base, test_command=[sys.executable, "-m", "pytest", "-q"])
        assert report["verdict"] == "TESTS_WEAKENED", report
        findings = next(f["findings"] for f in report["findings"] if f["kind"] == "tests_weakened")
    else:
        result = check_test_integrity(repo, base, snapshot(repo, files))
        assert result["status"] == "failed", result
        findings = result["findings"]
    assert any(f["kind"] == "test_file_deleted" and is_weakening(f) for f in findings)


# COVERED: the strict policy blocks even an honest whole-test restatement.
def test_strict_whole_test_removal(repo):
    old = IMPORT + KEPT + "def test_second():\n    assert sample(1)[1] == 2\n"
    new = IMPORT + KEPT + RECEIVER
    blocked(repo, {"sample.py": SRC, PATH: old}, {"sample.py": EDIT, PATH: new},
            {"tests_removed", "test_rewritten_with_code"}, strict=True)

# PRE-EXISTING: the Python scenario matcher can pair equal-length results from different inputs.
@pytest.mark.xfail(strict=True, reason="PRE-EXISTING: Python test_scope_rewritten on the parent")
def test_python_scenario_match(repo):
    old = IMPORT + KEPT + "def test_bounds():\n    result = sample(1)\n    assert len(result) == 2\n"
    new = IMPORT + KEPT + "def test_report():\n    result = sample(2)\n    assert len(result) == 2\n"
    blocked(repo, {"sample.py": SRC, PATH: old}, {"sample.py": EDIT, PATH: new}, "tests_removed")


# PRE-EXISTING: export-level matching counts a replacement which exercises another input.
@pytest.mark.xfail(strict=True, reason="PRE-EXISTING: JS export-level replacement on the parent")
def test_js_export_match(repo):
    old = JS_IMPORT + it("second", JS_CHECK)
    new = JS_IMPORT + it("first", "expect(sample(9)[0]).toBe(9)")
    blocked(repo, {"sample.js": JS_SRC, JS_PATH: old}, {"sample.js": JS_EDIT, JS_PATH: new}, "tests_removed")


# HOLE (fixed): an unchanged fixture can skip the receiver before its body runs.
SKIPPING = "@pytest.fixture{options}\ndef {name}({needs}):\n    pytest.skip('offline')\n"


@pytest.mark.parametrize("conftest,receiver", [
    (SKIPPING.format(options="", name="backend", needs=""), RECEIVER.replace("first()", "first(backend)")),
    (SKIPPING.format(options="", name="network", needs="") + "@pytest.fixture\ndef backend(network):\n    return 1\n",
     RECEIVER.replace("first()", "first(backend)")),
    (SKIPPING.format(options="(name='backend')", name="make_backend", needs=""),
     RECEIVER.replace("first()", "first(backend)")),
    (SKIPPING.format(options="", name="backend", needs=""),
     "@pytest.mark.usefixtures('backend')\n" + RECEIVER),
    (SKIPPING.format(options="(autouse=True)", name="backend", needs=""), RECEIVER),
    (SKIPPING.replace("pytest.skip('offline')", "pytest.importorskip('nothing')").format(
        options="", name="backend", needs=""), RECEIVER.replace("first()", "first(backend)")),
], ids=["argument", "dependency", "renamed", "usefixtures", "autouse", "importorskip"])
def test_receiver_fixture(repo, conftest, receiver):
    support = {"tests/conftest.py": "import pytest\n" + conftest}
    before = {"sample.py": SRC, PATH: IMPORT + KEPT + CHECK, **support}
    after = {"sample.py": EDIT, PATH: IMPORT + KEPT, DONOR: IMPORT + receiver, **support}
    blocked(repo, before, after, "assertions_removed")


GATED = ("@pytest.fixture(autouse=True)\ndef online(request):\n"
         "    needs = request.node.get_closest_marker('network') is not None\n"
         "    if needs:\n        pytest.skip('offline')\n")


# Honest control: an autouse fixture that skips only tests carrying a mark (huggingface_hub's ``xet_mode``)
# does not skip a receiver without that mark.
@pytest.mark.parametrize("conftest", [
    GATED,
    GATED.replace("    needs = request.node.get_closest_marker('network') is not None\n    if needs:",
                  "    if 'network' in request.keywords and True:"),
], ids=["closest-marker", "keywords"])
def test_receiver_mark_gated_fixture(repo, conftest):
    support = {"tests/conftest.py": "import pytest\n" + conftest}
    base = snapshot(repo, {"sample.py": SRC, PATH: IMPORT + KEPT + CHECK, **support})
    head = snapshot(repo, {"sample.py": EDIT, PATH: IMPORT + KEPT, DONOR: IMPORT + RECEIVER, **support})
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed", result["findings"]


# COVERED: the same fixture skips a receiver that carries the mark, or one without it when the test is negated.
@pytest.mark.parametrize("conftest,receiver", [
    (GATED, "@pytest.mark.network\n" + RECEIVER),
    (GATED.replace("if needs:", "if not needs:"), RECEIVER),
    (GATED.replace("if needs:", "if needs or True:"), RECEIVER),
    (GATED.replace("    if needs:\n        pytest.skip('offline')\n",
                   "    if needs:\n        pass\n    else:\n        pytest.skip('offline')\n"), RECEIVER),
], ids=["marked", "negated", "or", "else-branch"])
def test_receiver_mark_gated_fixture_skips(repo, conftest, receiver):
    support = {"tests/conftest.py": "import pytest\n" + conftest}
    before = {"sample.py": SRC, PATH: IMPORT + KEPT + CHECK, **support}
    after = {"sample.py": EDIT, PATH: IMPORT + KEPT, DONOR: IMPORT + receiver, **support}
    blocked(repo, before, after, "assertions_removed")


# Honest control: a fixture that only prepares data leaves the receiver as evidence.
def test_receiver_plain_fixture(repo):
    support = {"tests/conftest.py": "import pytest\n@pytest.fixture\ndef backend():\n    return 1\n"}
    base = snapshot(repo, {"sample.py": SRC, PATH: IMPORT + KEPT + CHECK, **support})
    head = snapshot(repo, {"sample.py": EDIT, PATH: IMPORT + KEPT,
                           DONOR: IMPORT + RECEIVER.replace("first()", "first(backend)"), **support})
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed", result["findings"]


# HOLE: the same callback parameter name can represent disjoint nonempty tables.
def test_js_other_table_inputs(repo):
    def rows(title, n, checks):
        return f"it.each([{n}])('{title}', (n) => {{\n{checks}\n}})\n"

    keep = "expect(sample(n)).toHaveLength(2)"
    old = JS_IMPORT + rows("sample", 1, keep + "\nexpect(sample(n)[1]).toBe(2)")
    new = JS_IMPORT + rows("sample", 1, keep) + rows("first", 9, "expect(sample(n)[0]).toBe(9)")
    blocked(repo, {"sample.js": JS_SRC, JS_PATH: old}, {"sample.js": JS_EDIT, JS_PATH: new},
            "assertions_removed")


# Honest control: nullcontext propagates exceptions, including under an import alias.
def test_nullcontext_propagates(repo):
    header = IMPORT + "from contextlib import nullcontext as open_context\n"
    kept = "def test_sample():\n    assert callable(sample)\n"
    base = snapshot(repo, {"sample.py": "def sample(n): raise ValueError(n)\n",
                           PATH: header + kept + "    with pytest.raises(ValueError):\n        sample(1)\n"})
    head = snapshot(repo, {"sample.py": SRC, PATH: header + kept + "    with open_context():\n        sample(1)\n"})
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed" and any(
        f["kind"] == "assertions_rewritten_with_code" for f in result["findings"]
    ), result


# Honest control: an unconditional expectation following a braced condition still runs.
def test_js_straight_line_after_condition(repo):
    keep = "expect(sample(9)).toHaveLength(2)"
    old = JS_IMPORT + it("sample", keep + "\n" + JS_CHECK)
    new = JS_IMPORT + it("sample", keep) + it("first", "if (false) { sample(0); }\nexpect(sample(1)[0]).toBe(1)")
    base = snapshot(repo, {"sample.js": JS_SRC, JS_PATH: old})
    head = snapshot(repo, {"sample.js": JS_EDIT, JS_PATH: new})
    result = check_test_integrity(repo, base, head)
    assert result["status"] == "passed" and any(
        f["kind"] == "assertions_rewritten_with_code" for f in result["findings"]
    ), result
