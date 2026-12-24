import subprocess
import time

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
