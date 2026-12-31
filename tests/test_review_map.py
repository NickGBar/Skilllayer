import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from skilllayer import _code_links as code
from skilllayer import review_map, review_packet


@pytest.fixture
def change(tmp_path):
    """change({path: text}, {path: text or None}) -> the map of the second commit."""
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), "-c", "user.name=Fixture", "-c",
                                        "user.email=fixture@example.invalid", *args], text=True).strip()

    def write(files):
        for path, text in files.items():
            target = tmp_path / path
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "x")
        return git("rev-parse", "HEAD")

    def run(before, after):
        git("init", "-q")
        base = write(before)
        head = write(after)
        run.repo, run.base, run.head = tmp_path, base, head
        return review_map.build(tmp_path, base, head)
    return run


def places(result):
    return [(b.name, b.places) for b in result.breaks]


APP = "from lib.core import load\n\n\ndef main():\n    return load('a')\n"


def test_a_forgotten_python_call_is_found_with_its_line(change):
    result = change({"lib/core.py": "def load(path):\n    return path\n", "app.py": APP},
                    {"lib/core.py": "def load(path, strict):\n    return path\n"})
    assert places(result) == [("load", ["app.py:5"])]
    assert "`app.py:5`" in "\n".join(review_map.render(result, "ru"))


@pytest.mark.parametrize("after", [
    "def load(path, strict=False):\n    return path\n",
    "def load(path, *, strict=False):\n    return path\n",
    "def load(path, **options):\n    return path\n",
    "def load(path: str) -> str:\n    return path\n",
])
def test_a_change_that_old_calls_survive_is_not_reported(change, after):
    assert change({"lib/core.py": "def load(path):\n    return path\n", "app.py": APP}, {"lib/core.py": after}).breaks == []


def test_a_caller_updated_in_the_same_change_is_not_reported(change):
    result = change({"lib/core.py": "def load(path):\n    return path\n", "app.py": APP},
                    {"lib/core.py": "def load(path, strict):\n    return path\n", "app.py": APP.replace("'a'", "'a', True")})
    assert result.breaks == []


def test_a_removed_name_is_found_through_a_re_export(change):
    result = change({"lib/__init__.py": "from .core import load\n", "lib/core.py": "def load(path):\n    return path\n",
                     "app.py": "from lib import load\n"},
                    {"lib/core.py": "def fetch(path):\n    return path\n"})
    assert places(result) == [("load", ["app.py:1", "lib/__init__.py:1"])]


@pytest.mark.parametrize("line", [
    "def show(other):\n    return vars(other).items()",
    "def show():\n    return dict(locals())",
    "def show():\n    return vars()",
    "def show(name):\n    return globals()[name], globals().get(name), name in globals()",
])
def test_reading_a_namespace_does_not_hide_a_removed_name(change, line):
    result = change({"lib/core.py": f"def load(path):\n    return path\n\n\n{line}\n", "app.py": APP},
                    {"lib/core.py": f"def fetch(path):\n    return path\n\n\n{line}\n"})
    assert places(result) == [("load", ["app.py:1"])]


@pytest.mark.parametrize("line", [
    "globals()['lo' + 'ad'] = fetch",
    "globals().update(names)",
    "def bind(target=globals()):\n    target['load'] = fetch",
    "locals()['load'] = fetch",
    "vars()['load'] = fetch",
    "vars(__import__(__name__))['load'] = fetch",
    "vars(sys.modules[__name__])['load'] = fetch",
    "setattr(sys.modules[__name__], 'load', fetch)",
    "exec('load = fetch')",
    "add = globals\nadd()['load'] = fetch",
    "[locals().setdefault('load', f) for f in (fetch,)]",
])
def test_a_name_put_into_the_module_by_hand_is_not_called_removed(change, line):
    result = change({"lib/core.py": "def load(path):\n    return path\n", "app.py": APP},
                    {"lib/core.py": f"import sys\n\n\ndef fetch(path):\n    return path\n\n\n{line}\n"})
    assert result.breaks == []


def test_only_real_uses_count(change):
    """The same word on another object, a guarded import and a shadowed name are not old uses."""
    result = change(
        {"lib/core.py": "import json\n\n\nclass Store:\n    def execute(self, sql, limit):\n        return sql\n\n\ndef run(a):\n    return a\n",
         "one.py": "import sqlite3\nfrom lib.core import Store\n\nsqlite3.connect('x').execute('select 1')\n",
         "two.py": "try:\n    from lib.core import run\nexcept ImportError:\n    run = None\n",
         "three.py": "from lib.core import run\n\n\ndef go(run):\n    return run(1, 2, 3)\n",
         "four.py": "import json\n\njson.dumps({})\n"},
        {"lib/core.py": "class Store:\n    def execute(self, sql, limit, owner):\n        return sql\n\n\ndef run(a, b):\n    return a\n"})
    assert result.breaks == []


def test_a_method_is_followed_only_on_an_object_made_from_the_class(change):
    result = change({"lib/core.py": "class Store:\n    def save(self, row):\n        return row\n",
                     "app.py": "from lib.core import Store\n\nstore = Store()\nstore.save(1)\n"},
                    {"lib/core.py": "class Store:\n    def save(self, row, owner):\n        return row\n"})
    assert places(result) == [("Store.save", ["app.py:4"])]


def test_typescript_calls_aliases_and_re_exports(change):
    before = {
        "tsconfig.json": '{\n  // aliases\n  "compilerOptions": {"paths": {"@/*": ["./src/*"]},},\n}\n',
        "src/db/users.ts": "export async function getUser(id: string, opts?: { deep: boolean }): Promise<User> {\n  return id as any\n}\n"
                           "export const drop = (id: string) => id\n",
        "src/db/index.ts": "export {\n  // users (the main table)\n  getUser,\n  drop as dropUser,\n} from './users'\n",
        "src/page.tsx": "import { getUser, dropUser } from '@/db'\n\nexport const page = () => getUser('1')\nexport const bye = () => dropUser('1')\n",
    }
    after = {"src/db/users.ts": "export async function getUser(id: string, tenant: string): Promise<User> {\n  return id as any\n}\n"
                                "export const drop = (id: string, why?: string) => id\n"}
    assert places(change(before, after)) == [("getUser", ["src/page.tsx:3"])]


def test_an_import_of_a_moved_file_is_found(change):
    body = "def load(path):\n    first = path\n    second = first\n    return second\n"
    result = change({"lib/core.py": body, "app.py": APP}, {"lib/core.py": None, "lib/loading.py": body})
    assert result.lost == [("lib/core.py", ["app.py"])]
    assert result.files[0].status == "R"


def test_a_module_turned_into_a_package_loses_nobody(change):
    body = "def load(path):\n    return path\n"
    assert change({"lib/core.py": body, "app.py": APP}, {"lib/core.py": None, "lib/core/__init__.py": body}).lost == []


def test_a_new_cycle_is_reported_once_and_an_old_one_is_not(change):
    result = change({"p/a.py": "from p import b\n", "p/b.py": "X = 1\n", "p/c.py": "from p import d\n", "p/d.py": "from p import c\n"},
                    {"p/b.py": "from p import a\nX = 1\n", "p/d.py": "from p import c\nY = 1\n"})
    assert result.cycles == [(["p/b.py", "p/a.py", "p/b.py"], 2, True)]


def test_a_cycle_closed_inside_a_function_is_marked(change):
    result = change({"a.py": "import b\n", "b.py": "X = 1\n"}, {"b.py": "def f():\n    import a\n    return a\n"})
    assert result.cycles[0][2] is False
    assert "внутри функции" in "\n".join(review_map.render(result, "ru"))


def test_a_new_dependency_between_old_directories(change):
    result = change({"core/a.py": "X = 1\n", "web/b.py": "Y = 1\n", "web/c.py": "from core import a\n"},
                    {"core/a.py": "from web import b\nX = 1\n", "new/d.py": "from core import a\n"})
    assert [link[:2] + link[4:] for link in result.new_links] == [("core", "web", True)]


def test_kinds_and_sizes(change):
    result = change({"a.py": "X = 1\n"}, {"tests/test_a.py": "import a\n", "package-lock.json": "{}\n", "README.md": "hi\n",
                                         ".github/workflows/ci.yml": "on: push\n", "data.bin": "x\n", "api/tx.pb.go": "package x\n", "a.py": "X = 2\n", "go.go": "package x\n"})
    assert {f.path: f.kind for f in result.files} == {
        "tests/test_a.py": "tests", "package-lock.json": "generated", "api/tx.pb.go": "generated", "README.md": "docs",
        ".github/workflows/ci.yml": "config", "data.bin": "data", "a.py": "code", "go.go": "code"}
    assert result.other_code == 1
    assert "| Код | 2 | +2 / −1 |" in review_map.render(result, "ru")
    assert "| `a.py` | +1 / −1 | 0 | 1 |" in review_map.render(result, "en")


