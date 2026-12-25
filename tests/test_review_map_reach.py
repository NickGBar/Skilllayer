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
    assert "### Код, который тесты не импортируют" in ru and f"| `{path}` | +{len(body.splitlines())} / −0 | " in ru
    assert "### Code that tests do not import" in en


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
