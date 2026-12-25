"""Changed code files that no test imports, in places where the tests do import the neighbours."""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from . import _code_links as code
from ._js_test_integrity import Unreadable, tokenize
from .verify import is_test_path

if TYPE_CHECKING:
    from .review_map import Changed

MAX_ROWS = 8
MIN_NEIGHBOURS = 4  # with fewer other files the habit of a directory is a guess
_NOT_PRODUCT = re.compile(r"(?:^|/)(?:docs?|examples?|benchmarks?|experiments?|scripts?|tools|bin|migrations?|fixtures?|vendor|"
                          r"third_party|node_modules|dist|build)/|(?:^|/)(?:setup|conftest|manage|__main__)\.py$|\.config\.|"
                          r"\.d\.[mc]?ts$|\.pyi$|\.stories\.|(?:^|/)\.|(?:^|[/._-])tests?[._-][^/]*$|[._-]tests?\.\w+$")
_LANGUAGES = code.PY_SUFFIXES + code.JS_SUFFIXES  # elsewhere tests may sit inside the file itself


@dataclass
class Unreached:
    file: Changed
    directory: str
    reached: int  # other code files of the directory that tests import, directly or through other files
    total: int


def _reached(links: code.Links) -> set[str]:
    """Everything the tests import, over any number of files. Python also runs the packages above a module."""
    seen: set[str] = set()
    pending = [p for p in links.all if is_test_path(p) or p.endswith("conftest.py")]
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        pending += links.all.get(path, ())
        if path.endswith(".py"):
            pending += [init for parent in PurePosixPath(path).parents
                        if (init := str(parent / "__init__.py")) in links.all and init not in seen]
            package = path[:-3] + "/__init__.py"
            if package in links.all:  # x.py next to x/: the import may mean either
                pending.append(package)
    return seen


def _name(path: str) -> str:
    """The word by which others would mention the file."""
    pure = PurePosixPath(path)
    stem = pure.name.split(".")[0]
    return pure.parent.name if stem in {"index", "__init__", "main", "mod", "route", "page", "layout"} and pure.parent.name else stem


def _has_logic(path: str, text: str | None) -> bool:
    """False for constants, types, declarations and files that only pass names on."""
    if text is None:
        return False
    if path.endswith(".py"):
        tree = code.parse_python(text)
        return tree is not None and any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(not isinstance(s, ast.Pass) and not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
                    for s in node.body)
            for node in ast.walk(tree))
    try:
        toks = tokenize(text)
    except (Unreadable, RecursionError):
        return False
    return any(t.kind == "name" and t.text in {"return", "await", "throw", "yield"} and (not i or toks[i - 1].text != ".")
               for i, t in enumerate(toks))


def find(files: list[Changed], tree: code.Tree, links: code.Links) -> list[Unreached]:
    candidates = [f for f in files if f.kind == "code" and f.path.endswith(_LANGUAGES) and f.status != "D" and f.lines and not f.renamed_unchanged
                  and f.path in links.all and f.path not in links.unreadable and not _NOT_PRODUCT.search(f.path)]
    if not candidates:
        return []
    reached = _reached(links)
    if reached & links.unreadable:
        return []  # what these files import is unknown
    candidates = [f for f in candidates if f.path not in reached]
    if not candidates:
        return []

    product = [p for p in links.all if p.endswith(_LANGUAGES) and not is_test_path(p) and not _NOT_PRODUCT.search(p)]
    sides: dict[tuple[str, bool, bool], list[int]] = {}

    def key(directory, path: str) -> tuple[str, bool, bool]:
        # Components with markup are often left to other kinds of tests: they are only compared with each other.
        return str(directory), path.endswith(".py"), path.endswith((".tsx", ".jsx"))

    for path in product:
        for parent in PurePosixPath(path).parents:
            side = sides.setdefault(key(parent, path), [0, 0])
            side[0] += path in reached
            side[1] += 1

    rows = []
    for item in candidates:
        for parent in PurePosixPath(item.path).parents:
            hit, total = sides[key(parent, item.path)]
            if total - 1 >= MIN_NEIGHBOURS:  # the nearest directory with enough neighbours decides
                if 2 * hit > total - 1 and _has_logic(item.path, tree.text(item.path)):
                    rows.append(Unreached(item, "" if str(parent) == "." else str(parent), hit, total - 1))
                break
    if not rows:
        return []
    # A test that names the file may load it in a way that imports do not show: a string, a command, a plugin.
    names = {_name(row.file.path) for row in rows}
    word = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(sorted(map(re.escape, names))) + r")(?![A-Za-z0-9_])")
    mentioned: set[str] = set()
    for path in tree.blobs:
        test = is_test_path(path)
        if not test and path not in reached or mentioned >= names:
            continue
        if tree.blobs[path][1] > code.MAX_FILE_BYTES:
            continue
        text = tree.text(path) or ""
        for match in word.finditer(text):
            # In code reached by the tests only a quoted name counts: "pkg.name", "./name".
            around = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
            if test or around.count('"') % 2 or around.count("'") % 2 or around.count("`") % 2:
                mentioned.add(match.group(1))
    rows = [row for row in rows if _name(row.file.path) not in mentioned]
    return sorted(rows, key=lambda row: (-row.file.lines, row.file.path))


_RU = {
    "title": "### Код, который тесты не импортируют",
    "note": "Ни один тест не импортирует эти файлы, даже через другие файлы, хотя соседние файлы тесты импортируют. Запуск "
            "программы командой или по сети здесь не виден.",
    "columns": "| Файл | Строк (+/−) | Соседние файлы, до которых доходят тесты |",
    "side": "{hit} из {total} в `{directory}`", "root": "корень", "more": "…и ещё {n}.",
}
_EN = {
    "title": "### Code that tests do not import",
    "note": "No test imports these files, not even through other files, although tests do import their neighbours. Running "
            "the program as a command or over the network is not visible here.",
    "columns": "| File | Lines (+/−) | Neighbouring files that tests reach |",
    "side": "{hit} of {total} in `{directory}`", "root": "root", "more": "…and {n} more.",
}


def render(rows: list[Unreached], lang: str) -> list[str]:
    from .review_map import _safe

    if not rows:
        return []
    text = _RU if lang == "ru" else _EN
    lines = ["", text["title"], "", text["note"], "", text["columns"], "|---|---:|---|"]
    lines += [f"| `{_safe(row.file.path)}` | +{row.file.added} / −{row.file.removed} | "
              + text["side"].format(hit=row.reached, total=row.total, directory=_safe(row.directory) or text["root"]) + " |"
              for row in rows[:MAX_ROWS]]
    return lines + (["", text["more"].format(n=len(rows) - MAX_ROWS)] if len(rows) > MAX_ROWS else [])