def test_a_header_cannot_hide_code_as_generated(change):
    result = change({"a.py": "X = 1\n"}, {"b.py": "# @generated DO NOT EDIT\nX = 1\n"})
    assert result.files[0].kind == "code"


def test_a_change_without_code_says_links_were_not_computed(change):
    result = change({"README.md": "a\n"}, {"README.md": "b\n"})
    assert result.links_note == "no_source"
    assert "не считались" in "\n".join(review_map.render(result, "ru"))


def test_broken_code_is_named_not_skipped(change):
    result = change({"a.py": "def f(x):\n    return x\n"}, {"a.py": "def f(:\n"})
    assert result.unreadable == ["a.py"]


def test_hostile_text_stays_inside_one_code_span(change):
    name = "a`b|c\nd.py"
    try:
        result = change({"x.py": "X = 1\n"}, {name: "X = 1\n"})
    except OSError:
        pytest.skip("the file system does not allow this name")
    row = next(line for line in review_map.render(result, "en") if line.startswith("| `a"))
    assert row.count("`") == 2 and row.count("|") == 5


def test_large_hostile_files_are_read_quickly():
    started = time.monotonic()
    list(code._js_imports("import\n" * 100_000))
    list(code._js_imports("import {\n" * 80_000))
    with pytest.raises(ValueError):
        code._json_with_comments("/*" * 300_000)
    assert time.monotonic() - started < 10


def test_the_packet_carries_the_map_and_folds_a_long_list(change):
    change({"a.py": "X = 1\n"}, {f"m{i}.py": "X = 1\n" for i in range(40)})
    packet = review_packet.make_packet(change.repo, change.base, change.head, None, lang="ru")
    assert "## Карта изменения" in packet
    assert "<details><summary>Все изменённые файлы: 40</summary>" in packet
    assert packet.index("m39.py") > 0
    assert "## Map of the change" in review_packet.make_packet(change.repo, change.base, change.head, None, lang="en")


@pytest.mark.parametrize("new", [
    "@inject\ndef load(path, context): pass\n",
    "if enabled:\n    def load(path): pass\nelse:\n    def load(path, context): pass\n",
    "def __getattr__(name): return fallback\n",
    "for load in handlers: pass\n",
])
def test_uncertain_python_export(change, new):
    result = change({"lib/core.py": "def load(path): pass\n", "app.py": APP}, {"lib/core.py": new})
    assert result.links_note == ""
    assert result.breaks == []


@pytest.mark.parametrize("old,new,caller", [
    ("def f(a): pass", "def f(a,b,c): pass", "from api import f\nf(1,2)"),
    ("def f(x,/,**kw): pass", "def f(x,/,*,y=0,**kw): pass", "from api import f\nf(1,x=2)"),
    ("class C:\n def f(self,x): pass", "class C:\n def f(self): pass",
     "from api import C\nC.f(C())"),
    ("def f(x): pass", "def f(x,y): pass", "import api\ndef go(api): return api.f(1)"),
    ("def f(x): pass", "def f(x,y): pass",
     "def local():\n from api import f\ndef other(f): return f(1)"),
    ("class C(metaclass=M):\n def __init__(self): pass",
     "class C(metaclass=M):\n def __init__(self,x): pass", "from api import C\nC()"),
])
def test_only_a_new_certain_mismatch_counts(change, old, new, caller):
    assert change({"api.py": old, "app.py": caller}, {"api.py": new}).breaks == []


@pytest.mark.parametrize("caller", [
    "function g(f) { return f(1) }", "const g = f => f(1)", "const g = ({f}) => f(1)",
    "function g(ns) { return ns.f(1) }", "{ const {f} = other; f(1) }",
])
def test_shadowed_js_calls(change, caller):
    imports = "import {f} from './api';\nimport * as ns from './api';\n"
    assert change({"api.ts": "export function f(x) {}", "app.ts": imports + caller},
                  {"api.ts": "export function f(x,y) {}"}).breaks == []


def test_second_exported_variable_still_exists(change):
    assert change({"api.ts": "export const f=1", "app.ts": "import {f} from './api'"},
                  {"api.ts": "export const g=2, f=1"}).breaks == []


def test_changed_barrel_has_a_new_source(change):
    result = change({"api.ts": "export function f(x) {}", "bar.ts": "export {f} from './other'",
                     "other.ts": "export function f(x) {}", "app.ts": "import {f} from './bar'; f(1)"},
                    {"api.ts": "export function f(x,y) {}", "bar.ts": "export {f} from './api'"})
    # The changed barrel redirects the unchanged caller to the new signature.
    assert places(result) == [("f", ["app.ts:1"])]


def test_explicit_export_wins_over_star(change):
    result = change({"api.ts": "export function f(x) {}", "other.ts": "export function f(x) {}",
                     "bar.ts": "export * from './api';\nexport {f} from './other'",
                     "app.ts": "import {f} from './bar'; f(1)"}, {"api.ts": "export function f(x,y) {}"})
    assert result.breaks == []


@pytest.mark.parametrize("body", [
    "/*\nimport a from './a'\n*/", "const s = \"require('./a')\"",
    "import { type A } from './a'",
])
def test_non_runtime_text_does_not_close_cycle(change, body):
    assert change({"a.ts": "import './b'; export interface A {}", "b.ts": "export {}"},
                  {"b.ts": body}).cycles == []


def test_root_package_scan_terminates(tmp_path):
    import sys
    subprocess.run([sys.executable, "-c",
                    "from skilllayer._code_links import Resolver\n"
                    "class Tree:\n blobs = {'__init__.py': ('abc', 0)}\n def preload(self,p): pass\n"
                    "Resolver(Tree())"], check=True, timeout=3)


def test_unavailable_blob_is_not_an_empty_module(change, monkeypatch):
    monkeypatch.setattr(code, "MAX_FILE_BYTES", 100)
    result = change({"a.py": "def f(): pass", "app.py": "from a import f"},
                    {"a.py": "# " + "x" * 100 + "\ndef f(): pass"})
    assert not result.breaks and result.unreadable == ["a.py"]


def test_revision_and_path_can_share_a_name(change):
    change({"a.py": "x=1"}, {"a.py": "x=2"})
    (change.repo / change.base).touch()
    assert review_map.build(change.repo, change.base, change.head).files[0].status == "M"


def test_binary_rename_with_edits(change):
    data = "".join("record%04d\0\n" % i for i in range(200))
    result = change({"a.bin": data}, {"a.bin": None, "b.bin": data + "another\0\n"})
    assert result.files[0].status == "R"
    assert not any("Moved without edits" in s for s in review_map.render(result, "en"))


def test_link_example_filename_is_literal(change):
    result = change({"p/a.py": "", "q/[link](url).ts": "export const x=1", "p/start.ts": ""},
                    {"p/start.ts": "import '../q/[link](url).ts'"})
    assert any("`[link](url).ts`" in row for row in review_map.render(result, "en"))


def test_replacement_module_and_deleted_module_in_same_importer(change):
    result = change({"keep.py": "V=1", "drop.py": "W=2", "app.py": "import keep, drop"},
                    {"keep.py": None, "keep/__init__.py": "V=1", "drop.py": None})
    assert result.lost == [("drop.py", ["app.py"])]


def test_optional_deleted_module(change):
    result = change({"a.py": "X=1", "app.py": "try:\n import a\nexcept ImportError:\n pass"}, {"a.py": None})
    assert result.lost == []


def test_stub_has_no_runtime_import_cycle(change):
    result = change({"api.pyi": "X: int", "x.py": "import api"}, {"api.pyi": "import x\nX: int"})
    assert result.cycles == []


def test_first_link_from_root_is_per_directory(change):
    result = change({"a.ts": "import './lib/one/x'", "b.ts": "", "lib/one/x.ts": "", "lib/two/y.ts": ""},
                    {"b.ts": "import './lib/two/y'"})
    assert [link[-1] for link in result.new_links] == [False]


def test_generic_call_with_simple_type_arguments(change):
    result = change({"a.ts": "export function f<T>(x:T) {}", "b.ts": "import {f} from './a'; f<string>('x')"},
                    {"a.ts": "export function f<T>(x:T,y:T) {}"})
    assert places(result) == [("f", ["b.ts:1"])]


def test_union_and_separate_scope_receivers(change):
    caller = ("from api import C\n"
              "def one(item: C | Other): return item.f(1)\n"
              "def two(obj: C): return obj\n"
              "def three(obj: Other): return obj.f(1)\n")
    assert not change({"api.py": "class C:\n def f(self,x): pass", "app.py": caller},
                      {"api.py": "class C:\n def f(self,x,y): pass"}).breaks


def test_conditional_import_is_not_a_barrel(change):
    result = change({"api.py": "def f(x): pass", "bar.py": "def other():\n from api import f\nf = other",
                     "app.py": "from bar import f\nf(1)"}, {"api.py": "def f(x,y): pass"})
    assert not result.breaks


