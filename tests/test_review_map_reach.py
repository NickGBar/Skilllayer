"""Changed code that no test imports: the block speaks only where the tests do import the neighbours."""
import subprocess

import pytest

from skilllayer import _js_test_integrity as js
from skilllayer import review_map

LOGIC = "def run(x):\n    return x + 1\n"
JS = "export function run(x: number) {\n  return x + 1\n}\n"
# Five modules; the tests import four of them.
PY = {"app/__init__.py": "", **{f"app/{n}.py": LOGIC for n in ("alpha", "beta", "gamma", "delta")},
      "tests/test_app.py": "from app import alpha, beta\nfrom app.gamma import run\nimport app.delta\n"}
TS = {**{f"src/{n}.ts": JS for n in ("alpha", "beta", "gamma", "delta")},
      "tests/app.test.ts": "".join(f"import {{ run as {n} }} from '../src/{n}'\n" for n in ("alpha", "beta", "gamma", "delta"))}


@pytest.fixture
def change(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    def tree(files):
        for name, body in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        git("add", "-A")
        return git("write-tree")

    def build(before, after):
        git("init", "-q")
        old = tree(before)
        return review_map.build(tmp_path, old, tree(after))
    return build


def paths(result):
    return [row.file.path for row in result.unreached]


@pytest.mark.parametrize("before, path, body", [(PY, "app/orphan.py", LOGIC), (TS, "src/orphan.ts", JS)])
def test_a_changed_file_that_no_test_imports_is_named_with_its_neighbours(change, before, path, body):
    result = change(before, {path: body})
    assert paths(result) == [path]
    row = result.unreached[0]
    assert (row.reached, row.directory) == (4 + (path == "app/orphan.py"), path.split("/")[0])
    ru, en = ("\n".join(review_map.render(result, lang)) for lang in ("ru", "en"))
    assert "### Файлы без найденного пути импорта из тестов" in ru and f"| `{path}` | +{len(body.splitlines())} / −0 | " in ru
    assert "### Files without a detected import path from tests" in en


def test_an_edit_of_an_old_file_counts_and_a_deletion_does_not(change):
    result = change({**PY, "app/orphan.py": LOGIC}, {"app/orphan.py": LOGIC + "\n" + LOGIC.replace("run", "walk")})
    assert paths(result) == ["app/orphan.py"]


@pytest.mark.parametrize("extra", [
    {"tests/test_more.py": "import app.orphan\n"},
    {"tests/test_more.py": "def test():\n    from app import orphan\n"},
    {"app/alpha.py": "from . import orphan\n" + LOGIC},                     # through another file
    {"app/__init__.py": "from .orphan import run\n"},                       # through the package
    {"tests/conftest.py": "from app.orphan import run\n"},
    {"app/alpha.py": "import importlib\nM = importlib.import_module('app.orphan')\n" + LOGIC},
    {"app/alpha.py": "PLUGINS = ['orphan']\n" + LOGIC},
    {"tests/test_cli.py": "import subprocess\n\ndef test():\n    subprocess.run(['python', '-m', 'app.orphan'])\n"},
    {"tests/test_cli.py": "# covers orphan through the command line\n"},
    {"tests/data/case.ini": "[mypy]\nplugins = app.orphan\n"},
])
def test_silent_when_a_test_may_get_to_the_file(change, extra):
    assert paths(change(PY, {"app/orphan.py": LOGIC, **extra})) == []


@pytest.mark.parametrize("path, body", [
    ("app/orphan.py", "LIMIT = 3\n"),
    ("app/orphan.py", "class Base:\n    def run(self):\n        \"\"\"To be written.\"\"\"\n"),
    ("app/orphan.py", "def broken(:\n"),
    ("app/orphan.pyi", LOGIC),
    ("app/run_tests.py", LOGIC),
    ("scripts/orphan.py", LOGIC),
    ("app/migrations/orphan.py", LOGIC),
    ("setup.py", LOGIC),
])
def test_silent_about_files_without_logic_or_outside_the_product(change, path, body):
    assert paths(change(PY, {path: body})) == []


@pytest.mark.parametrize("body", [
    "export type Id = (x: number) => string\nexport interface Row { id: Id }\n",
    "export * from './alpha'\nexport { run } from './beta'\n",
    "export const LIMIT = 3\n",
])
def test_silent_about_types_and_barrels(change, body):
    assert paths(change(TS, {"src/orphan.ts": body})) == []


def test_silent_where_tests_do_not_import_the_neighbours(change):
    few = {**PY, "tests/test_app.py": "import app.alpha\n"}
    assert paths(change(few, {"app/orphan.py": LOGIC})) == []


def test_silent_without_tests_or_with_too_few_neighbours(change):
    assert paths(change({k: v for k, v in PY.items() if k != "tests/test_app.py"}, {"app/orphan.py": LOGIC})) == []


def test_components_are_compared_with_components(change):
    page = "export function Page() {\n  return <p>50 m²</p>\n}\n"
    assert paths(change(TS, {"src/orphan.tsx": page})) == []


def test_an_unread_file_on_the_way_keeps_the_block_silent(change):
    assert paths(change({**PY, "app/alpha.py": "def broken(:\n"}, {"app/orphan.py": LOGIC})) == []


def test_rows_are_capped_and_file_names_are_escaped(change):
    result = change(PY, {**{f"app/one`|{n}.py": LOGIC * (n + 1) for n in range(3)}})
    assert paths(result) == ["app/one`|2.py", "app/one`|1.py", "app/one`|0.py"]
    text = "\n".join(review_map.render(result, "en"))
    assert "`app/one'¦2.py`" in text
    result.unreached *= 4
    assert "…and 4 more." in "\n".join(review_map.render(result, "en"))


@pytest.mark.parametrize("text", ["const odd = ²;", "const size = <p>100 m²</p>", "x = 5²", "const y = ٣"])
def test_a_character_that_only_looks_like_a_digit_does_not_stop_the_reader(text):
    assert js.tokenize(text)


@pytest.mark.parametrize("prefix", [
    'NAME = """\napp.orphan\n""".strip()\n',
    'NAME = "app.or" "phan"\n',
])
def test_import_by_a_quoted_name_in_reached_code(change, prefix):
    loader = prefix + "from importlib import import_module\nloaded = import_module(NAME)\n"
    assert not paths(change(PY, {"app/orphan.py": LOGIC, "app/alpha.py": loader}))


def test_reach_copy_describes_the_static_search_in_both_languages(change):
    result = change(PY, {"app/orphan.py": LOGIC})
    for lang, claim in [("en", "No test imports"), ("ru", "Ни один тест не импортирует")]:
        assert claim not in "\n".join(review_map.render(result, lang))


def test_one_megabyte_line_with_repeated_names_is_scanned_once(change):
    import time

    # One identifier repeated in a comment must not hide the candidate.
    text = "#" + (" orphan" * 142_857)
    start = time.monotonic()
    assert paths(change({**PY, "app/alpha.py": text}, {"app/orphan.py": LOGIC})) == ["app/orphan.py"]
    assert time.monotonic() - start < 10


def test_decoded_string_in_a_test_can_import_the_candidate(change):
    extra = {"tests/test_more.py": 'from importlib import import_module\nx = import_module("app.or" "phan")\n'}
    assert not paths(change(PY, {"app/orphan.py": LOGIC, **extra}))


def test_conftest_suffix_on_product_code_does_not_create_a_test_root(change):
    files = dict(PY)
    files["app/notconftest.py"] = files.pop("tests/test_app.py")
    assert not paths(change(files, {"app/orphan.py": LOGIC}))


def test_hostile_filename_stays_in_one_code_span_in_both_languages(change):
    path = "app/x`|\n### injected [link](x)\u202ey.py"
    result = change(PY, {path: LOGIC})
    for lang in ("en", "ru"):
        rows = [line for line in review_map.render(result, lang) if "injected" in line]
        assert len(rows) == 2  # size-ranked row and import-reach row
        for row in rows:
            assert "`app/x'¦�### injected [link](x)�y.py`" in row
            assert len(row.splitlines()) == 1


def test_short_filename_does_not_mask_a_longer_quoted_name(change):
    result = change(TS, {"src/foo.ts": JS, "src/foo-bar.ts": JS,
                         "src/alpha.ts": "export const lazy = () => import(`./foo-bar`)\n"})
    assert "src/foo-bar.ts" not in paths(result)


@pytest.mark.parametrize("loader, found", [
    ("def get(n):\n    return import_module(f'app.back._{n}')\n", False),
    ("def get(n):\n    return import_module('app.back._' + n)\n", False),
    ("def get(n):\n    return import_module('app.back._%s' % n)\n", False),
    ("def get(n):\n    return import_module('app.back._{}'.format(n))\n", False),
    ("def get(n):\n    name = f'app.back._{n}'\n    return import_module(name)\n", False),
    ("def get(n):\n    return import_module('.back._' + n, __package__)\n", False),
    ("def get(n):\n    return import_module(f'app.other.{n}')\n", True),
    ("def get(n):\n    return f'file.{n}'\n", True),
    ("def get(n):\n    return 'x.' + n\n", True),
])
def test_a_module_name_completed_at_run_time(change, loader, found):
    result = change(PY, {"app/back/_orphan.py": LOGIC, "app/alpha.py": "from importlib import import_module\n" + loader})
    assert paths(result) == (["app/back/_orphan.py"] if found else [])


@pytest.mark.parametrize("start, found", [("./views/", False), ("./other/", True)])
def test_a_script_path_completed_at_run_time(change, start, found):
    loader = "export const open = (n: string) => import(`" + start + "${n}.ts`)\n"
    assert paths(change(TS, {"src/views/orphan.ts": JS, "src/alpha.ts": loader})) == (["src/views/orphan.ts"] if found else [])


def test_a_module_used_as_an_attribute_of_its_package_is_reached(change):
    used = "import app\n\n\ndef test_it():\n    assert app.orphan.run(1) == 2\n"
    assert not paths(change(PY, {"app/orphan.py": LOGIC, "app/__init__.py": "import app.alpha\n", "tests/test_more.py": used}))