def test_star_with_local_definition(change):
    result = change({"a.py": "def f(x): pass", "bar.py": "from a import *\ndef f(x): pass",
                     "app.py": "from bar import f\nf(1)"}, {"a.py": "def f(x,y): pass"})
    assert not result.breaks


def test_deleted_module_with_symlink_replacement(change):
    # Build the second tree with a link in place of the original module.
    change({"api.py": "X=1", "app.py": "import api"}, {"api.py": None, "other.py": "X=1"})
    (change.repo / "api.py").symlink_to("other.py")
    subprocess.run(["git", "-C", str(change.repo), "add", "api.py"], check=True)
    tree = subprocess.check_output(["git", "-C", str(change.repo), "write-tree"], text=True).strip()
    assert not review_map.build(change.repo, change.base, tree).breaks


def test_changed_binary_line_count_is_unknown(change):
    result = change({"a.py": "a\0b"}, {"a.py": "c\0d"})
    row = next(s for s in review_map.render(result, "en") if "`a.py`" in s)
    assert "+0 / −0" not in row


def test_git_reads_disable_lazy_fetch(change, monkeypatch):
    change({"a.py": ""}, {"a.py": "X=1"})
    original = subprocess.run
    def check(args, **kwargs):
        if args[0] == "git":
            assert kwargs.get("env", {}).get("GIT_ALLOW_PROTOCOL") == ""
        return original(args, **kwargs)
    monkeypatch.setattr(subprocess, "run", check)
    review_packet.make_packet(change.repo, change.base, change.head, None)


def test_batch_budget_applies_to_config_files(change, monkeypatch):
    monkeypatch.setattr(code, "MAX_TOTAL_BYTES", 100)
    result = change({"a.py": "", "package.json": " " * 110 + "{}"}, {"a.py": "x=1"})
    assert result.links_note == "too_large"


@pytest.mark.parametrize("body,caller", [
    ("from functools import partial\nload=partial(print, 'log')", "from api import load\nload(1)"),
    ("from typing import overload\n@overload\ndef load(x:int): ...\n"
     "@overload\ndef load(x:str,y:int): ...\ndef load(*args): pass", "from api import load\nload(1)"),
    ("from somewhere import *", "from api import load\nload(1)"),
    ("from dataclasses import dataclass\n@dataclass\nclass load:\n x: int", "from api import load\nload(1)"),
    ("from typing import NamedTuple\nclass load(NamedTuple):\n x: int", "from api import load\nload(1)"),
    ("from enum import Enum\nclass load(Enum):\n X=1", "from api import load\nload(1)"),
    ("class Handler:\n def __call__(self,x): pass\nload=Handler()", "from api import load\nload(1)"),
])
def test_dynamic_python_callables_are_left_alone(change, body, caller):
    assert change({"api.py": "def load(x): pass", "app.py": caller}, {"api.py": body}).breaks == []


@pytest.mark.parametrize("body", [
    "export function f(x:number,y?:string) {}",
    "export function f(x:number):number; export function f(x:number,y?:number){return x}",
    "export function f(x:number) {} export namespace f { export const version=1 }",
])
def test_surviving_typescript_calls(change, body):
    assert not change({"api.ts": "export function f(x:number) {}", "a.ts": "import {f} from './api'; f(1)"},
                      {"api.ts": body}).breaks


def test_default_before_required_parameter(change):
    result = change({"api.ts": "export default function f(x=0) {}", "a.ts": "import f from './api'; f(1)"},
                    {"api.ts": "export default function f(x=0,y:string) {}"})
    assert places(result) == [("default", ["a.ts:1"])]


def test_explicit_classmethod_call_keeps_bound_cls(change):
    result = change({"api.py": "class C:\n @classmethod\n def make(cls,x): pass",
                     "app.py": "from api import C\nC.make(1)"},
                    {"api.py": "class C:\n @classmethod\n def make(cls,x,y): pass"})
    assert places(result) == [("C.make", ["app.py:2"])]


def test_plain_js_relational_expression_is_not_a_generic_call(change):
    result = change({"api.js": "export function f(x) {}", "a.js": "import {f} from './api'; const ok = f < n > (1)"},
                    {"api.js": "export function f(x,y) {}"})
    assert not result.breaks


def test_jsx_text_is_not_a_call(change):
    result = change({"api.ts": "export function f(x) {}", "a.tsx": "import {f} from './api'; const page = <p>f(1)</p>"},
                    {"api.ts": "export function f(x,y) {}"})
    assert not result.breaks


def test_unreadable_js_does_not_erase_other_findings(change):
    result = change({"a.ts": "export function f(x) {}", "b.ts": "import {f} from './a'; f(1)",
                     "c.ts": "export {}"}, {"a.ts": "export function f(x,y) {}", "c.ts": "/*"})
    assert places(result) == [("f", ["b.ts:1"])]
    assert result.unreadable == ["c.ts"]


def test_stub_change_with_runtime_module_sibling(change):
    result = change({"api.py": "def f(x): pass", "api.pyi": "def f(x): ...", "a.py": "from api import f\nf(1)"},
                    {"api.pyi": "def f(x,y): ..."})
    assert not result.breaks


def test_ambiguous_package_roots(change):
    result = change({"root1/lib/__init__.py": "", "root1/lib/a.py": "def f(x): pass", "root2/lib/__init__.py": "",
                     "root2/lib/a.py": "def f(x): pass", "app.py": "from lib.a import f\nf(1)"},
                    {"root1/lib/a.py": "def f(x,y): pass"})
    assert not result.breaks


def test_namespace_package_persists_after_init_removed(change):
    result = change({"lib/__init__.py": "", "lib/a.py": "X=1", "app.py": "import lib"}, {"lib/__init__.py": None})
    assert not result.lost


def test_reexport_local_override_in_js_barrel(change):
    assert not change({"a.ts": "export function f(x) {}", "bar.ts": "export * from './a'; export function f(x) {}",
                       "app.ts": "import {f} from './bar'; f(1)"}, {"a.ts": "export function f(x,y) {}"}).breaks


def test_positional_only_with_same_named_extra_keyword(change):
    result = change({"api.py": "def f(*args,**kwargs): pass", "app.py": "from api import f\nf(1,x=2)"},
                    {"api.py": "def f(x,/,**kwargs): pass"})
    assert not result.breaks


def test_added_positional_only_argument_is_needed_despite_extra_keyword(change):
    result = change({"api.py": "def f(**kwargs): pass", "app.py": "from api import f\nf(x=2)"},
                    {"api.py": "def f(x,/,**kwargs): pass"})
    assert places(result) == [("f", ["app.py:2"])]


def test_local_import_can_still_be_removed(change):
    result = change({"api.py": "def f(x): pass", "app.py": "def g():\n from api import f\n return f(1)"},
                    {"api.py": "X=1"})
    assert places(result) == [("f", ["app.py:2"])]


def test_rename_has_one_row_in_packet(change, monkeypatch):
    change({"old.py": "X=1"}, {"new.py": "X=1", "old.py": None})
    monkeypatch.setattr(review_packet, "_MAX_OPEN_FILES", 0)
    packet = review_packet.make_packet(change.repo, change.base, change.head, None, lang="en")
    assert "All changed files: 1" in packet and "old.py" in packet and "new.py" in packet


def test_unreadable_base_cannot_prove_cycle_is_new(change):
    result = change({"a.py": "import b", "b.py": "import a\ndef broken(:"},
                    {"b.py": "import a\ndef fixed(): pass"})
    assert not result.cycles


def test_import_rebound_by_another_module(change):
    result = change({"a.py": "def f(x): pass", "b.py": "def f(x): pass",
                     "app.py": "from a import f\nfrom b import f\nf(1)"},
                    {"a.py": "def f(x,y): pass", "b.py": "def f(x,y): pass"})
    # The name use cannot be assigned to both imports.
    assert all(item.path == "b.py" for item in result.breaks)
    assert len(result.breaks) <= 1


def test_missing_keyword_previously_given_as_extra_positional(change):
    result = change({"a.py": "def f(*args): pass", "app.py": "from a import f\nf(1)"},
                    {"a.py": "def f(*args,x): pass"})
    assert places(result) == [("f", ["app.py:2"])]


def test_type_only_use_does_not_call_value(change):
    result = change({"a.ts": "export function F(x:number) {}", "b.ts": "import type {F} from './a';\n"
                     "declare function demo(F: typeof console.log): void;"},
                    {"a.ts": "export function F(x:number,y:number) {}"})
    assert not result.breaks


def test_js_arguments_object_keeps_extra_arguments(change):
    result = change({"api.js": "export function f(x) { return x }", "a.js": "import {f} from './api'; f(1)"},
                    {"api.js": "export function f() { return arguments[0] }"})
    assert not result.breaks


def test_optional_then_required_does_not_become_optional_ts_type(change):
    result = change({"api.ts": "export function f(x=1) {}", "a.ts": "import {f} from './api'; f()"},
                    {"api.ts": "export function f(x=1,y: {prop?:string}) {}"})
    assert places(result) == [("f", ["a.ts:1"])]


def test_top_level_dynamic_import_does_not_claim_call_inside_function(change):
    result = change({"a.js": "import './b'", "b.js": "export {}"}, {"b.js": "const a = import('./a')"})
    assert not any("inside a function" in row for row in review_map.render(result, "en"))


def test_large_cycle_search_has_a_work_budget(monkeypatch):
    monkeypatch.setattr(review_map, "MAX_ROUTE_VISITS", 3, raising=False)
    links = {str(i): {str((i+1) % 8)} for i in range(8)}
    after = code.Links(runtime=links, load=links)
    with pytest.raises(code.TooLarge):
        review_map._compare_links(review_map.ReviewMap([]), code.Links(), after, {})


def test_submodule_diff_ignores_local_display_preferences(change):
    change({"a.py": "X=1"}, {"a.py": "X=2"})
    def git(*args):
        return subprocess.check_output(["git", "-C", str(change.repo), *args], text=True).strip()
    git("update-index", "--add", "--cacheinfo", f"160000,{change.base},vendor")
    tree = git("write-tree")
    git("config", "diff.ignoreSubmodules", "all")
    assert [(f.path, f.status) for f in review_map.changed_files(change.repo, change.head, tree)] == [("vendor", "A")]


def test_binary_kind_total_preserves_unknown(change):
    result = change({"a.bin": "a\0b"}, {"a.bin": "c\0d"})
    assert "| Data and other | 1 | — |" in review_map.render(result, "en")


def test_unreadable_added_source_is_named(change):
    result = change({"app.py": ""}, {"broken.py": "def f(:"})
    assert result.unreadable == ["broken.py"]


def test_option_like_filename_and_hostile_default_are_literal(change):
    path = "--name-status.py"
    result = change({"a.py": "def f(x='old'): pass", "app.py": "from a import f\nf()"},
                    {"a.py": "def f(y,x='`|<tag>'): pass", path: "raise RuntimeError('never import me')"})
    assert places(result) == [("f", ["app.py:2"])]
    row = next(s for s in review_map.render(result, "en") if "still the old way:" in s)
    assert row.count("`") == 8 and "|" not in row
    assert any(f.path == path and f.status == "A" for f in result.files)


def test_commonjs_literal_requires_still_find_a_removed_file(change):
    result = change({"api.js": "exports.x = 1", "a.js": "const api = require('./api')"}, {"api.js": None})
    assert result.lost == [("api.js", ["a.js"])]


def test_exported_call_in_js_object_is_valid_at_old_arity(change):
    result = change({"api.js": "export function f(x,y) {}", "app.js": "import {f} from './api'; f(1,2)"},
                    {"api.js": "export function f(x) {return x}"})
    assert not result.breaks  # JavaScript permits redundant positional arguments.


def test_inner_import_of_replaced_submodule_still_resolves(change):
    result = change({"lib/__init__.py": "from .api import load", "lib/api.py": "def load(x): pass",
                     "app.py": "def caller():\n from lib import load\n return load"},
                    {"lib/__init__.py": "", "lib/load.py": "X=1"})
    assert not result.breaks


def test_graph_and_caller_agree_on_type_only_declaration_files(change):
    result = change({"a.ts": "import type {X} from './b'; export interface A {}", "b.d.ts": "export interface X {}",
                     "b.ts": "import './a'"}, {"b.d.ts": "import './a'; export interface X {}"})
    assert not result.cycles


def test_dynamic_conditional_rebinding(change):
    result = change({"api.py": "def f(x): pass", "app.py": "from api import f\nf(1)"},
                    {"api.py": "def f(x,y): pass\nif compatibility:\n f = fallback"})
    assert not result.breaks


def test_python_optional_import_fallback_with_module_attributes(change):
    result = change({"api.py": "def f(x): pass", "app.py": "try:\n import api\nexcept ImportError:\n import fallback as api\napi.f(1)"},
                    {"api.py": "def f(x,y): pass"})
    assert not result.breaks


def test_moving_the_old_link_does_not_erase_directory_history(change):
    result = change({"p/old.ts": "import '../q/a'", "p/new.ts": "", "q/a.ts": "export {}"},
                    {"p/old.ts": None, "other/old.ts": "import '../q/a'", "p/new.ts": "import '../q/a'; export {}"})
    assert not any(link[:2] == ("p", "q") for link in result.new_links)


def test_missing_git_blob_keeps_inventory_without_guessing_lines(change):
    change({"a.py": "def f(): pass", "app.py": "from a import f"}, {"a.py": "def f(): return 1"})
    def git(*args):
        return subprocess.check_output(["git", "-C", str(change.repo), *args], text=True).strip()
    missing = "1" * len(change.head)
    git("update-index", "--info-only", "--cacheinfo", f"100644,{missing},a.py")
    tree = git("write-tree", "--missing-ok")
    result = review_map.build(change.repo, change.head, tree)
    assert [(f.path, f.status, f.added) for f in result.files] == [("a.py", "M", None)]
    assert not result.breaks
    assert result.links_note == "failed" or result.unreadable == ["a.py"]


def test_instance_receiver_rebound_in_another_scope(change):
    result = change({"api.py": "class C:\n def f(self,x): pass",
                     "app.py": "from api import C\na = C()\ndef g(a): return a.f(1)"},
                    {"api.py": "class C:\n def f(self,x,y): pass"})
    assert not result.breaks


def test_star_reexport_does_not_assume_names_from_unresolved_star(change):
    result = change({"api.py": "def f(x): pass", "app.py": "from bar import f\nf(1)",
                     "bar.py": "from api import *\nfrom external import *"}, {"api.py": "def f(x,y): pass"})
    assert not result.breaks


def test_optional_import_guard_catches_broad_exception(change):
    result = change({"api.py": "def f(x): pass", "app.py": "try:\n from api import f\nexcept Exception:\n pass"},
                    {"api.py": "X=1"})
    assert not result.breaks


def test_shadowed_require_cannot_close_an_import_cycle(change):
    result = change({"a.ts": "import './b'", "b.ts": "export {}"},
                    {"b.ts": "export function load(require) { return require('./a') }"})
    assert not result.cycles


def test_ts_namespace_import_as_value_is_not_a_call_on_the_module(change):
    result = change({"api.ts": "export function f(x) {}", "bar.ts": "export * as ns from './api'",
                     "app.ts": "import {ns} from './bar'; ns.f(1)"}, {"api.ts": "export function f(x,y) {}"})
    assert not result.lost


def test_missing_target_of_js_import_has_symlink_alternative(change):
    change({"api.ts": "export const x=1", "app.ts": "import './api'"},
           {"api.ts": None, "real.ts": "export const x=2"})
    (change.repo / "api.js").symlink_to("real.ts")
    subprocess.run(["git", "-C", str(change.repo), "add", "api.js"], check=True)
    tree = subprocess.check_output(["git", "-C", str(change.repo), "write-tree"], text=True).strip()
    assert not review_map.build(change.repo, change.base, tree).lost


def test_source_renamed_to_other_extension_still_checks_old_importers(change):
    result = change({"api.py": "X=1", "app.py": "import api"}, {"api.py": None, "api.txt": "X=1"})
    assert result.lost == [("api.py", ["app.py"])]


def test_default_export_can_be_an_object_literal(change):
    result = change({"api.ts": "export default function f(x) {}", "app.ts": "import value from './api'"},
                    {"api.ts": "export default {run(x) {return x}}"})
    assert not result.breaks


def test_type_star_barrel_keeps_type_name(change):
    result = change({"api.ts": "export interface T {}", "app.ts": "import type {T} from './api'",
                     "other.ts": "export interface T {}"}, {"api.ts": "export type * from './other'"})
    assert not result.breaks


def test_local_changed_binary_remains_visible_in_reading_order(change):
    body = "".join("record%04d\0\n" % i for i in range(200))
    result = change({"a.go": body}, {"a.go": None, "b.go": body + "new\0\n"})
    assert [r[0].path for r in result.order] == ["b.go"]


def test_projected_importer_count_agrees_with_removed_module(change):
    result = change({"api.py": "X=1", "app.py": "import api"}, {"api.py": None})
    assert result.lost == [("api.py", ["app.py"])]
    assert "| `api.py` (deleted, left places behind) | +0 / −1 | 1 |" in "\n".join(review_map.render(result, "en"))


def test_missing_blob_during_rename_detection_keeps_paths(change):
    change({"a.py": "X=1"}, {"a.py": "X=2"})
    def git(*args):
        return subprocess.check_output(["git", "-C", str(change.repo), *args], text=True).strip()
    git("update-index", "--force-remove", "a.py")
    git("update-index", "--add", "--info-only", "--cacheinfo", f"100644,{'1' * len(change.head)},b.py")
    tree = git("write-tree", "--missing-ok")
    result = review_map.build(change.repo, change.head, tree)
    assert {f.path for f in result.files} == {"a.py", "b.py"}


def test_a_picture_does_not_hide_the_line_count_of_its_group(change):
    result = change({"a.py": "X = 1\n"}, {"data.json": "{}\n", "logo.png": "\0\0"})
    assert "| Данные и прочее | 2 | +1 / −0 (без двоичных: 1) |" in review_map.render(result, "ru")


def test_a_main_guard_does_not_hide_a_removed_name(change):
    guard = "\n\nif __name__ == '__main__':\n    print(1)\n"
    result = change({"lib/core.py": "def load(path):\n    return path\n" + guard, "app.py": APP},
                    {"lib/core.py": "def fetch(path):\n    return path\n" + guard})
    assert places(result) == [("load", ["app.py:1"])]


def test_a_name_still_bound_in_a_branch_is_not_removed(change):
    result = change({"lib/core.py": "def load(path):\n    return path\n", "app.py": APP},
                    {"lib/core.py": "try:\n    from fast import load\nexcept ImportError:\n    load = None\n"})
    assert result.breaks == []


@pytest.mark.parametrize("head", [
    "from contextlib import contextmanager\n\n@contextmanager\n",
    "import contextlib as c\n\n@c.contextmanager\n",
    "import functools\n\n@functools.lru_cache(maxsize=None)\n",
])
def test_a_standard_decorator_does_not_hide_a_forgotten_call(change, head):
    result = change({"lib/core.py": head + "def load(path):\n    yield path\n", "app.py": APP},
                    {"lib/core.py": head + "def load(path, strict):\n    yield path\n"})
    assert places(result) == [("load", ["app.py:5"])]


@pytest.mark.parametrize("head", [
    "from ours import contextmanager\n\n@contextmanager\n",
    "from .contextlib import contextmanager\n\n@contextmanager\n",
    "from contextlib import contextmanager\n\ndef contextmanager(f):\n    return lambda *a: f(*a, 1)\n\n@contextmanager\n",
    "try:\n    from functools import cache\nexcept ImportError:\n    cache = None\n\n@cache\n",
    "import functools\n\n@functools.wraps(print)\n",
    "import functools\n\n@functools.cache\n@ours\n",
])
def test_an_unknown_decorator_keeps_the_map_silent(change, head):
    assert change({"lib/core.py": head + "def load(path):\n    yield path\n", "app.py": APP},
                  {"lib/core.py": head + "def load(path, strict):\n    yield path\n"}).breaks == []


def test_caching_an_async_function_is_not_a_break(change):
    app = "from lib.core import load\n\n\nasync def main():\n    return await load('a')\n"
    assert change({"lib/core.py": "async def load(path):\n    return path\n", "app.py": app},
                  {"lib/core.py": "from functools import cache\n\n@cache\nasync def load(path):\n    return path\n"}).breaks == []


def test_many_decorated_functions_are_read_in_reasonable_time():
    text = "from functools import cache\n" + "@cache\ndef f():\n    pass\n" * 20000
    start = time.time()
    code.python_interface(text)
    assert time.time() - start < 10


def test_conditional_rebinding_of_standard_decorator(change):
    prefix = ("from functools import cache\n"
              "if True:\n    from adapters import flexible as cache\n"
              "@cache\n")
    before = {"lib/core.py": prefix + "def load(path): return path\n", "app.py": APP,
              "adapters.py": "def flexible(fn): return lambda *args: args[0]\n"}
    assert not change(before, {"lib/core.py": prefix + "def load(path, strict): return path\n"}).breaks


@pytest.mark.parametrize(("exports", "reported"), [
    ("DEFAULT = 1\n", True),
    ("load = 1\n", False),
    ("load = 1\n__all__ = ['DEFAULT']\nDEFAULT = 1\n", True),
    ("load = 1\n__all__: list[str] = ['load']\n", False),
    ("load = 1\n__all__ = ('load',)\n", False),
    ("load = 1\n__all__ = ['DEFAULT'] + ['load']\n", False),
    ("load = 1\n__all__ = []\n__all__.append('load')\n", False),
    ("def __getattr__(name): return 1\n", False),
    ("invalid python!\n", False),
])
def test_removed_name_with_local_star_import(change, exports, reported):
    prefix = "from .constants import *\n"
    result = change({"lib/core.py": prefix + "def load(path): return path\n", "app.py": APP,
                     "lib/constants.py": exports},
                    {"lib/core.py": prefix + "def fetch(path): return path\n"})
    assert places(result) == ([("load", ["app.py:1"])] if reported else [])


@pytest.mark.parametrize(("before_exports", "after_exports", "reported"), [
    ("load = 1\n", "DEFAULT = 1\n", True),
    ("DEFAULT = 1\n", "load = 1\n", False),
])
def test_nested_absolute_and_relative_stars_use_each_git_tree(change, before_exports, after_exports, reported):
    prefix = "from lib.defaults import *\n"
    result = change({"lib/core.py": prefix + "def load(path): return path\n", "app.py": APP,
                     "lib/defaults/__init__.py": "from ..constants import *\n", "lib/constants.py": before_exports},
                    {"lib/core.py": prefix + "def fetch(path): return path\n", "lib/constants.py": after_exports})
    assert (("load", ["app.py:1"]) in places(result)) is reported


@pytest.mark.parametrize("shape", ["external", "missing", "stub", "cycle", "depth", "ambiguous"])
def test_unresolved_star_import_keeps_absence_uncertain(change, shape):
    before = {"lib/core.py": "def load(path): return path\n", "app.py": APP}
    star = "from .constants import *\n"
    if shape == "external":
        star = "from external_package import *\n"
    elif shape == "stub":
        before["lib/constants.pyi"] = "DEFAULT: int\n"
    elif shape == "cycle":
        before["lib/constants.py"] = "from .core import *\n"
    elif shape == "depth":
        before["lib/constants.py"] = "from .d0 import *\n"
        before.update({f"lib/d{i}.py": f"from .d{i+1} import *\n" for i in range(13)})
        before["lib/d13.py"] = "DEFAULT = 1\n"
    elif shape == "ambiguous":
        before.update({"lib/constants.py": "DEFAULT = 1\n", "lib/constants/__init__.py": "load = 1\n"})
    result = change(before, {"lib/core.py": star + "def fetch(path): return path\n"})
    assert not result.breaks
    assert not result.links_note


@pytest.mark.parametrize(("old_exports", "new_exports", "reported"), [
    ("DEFAULT = 1\n", "load = lambda *args: None\n", False),
    ("load = lambda *args: None\n", "DEFAULT = 1\n", False),
    ("DEFAULT = 1\n", "DEFAULT = 2\n", True),
])
def test_trailing_star_can_replace_the_function_in_either_tree(change, old_exports, new_exports, reported):
    star = "from .constants import *\n"
    result = change({"lib/core.py": "def load(path): return path\n" + star, "app.py": APP,
                     "lib/constants.py": old_exports},
                    {"lib/core.py": "def load(path, strict): return path\n" + star, "lib/constants.py": new_exports})
    assert places(result) == ([("load", ["app.py:5"])] if reported else [])


@pytest.mark.parametrize(("exports", "reported"), [("", True), ("__all__ = []\n", False)])
def test_star_reexport_witness_requires_the_exported_name(change, exports, reported):
    before = {"api.py": exports + "def load(path): return path\n", "bar.py": "from api import *\n",
              "app.py": "from bar import load\nload('a')\n"}
    result = change(before, {"api.py": exports + "def load(path, strict): return path\n"})
    assert places(result) == ([("load", ["app.py:2"])] if reported else [])


def test_changed_star_reexport_cannot_supply_a_before_and_after_witness(change):
    before = {"api.py": "def load(path): return path\n",
              "bar.py": "from other import *\n",
              "other.py": "def load(path, strict): return path\n",
              "app.py": "from bar import load\nload('a')\n"}
    result = change(before, {"api.py": "def load(path, strict): return path\n",
                             "bar.py": "from api import *\n"})
    assert not result.breaks


@pytest.mark.parametrize(("offered", "reported"), [("OTHER = 1\n", True), ("load = print\n", False)])
def test_star_in_a_caller_can_rebind_the_imported_function(change, offered, reported):
    caller = "from lib.core import load\nfrom helpers import *\nload('a')\n"
    before = {"lib/core.py": "def load(path): return path\n", "helpers.py": offered, "app.py": caller}
    result = change(before, {"lib/core.py": "def load(path, strict): return path\n"})
    assert places(result) == ([("load", ["app.py:3"])] if reported else [])


@pytest.mark.parametrize(("star_first", "reported"), [(True, True), (False, False)])
def test_an_explicit_caller_import_can_overwrite_an_unknown_star(change, star_first, reported):
    star, explicit = "from external import *\n", "import lib.core as _core\n"
    caller = (star + explicit if star_first else explicit + star) + "_core.load('a')\n"
    result = change({"lib/core.py": "def load(path): return path\n", "app.py": caller},
                    {"lib/core.py": "def load(path, strict): return path\n"})
    assert places(result) == ([("load", ["app.py:3"])] if reported else [])


def test_type_checking_import_is_not_a_runtime_removal_witness(change):
    caller = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from lib.core import load\n"
    result = change({"lib/core.py": "def load(path): return path\n", "app.py": caller},
                    {"lib/core.py": "def fetch(path): return path\n"})
    assert not result.breaks


def test_type_checking_import_is_not_a_missing_module_witness(change):
    caller = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import lib.core\n"
    result = change({"lib/core.py": "def load(path): return path\n", "app.py": caller}, {"lib/core.py": None})
    assert not result.lost


def test_a_star_blob_is_parsed_once_and_resolved_where_it_is_imported(change, monkeypatch):
    root = "from .constants import *\n"
    change({"pkg/a/core.py": root, "pkg/b/core.py": root, "pkg/a/constants.py": "first = 1\n",
            "pkg/b/constants.py": "second = 1\n"}, {"pkg/a/constants.py": "third = 1\n"})
    base = code.Tree(change.repo, change.base)
    head = code.Tree(change.repo, change.head)
    head.share(base)
    old_python, new_python = code.PythonInterfaces(base), code.PythonInterfaces(head)
    calls = []
    parse = code.parse_python

    def count(text):
        calls.append(text)
        return parse(text)

    monkeypatch.setattr(code, "parse_python", count)
    assert old_python.exports("pkg/a/core.py") == {"first"}
    assert new_python.exports("pkg/a/core.py") == {"third"}
    assert new_python.exports("pkg/b/core.py") == {"second"}
    assert calls.count(root) == 1


@pytest.mark.parametrize(("registry", "reported"), [
    ("def inspect(name): return name in sys.modules\n", True),
    ("def inspect(name): return sys.modules.get(name)\n", True),
    ("def lookup(name):\n    if ready and (mod := sys.modules.get(name)):\n"
     "        return mod\n    mod = make_module()\n    configure(mod)\n    return mod\n", True),
    ("def install(spec, mod): sys.modules[spec.name] = mod\n", True),
    ("def inspect(): return __name__ in sys.modules\n", True),
    ("def inspect(other): return other.modules\n", True),
    ("def inspect(): return sys.modules['other_module']\n", True),
    ("def inspect(): return sys.modules[__name__]\n", False),
    ("sys.modules[__name__] = replacement\n", False),
    ("name = __name__\nself_module = sys.modules.get(name)\n", False),
    ("name = 'lib.core'\nself_module = sys.modules.get(name)\n", False),
    ("spec = find_spec(__name__)\nsys.modules[spec.name] = replacement\n", False),
    ("spec.name = __name__\nloader_spec = spec\nsys.modules[loader_spec.name] = replacement\n", False),
    ("table = sys.modules\nkey = __spec__.name\ntable[key] = replacement\n", False),
    ("from sys import modules as table\nmodule = table[__name__]\n", False),
    ("def install(name):\n    target = sys.modules.get(name)\n    target.load = fetch\n", False),
    ("def install(name):\n    target = sys.modules.get(name)\n    configure(target)\n", False),
    ("def install(name):\n    if (target := sys.modules.get(name)) and configure(target):\n"
     "        return target\n", False),
    ("def inspect(name): return sys.modules[name]\n", False),
    ("def execute(self, source):\n    namespace = vars(sys.modules[self.__module__])\n"
     "    exec(source, namespace, locals())\n", False),
])
def test_sys_modules_only_opens_a_potential_self_access(change, registry, reported):
    prefix = "import sys\n"
    result = change({"lib/core.py": prefix + "def load(path): return path\n" + registry, "app.py": APP},
                    {"lib/core.py": prefix + "def fetch(path): return path\n" + registry})
    assert places(result) == ([("load", ["app.py:1"])] if reported else [])


@pytest.mark.parametrize(("replacement", "reported"), [
    ("globals()['unrelated'] = fetch\n", True),
    ("globals()['load'] = fetch\n", False),
    ("globals()[key] = fetch\n", False),
    ("def fetch(path, x=(load := object())): return path\n", False),
    ("[(load := item) for item in items]\n", False),
    ("[item for load in items for item in load]\n", True),
])
def test_literal_and_scoped_namespace_bindings_are_name_local(change, replacement, reported):
    result = change({"lib/core.py": "def load(path): return path\n", "app.py": APP},
                    {"lib/core.py": "def fetch(path): return path\n" + replacement})
    assert places(result) == ([("load", ["app.py:1"])] if reported else [])


@pytest.mark.parametrize(("binding", "reported"), [("OTHER", True), ("Store", False)])
def test_literal_namespace_write_can_replace_a_class_and_its_methods(change, binding, reported):
    prefix = "class Store:\n    def load(self, path{}): return path\n"
    after = prefix.format(", strict") + f"\nglobals()[{binding!r}] = alternate\n"
    result = change({"lib/core.py": prefix.format(""),
                     "app.py": "from lib.core import Store\nstore = Store()\nstore.load('a')\n"},
                    {"lib/core.py": after})
    assert places(result) == ([("Store.load", ["app.py:3"])] if reported else [])


@pytest.mark.parametrize(("prefix", "reported"), [
    ("import functools as ft\n@ft.cache\n", True),
    ("import functools as ft\n@ft.lru_cache\n", True),
    ("from functools import lru_cache as memo\n@memo(-1, typed=True)\n", True),
    ("import functools\nmemo = functools.lru_cache\n@memo(maxsize=64)\n", True),
    ("from functools import cache as memo\n@memo\n", True),
    ("from functools import singledispatch\n@singledispatch\n", False),
    ("from functools import lru_cache\n@lru_cache(wrapper)\n", False),
    ("from functools import cache\n@cache()\n", False),
    ("from .functools import cache\n@cache\n", False),
    ("import functools as ft\nother = ft\nother.cache = flexible\n@ft.cache\n", False),
    ("import functools as ft\nif enabled:\n    other = ft\n    other.cache = flexible\n@ft.cache\n", False),
    ("from functools import cache\nfrom external import *\n@cache\n", False),
    ("from external import *\nfrom functools import cache\n@cache\n", True),
    ("import functools\nif alternative:\n    memo = flexible\nelse:\n"
     "    memo = functools.lru_cache\n@memo(maxsize=64)\n", False),
])
def test_cache_decorator_must_be_known(change, prefix, reported):
    before = {"lib/core.py": prefix + "def load(path): return path\n", "app.py": APP}
    result = change(before, {"lib/core.py": prefix + "def load(path, strict): return path\n"})
    assert places(result) == ([("load", ["app.py:5"])] if reported else [])


def test_repo_module_shadowing_functools_is_not_a_standard_cache(change):
    prefix = "import functools\n@functools.cache\n"
    result = change({"lib/core.py": prefix + "def load(path): return path\n", "app.py": APP,
                     "src/functools.py": "def cache(fn): return lambda *a: a\n"},
                    {"lib/core.py": prefix + "def load(path, strict): return path\n"})
    assert not result.breaks


@pytest.mark.parametrize(("decorator", "reported"), [("lru_cache()", True), ("singledispatch", False)])
def test_only_signature_preserving_standard_decorators_are_used_for_methods(change, decorator, reported):
    source = ("from functools import lru_cache, singledispatch\nclass Store:\n"
              f"    @{decorator}\n    def load(self, path{{}}): return path\n")
    caller = "from lib.core import Store\nstore = Store()\nstore.load('a')\n"
    result = change({"lib/core.py": source.format(""), "app.py": caller},
                    {"lib/core.py": source.format(", strict")})
    assert places(result) == ([("Store.load", ["app.py:3"])] if reported else [])


def test_optional_member_is_not_the_imported_js_namespace(change):
    before = {"api.js": "export function read(x) {}", "caller.js":
              "import * as api from './api.js';\nexport function run(other){ other?.api.read(1); }"}
    assert not change(before, {"api.js": "export const replacement = 1;"}).breaks


def test_attribute_chain_does_not_store_quadratic_prefix_text():
    # A small, valid caller used to keep a separate long string for every prefix.
    text = "api.read" + ".attribute" * 900
    body = code._PythonBody(code.parse_python(text))
    assert "api.read" in body.attributes
    assert sum(map(len, body.attributes)) <= 64 * len(text)


def test_deep_python_and_javascript_input_terminates_in_a_child_process():
    import sys

    script = ("from skilllayer import _code_links as code\n"
              "tree = code.parse_python('obj' + '.attribute' * 100_000)\n"
              "if tree is not None: code._PythonBody(tree)\n"
              "assert code.js_interface('export const x = ' + '('.join(['f'] * 5000) + ')' * 4999)"
              " is not None\n")
    subprocess.run([sys.executable, "-c", script], check=True, timeout=15)


def test_a_module_used_as_an_attribute_of_its_package_is_a_link(change):
    result = change({"app/__init__.py": "", "app/web.py": "X = 1\n", "main.py": "import app\n\nprint(app.web.X)\n"},
                    {"app/web.py": "X = 2\n"})
    assert [(row[0].path, row[1]) for row in result.order] == [("app/web.py", 1)]


@pytest.mark.parametrize("declaration", [
    "export const item: Record<string, A> = pick()",
    "export const item: Tool<typeof a, typeof b>=pick()",
    "export const item: <T = Pair<A,B>, U = T>(x: T) => T extends U ? {v: U} : T = pick()",
    "export const item = make<Map<K,V>, [A,B]>(), another = left < right",
    "export const item = a < b, another = c > d",
    "export const item = a >= b, another = c <= d",
    "export const item = 1, another = (a,b) => a",
    "export const item = import('./lazy'), another = 2",
    "export const {item, key: another = make<A,B>(), nested: [{v}, ...tail], ...rest} = obj",
    "export const [item = choose(a,b), , { key: another }, ...rest] = seq",
])
@pytest.mark.parametrize("remove", [True, False])
def test_js_export_declaration_does_not_hide_a_neighbour(change, declaration, remove):
    api = declaration + ";\nexport const witness = 1"
    after = api.replace("witness =", "renamed =" if remove else "witness /* still here */ =")
    result = change({"api.ts": api, "app.ts": "import {witness} from './api'\n"}, {"api.ts": after})
    assert places(result) == ([("witness", ["app.ts:1"])] if remove else [])


@pytest.mark.parametrize(("decl", "names"), [
    ("const a = 1, b = 2", {"a", "b"}),
    ("let a: A<K,V>, b: B = use<C<D,E>,F>()", {"a", "b"}),
    ("var a = p < q, b = r > s, c = p < q", {"a", "b", "c"}),
    ("const a = <T=K, U=V>(x:T)=>x, b = 1", {"a", "b"}),
    ("const a = async <T=K, U=V>(x:T)=>x, b = 1", {"a", "b"}),
    ("const {a, b: c, d: {x, y: z = choose(1,2)}, ...rest} = source", {"a", "c", "x", "z", "rest"}),
    ("let [x, , [y = init<A,B>()], {p: z}, ...tail] = source", {"x", "y", "z", "tail"}),
    ("const {[choose(a,b)]: [x], 'literal': y, 42: z} = source, b = true", {"x", "y", "z", "b"}),
])
def test_js_exported_binding_positions(change, decl, names):
    api = "export " + decl
    app = "\n".join("import {" + n + "} from './api'" for n in sorted(names))
    result = change({"api.ts": api, "app.ts": app}, {"api.ts": "export {}"})
    assert places(result) == [(n, [f"app.ts:{i}"]) for i, n in enumerate(sorted(names), 1)]
    public, complete = code.js_interface(api)
    assert complete and set(public) == names


@pytest.mark.parametrize("suffix", ["tsx", "jsx", "js"])
@pytest.mark.parametrize("extra", [", y", ", y = 1"])
def test_markup_only_reports_real_calls(change, suffix, extra):
    callers = {
        "body": "function Component() {\n f(1); return <p>f(1)</p> }",
        "attr": 'const view = <p title="f(1)"\n onClick={() => f(1)}>f(1)</p>',
        "child": "const view = <><p>f(1)</p>\n <p>{f(1)}</p></>",
        "text": "const view = <p>f(1) doesn't balance ( [ // /* `\n f(1)</p>",
        "template": "const view = <p>{`f(1) ${`nested ${`f(1)`}`}`}</p>",
        "mixed": "const view = <p>f(1)</p>;\n if (a < b) f(1)",
        "multiline": 'const view = <p title="first line\n f(1)">{null}</p>',
    }
    api = "export function f(x) {}"
    files = {f"{name}.{suffix}": "import {f} from './api';\n" + text for name, text in callers.items()}
    result = change({"api.ts": api, **files}, {"api.ts": api.replace("(x)", "(x" + extra + ")")})
    expected = [f"{key}.{suffix}:3" for key in ("attr", "body", "child", "mixed")]
    assert places(result) == ([("f", expected)] if extra == ", y" else [])


def test_jsx_prose_cannot_supply_imports_or_shadow_a_real_binding(change):
    callers = {"view.tsx": "import {f} from './api'\nconst view = <p>f means f(1)</p>\nf(1)",
               "prose.tsx": "const view = <p>import {{f}} from './api'; f(1)</p>"}
    result = change({"api.ts": "export function f(x) {}", **callers}, {"api.ts": "export function f(x,y) {}"})
    assert places(result) == [("f", ["view.tsx:3"])]


def test_ts_angles_and_templates_next_to_a_real_call(change):
    files = {"a.tsx": "const id = <T,>(x:T) => x;\nconst v = <p>{id(`a${`b${1}`}`)}</p>;\nf(1)",
             "b.ts": "const s = <Value>n;\nif (a < b) f(1)"}
    result = change({"api.ts": "export function f(x) {}", **{p: "import {f} from './api';\n" + s
                                                             for p, s in files.items()}},
                    {"api.ts": "export function f(x,y) {}"})
    assert places(result) == [("f", ["a.tsx:4", "b.ts:3"])]


@pytest.mark.parametrize("replacement", [
    "export const a: Record<string, Pair<A,B>> = value, kept = 2",
    "export const a = n < m, kept: Wrap<K,V>= one > two",
    "export const a = ok ? <T=A,U=B>(x:T)=>x : other, kept = 2",
    "export const {renamed: [{target: kept = make<T,U>()}]} = value",
    "export let [ , {kept = check(x,y)}] = value",
    "export const [x = async < low, kept = high > limit] = data",
    r"export const {property: k\u0065pt} = value",
    "export let a = x < y, kept\nother() > limit",  # ASI before the unrelated comparison
    "export let a = x < y, kept\n+other() > limit",
])
def test_surviving_export_in_a_new_declarator_shape(change, replacement):
    result = change({"api.ts": "export const kept = 1", "app.ts": "import {kept} from './api'"},
                    {"api.ts": replacement})
    assert not result.breaks


@pytest.mark.parametrize("statement", [
    "export const a = 0\n!call(), fake = 1",
    "export let a\n(run()), fake = 1",
    "export let a: number\n(run()), fake = 1",
    "export const a = ok ? <T=A,fake=B>(v:T)=>v : other",
    "export const {key: alias = fake} = value",
])
def test_only_proven_bindings_can_be_reported_as_removed(change, statement):
    result = change({"api.ts": statement, "caller.ts": "import * as ns from './api'; use(ns.fake)"},
                    {"api.ts": "export {}"})
    assert not result.breaks


def test_argument_edit_to_second_declarator_with_generic_defaults(change):
    api = "export const a = 1, read = <T=Record<K,V>, U=T>(x:T) => x"
    result = change({"api.ts": api, "app.ts": "import {read} from './api';\nread(1)"},
                    {"api.ts": api.replace("(x:T)", "(x:T, y:U)")})
    assert places(result) == [("read", ["app.ts:2"])]


def test_jsx_recovery_is_local_and_declarations_are_not_calls(change):
    caller = """import { f } from './api'
type Methods = { f(x: number): void }
const first = <><tag>f(1)</stray>f(1)</tag><p>f(1)</p></>;
const second = <Box value = <p>f(1)</p> />;
const third = <Box<Map<Key, Item>> flag={() => f(1)} />
"""
    result = change({"api.ts": "export function f(x) {}", "page.tsx": caller},
                    {"api.ts": "export function f(x,y) {}"})
    assert places(result) == [("f", ["page.tsx:5"])]


def test_type_namespace_re_export_leaves_other_names_readable(change):
    api = "export type * as Types from './types';\nexport const old = 1"
    result = change({"api.ts": api, "types.ts": "export type T = string", "app.ts": "import {old} from './api'"},
                    {"api.ts": api.replace("old =", "fresh =")})
    assert places(result) == [("old", ["app.ts:1"])]


def test_minified_jsx_and_deep_bindings_stay_iterative():
    depth = 6000
    pattern = "[" * depth + "value" + "]" * depth
    view = "<p>" * depth + "f(1) {g(1)}" + "</p>" * depth
    source = f"export const {pattern} = xs, node = {view}, last = 2;"
    public, complete = code.js_interface(source, jsx=True)
    assert complete and set(public) == {"value", "node", "last"}


def test_templates_and_unbounded_jsx_prose_do_not_supply_calls(change):
    caller = """import {f} from './api'
const a = `outside ${ /* } */ `inner f(1)` }`
const b = `outside ${ /}/.test(`inner f(1)`) }`
const node = <p>{flag ? f(1) : null}</p>
const incomplete = <p>f(1)
"""
    result = change({"api.ts": "export function f(x) {}", "page.tsx": caller},
                    {"api.ts": "export function f(x,y) {}"})
    assert places(result) == [("f", ["page.tsx:4"])]


def test_js_property_and_local_function_in_different_callers(change):
    callers = {"a.tsx": "import {f} from './api';\nlet p = other.f;\nf(1); const view = <p/>;",
               "b.tsx": "import {f} from './api';\nfunction view(){ function f(x){} f(1); return <p/>; }"}
    result = change({"api.ts": "export function f(x) {}", **callers}, {"api.ts": "export function f(x,y) {}"})
    assert places(result) == [("f", ["a.tsx:3"])]


def test_js_keyword_properties_and_generic_function_expressions():
    public, complete = code.js_interface("export const a = obj.export, b = obj?.import,"
                                         " c = function<T=A,U=B>(x:T) {}, d = 1;")
    assert complete and set(public) == {"a", "b", "c", "d"}
    assert public["c"].params[0].name == "x"


def test_nested_template_substitutions_use_a_stack():
    depth = 6000
    template = "`value ${" * depth + "1" + "}`" * depth
    public, complete = code.js_interface(f"export const a = {template}, b = 1", jsx=True)
    assert complete and set(public) == {"a", "b"}


def test_tsx_interface_methods_do_not_supply_call_witnesses(change):
    caller = """import {f} from './api'
interface Reader<T> extends Parent<A,B> { f(value) }
type Another = { f(value: number) }
const markup = <p>f(1)</p>
"""
    result = change({"api.ts": "export function f(x) {}", "app.tsx": caller},
                    {"api.ts": "export function f(x,y) {}"})
    assert not result.breaks


@pytest.mark.parametrize("extra", [", required", ", optional = 1"])
def test_tsx_bounded_uncertainty_leaves_the_real_witness(change, extra):
    expressions = {
        "generic": "const id = <const T,>(x:T) => x; const el = <p>f(1)</p>;\nf(1)",
        "comparison": "const cmp = left\n < middle > right; const el = <p>f(1)</p>;\nf(1)",
        "recovery": "const el = <p>{(f(1)}f(1)</p>;\nf(1)",
        "text": "const el = <p>{(f(1)}f(1)</p>",
        "regex": "if (ok) /f(1)/.test(s); const el = <p>f(1)</p>",
        "method": "type R = Base & { f(x) }; const el = <p>f(1)</p>",
        "inline": "const use = (target: { f(x) }) => <p>f(1)</p>",
        "private": "class K { #f(x){} view(){ this.#f(1); return <p>f(1)</p> } }",
        "attribute": "const el = <p>f(1)</p>;\nf(1); const odd = <p prop='unfinished",
    }
    files = {f"{key}.tsx": "import {f} from './api';\n" + body for key, body in expressions.items()}
    result = change({"api.ts": "export function f(x) {}", **files},
                    {"api.ts": f"export function f(x{extra}) {{}}"})
    witnesses = ["attribute.tsx:3", "comparison.tsx:4", "generic.tsx:3", "recovery.tsx:3"]
    assert places(result) == ([("f", witnesses)] if extra == ", required" else [])


def test_es_property_named_module_does_not_open_the_export_list(change):
    api = "export const info = meta.module.url, value = cfg?.exports.current;\nexport const old = 1"
    result = change({"api.ts": api, "app.ts": "import {old} from './api'"},
                    {"api.ts": api.replace("old =", "fresh =")})
    assert places(result) == [("old", ["app.ts:1"])]


def test_export_of_an_adapted_function_has_unknown_arity(change):
    api = "export const a = 1, read = function(x) {}.bind(null, 0)"
    result = change({"api.ts": api, "caller.ts": "import {read} from './api'; read(1)"},
                    {"api.ts": api.replace("function(x)", "function(x, y)")})
    assert not result.breaks


def test_export_gains_a_quoted_namespace_alias(change):
    result = change({"api.ts": "export const read = 1", "other.ts": "export const a = 1",
                     "caller.ts": "import {read} from './api'"},
                    {"api.ts": 'export * as "read" from "./other"'})
    assert not result.breaks


def test_unicode_binding_and_js_whitespace_preserve_exports(change):
    api = "export const kept = 1, 𝒜item = 2"
    app = "import {kept, 𝒜item} from './api'"
    result = change({"api.ts": api, "app.ts": app}, {"api.ts": "export\u2003const {kept\xa0, 𝒜item} = data"})
    assert not result.breaks
    assert set(code.js_interface(api)[0]) == {"kept", "𝒜item"}


@pytest.mark.parametrize("extra", [", y", ", y = 1"])
def test_tsx_generic_default_can_resemble_an_attribute(change, extra):
    api = 'export const first = 0, f = <const T = {tag: "a"}>(x:T) => x, last = 1'
    result = change({"api.tsx": api, "app.tsx": "import {f} from './api';\nf(1)"},
                    {"api.tsx": api.replace("(x:T)", f"(x:T{extra})")})
    assert places(result) == ([("f", ["app.tsx:2"])] if extra == ", y" else [])


def test_unfinished_jsx_with_parenthesized_prose(change):
    callers = {
        "prose.tsx": "const page = <p>(f(1))",
        "control.tsx": "if (show) <p>(f(1))",
        "actual.tsx": "type Id = <T>(x:T) => T;\nf(1);\nconst page = <p>(f(1))",
        "nested.tsx": "type Box = { map: <T>(x: (t:T) => T) => T };\nf(1)",
        "attr.tsx": 'const page = <Box extendsInfo="title\n f(1)\n" />',
        "tag.tsx": 'const page = <const T="x">f(1)</const>',
        "const.tsx": "const id = <const T extends Foo = Foo>(x:T)=>x;\nf(1)",
    }
    files = {p: "import {f} from './api';\n" + s for p, s in callers.items()}
    result = change({"api.ts": "export function f(x) {}", **files}, {"api.ts": "export function f(x,y) {}"})
    assert places(result) == [("f", ["actual.tsx:3", "const.tsx:3", "nested.tsx:3"])]


@pytest.mark.parametrize("expression, reported", [
    ("if (true) /f(1)/.test('f1')", False),
    ("if (true) f(1)", True),
    ("const ratio = (1) / f(1) / 2", True),
])
def test_plain_ts_control_statement_regex_is_not_a_call(change, expression, reported):
    before = {"api.ts": "export function f(x:number) {}",
              "app.ts": "import {f} from './api';\n" + expression}
    result = change(before, {"api.ts": "export function f(x:number,y:number) {}"})
    assert places(result) == ([("f", ["app.ts:2"])] if reported else [])


@pytest.mark.parametrize("binding, reported", [("f", False), ("other", True)])
def test_match_capture_can_replace_an_imported_caller(change, binding, reported):
    before = {"api.py": "def f(x): pass",
              "app.py": f"from api import f\nmatch [lambda _: None]:\n case [{binding}]: f(1)"}
    result = change(before, {"api.py": "def f(x,y): pass"})
    assert places(result) == ([("f", ["app.py:3"])] if reported else [])


@pytest.mark.parametrize("condition", ["False", "True"])
@pytest.mark.parametrize("new_api", ["", None])
def test_dead_import_is_neither_a_break_nor_a_lost_file(change, condition, new_api):
    before = {"api.py": "def f(x): pass", "app.py": f"if {condition}:\n from api import f"}
    result = change(before, {"api.py": new_api})
    assert places(result) == ([("f", ["app.py:2"])] if condition == "True" and new_api == "" else [])
    assert result.lost == ([("api.py", ["app.py"])] if condition == "True" and new_api is None else [])


@pytest.mark.parametrize("owner, reported", [("Service", False), ("Other", True)])
def test_generated_module_assignments_invalidate_only_their_owners_methods(change, owner, reported):
    constants = "".join(f"X{i} = {i}\n" for i in range(2000))
    api = "class Service:\n def run(self, x): pass\n" + constants + f"{owner} = dict\n"
    result = change({"api.py": api, "app.py": "from api import Service\ns = Service()\ns.run(1)"},
                    {"api.py": api.replace("self, x", "self, x, y")})
    assert places(result) == ([("Service.run", ["app.py:3"])] if reported else [])


@pytest.mark.parametrize("lookup, key, reported", [
    ("globals()[key]", "'__all__'", False),
    ("globals().get('__all__')", "None", False),
    ("globals()['other']", "None", True),
    ("globals().get('other')", "None", True),
])
def test_star_exports_can_change_through_a_namespace_lookup(change, lookup, key, reported):
    helpers = f"__all__=[]\nother=[]\ndef f(x): return x\nkey={key}\n{lookup}.append('f')"
    result = change({"api.py": "def f(x): return x", "helpers.py": helpers,
                     "app.py": "from api import f\nf(1)"}, {"api.py": "from helpers import *"})
    assert places(result) == ([("f", ["app.py:1"])] if reported else [])


def test_warnings_about_the_users_python_stay_out_of_the_log(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                       check=True, capture_output=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    (tmp_path / "pattern.py").write_text('PATTERN = "\\d+"\nif PATTERN is "x":\n    pass\n')
    git("add", ".")
    git("commit", "-qm", "a warning in the user's file")
    run = subprocess.run([sys.executable, "-W", "always", "-m", "skilllayer", "review-packet", "--repo", str(tmp_path), "--base", "HEAD~1"],
                         capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")})
    assert "pattern.py" in run.stdout
    assert "SyntaxWarning" not in run.stderr
