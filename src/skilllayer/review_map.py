"""Map of a change set for its reviewer: what it consists of, where to start, what it reaches.

Everything here is counted from git: sizes per kind of file, public functions whose calls outside
the change no longer fit, imports the change leaves without a target, new links and import cycles
between parts of the code. It is not a risk score and never says that something may be left unread.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import _code_links as code
from .verify import is_test_path

KINDS = ("code", "tests", "config", "docs", "data", "generated")
MAX_ROWS = 10
MAX_NAMED = 4

_LOCKS = {"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb",
          "poetry.lock", "uv.lock", "pdm.lock", "pipfile.lock", "cargo.lock", "go.sum", "composer.lock", "gemfile.lock"}
# Names that generators give their output. Only the name counts, never a "generated" line inside the file.
_GENERATED = (".min.js", ".min.css", ".map", ".snap", ".pb.go", ".pb.gw.go", ".pulsar.go", "_pb2.py", "_pb2.pyi",
              "_pb2_grpc.py", ".pb.ts", ".pb.js", ".pb.cc", ".pb.h", ".g.dart", ".freezed.dart", ".designer.cs")
_CODE = {".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte", ".go", ".rs",
         ".java", ".kt", ".kts", ".scala", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift", ".m", ".rb", ".php",
         ".sh", ".bash", ".zsh", ".ps1", ".sql", ".lua", ".ex", ".exs", ".erl", ".clj", ".dart", ".r", ".jl",
         ".css", ".scss", ".sass", ".less", ".html", ".htm", ".proto", ".graphql", ".sol", ".zig", ".pl", ".scm"}
_DOCS = {".md", ".mdx", ".rst", ".txt", ".adoc"}
_CONFIG = {".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".env", ".tf", ".hcl", ".gradle", ".properties"}
_CONFIG_NAMES = re.compile(r"^(dockerfile.*|makefile|justfile|procfile|package\.json|tsconfig.*\.json|jsconfig\.json|"
                           r"requirements.*\.txt|setup\.py|codeowners|\.[^/]+)$")


@dataclass
class Changed:
    path: str
    old_path: str
    added: int | None  # None: binary
    removed: int | None
    status: str  # A, M, D, R
    kind: str = "code"

    @property
    def lines(self) -> int:
        return (self.added or 0) + (self.removed or 0)


@dataclass
class Break:
    path: str
    name: str
    old: str
    new: str | None  # None: removed
    places: list[str]  # "file:line" outside the change where the old use no longer fits


@dataclass
class ReviewMap:
    files: list[Changed]
    order: list[tuple[Changed, int, list[str], int]] = field(default_factory=list)  # file, users, changed tests, breaks
    breaks: list[Break] = field(default_factory=list)
    lost: list[tuple[str, list[str]]] = field(default_factory=list)  # deleted or moved file, files that still import it
    cycles: list[tuple[list[str], int, bool]] = field(default_factory=list)  # shortest route, files in the knot, at load
    new_links: list[tuple[str, str, str, str, bool]] = field(default_factory=list)  # dirs, an example, first of its kind
    unreadable: list[str] = field(default_factory=list)
    links_note: str = ""  # why the code links were not computed: "", "too_large", "failed", "no_source"
    other_code: int = 0  # changed code files in languages whose links are not read


def kind_of(path: str) -> str:
    pure = PurePosixPath(path)
    name, suffix = pure.name.lower(), pure.suffix.lower()
    if name in _LOCKS or name.endswith(_GENERATED):
        return "generated"
    if is_test_path(path):
        return "tests"
    if _CONFIG_NAMES.match(name) or path.startswith((".github/", ".gitlab/", ".circleci/")):
        return "config"
    for suffixes, kind in ((_CODE, "code"), (_DOCS, "docs"), (_CONFIG, "config")):
        if suffix in suffixes:
            return kind
    return "data" if suffix else "code"


def changed_files(repo: Path, base: str, head: str) -> list[Changed]:
    def diff(option: str) -> list[str]:
        out = subprocess.run(["git", "-C", str(repo), "diff", option, "-z", "-M", "--no-ext-diff", "--no-textconv", base, head],
                             capture_output=True, check=True, timeout=300).stdout
        return out.decode("utf-8", "surrogateescape").split("\0")[:-1]

    status, parts, i = {}, diff("--name-status"), 0
    while i < len(parts):
        letter = parts[i][0]
        i += 2 if letter in "RC" else 1
        status[parts[i]] = letter
        i += 1
    files, parts, i = [], diff("--numstat"), 0
    while i < len(parts):
        added, removed, path = parts[i].split("\t", 2)
        old, i = path, i + 1
        if not path:
            old, path, i = parts[i], parts[i + 1], i + 2
        files.append(Changed(path, old, None if added == "-" else int(added), None if removed == "-" else int(removed),
                             status.get(path, "M"), kind_of(path)))
    return files


def _directory(path: str) -> str:
    parent = str(PurePosixPath(path).parent)
    return "" if parent == "." else parent


def _path_back(start: str, goal: str, links: dict[str, set[str]]) -> list[str] | None:
    """Shortest import path start -> ... -> goal."""
    previous, edge = {start: ""}, [start]
    while edge:
        following = []
        for node in edge:
            if node == goal:
                route = [node]
                while previous[route[-1]]:
                    route.append(previous[route[-1]])
                return route[::-1]
            for target in sorted(links.get(node, ())):
                if target not in previous:
                    previous[target] = node
                    following.append(target)
        edge = following
    return None


def _knots(links: dict[str, set[str]]) -> dict[str, int]:
    """File -> number of its import knot (strongly connected component); files outside knots are left out."""
    order, seen = [], set()
    for start in links:
        stack = [(start, iter(links.get(start, ())))] if start not in seen else []
        seen.add(start)
        while stack:
            node, rest = stack[-1]
            for target in rest:
                if target not in seen:
                    seen.add(target)
                    stack.append((target, iter(links.get(target, ()))))
                    break
            else:
                order.append(node)
                stack.pop()
    back: dict[str, list[str]] = {}
    for source, targets in links.items():
        for target in targets:
            back.setdefault(target, []).append(source)
    knots: dict[str, int] = {}
    placed: set[str] = set()
    for number, start in enumerate(reversed(order)):
        if start in placed:
            continue
        placed.add(start)
        group, edge = [start], [start]
        while edge:
            for source in back.get(edge.pop(), ()):
                if source not in placed:
                    placed.add(source)
                    group.append(source)
                    edge.append(source)
        if len(group) > 1:
            knots.update(dict.fromkeys(group, number))
    return knots


def _compare_links(result: ReviewMap, before: code.Links, after: code.Links, renamed: dict[str, str]) -> None:
    def edges(links: dict[str, set[str]], names: dict[str, str]) -> set[tuple[str, str]]:
        return {(names.get(a, a), names.get(b, b)) for a, targets in links.items() for b in targets}

    old_edges = edges(before.runtime, renamed)
    fresh = sorted((a, b) for a, b in edges(after.runtime, {}) - old_edges if not is_test_path(a) and not is_test_path(b))
    old_graph: dict[str, set[str]] = {}
    for a, b in old_edges:
        old_graph.setdefault(a, set()).add(b)
    old_knots, knots = _knots(old_graph), _knots(after.runtime)
    groups: dict[int, list[tuple[str, str]]] = {}
    for a, b in fresh:
        same = a in knots and knots[a] == knots.get(b)
        if same and not (a in old_knots and old_knots[a] == old_knots.get(b)):  # the two were not in one knot before
            groups.setdefault(knots[a], []).append((a, b))
    for number, pairs in groups.items():
        size = sum(k == number for k in knots.values())
        best = None
        for links, at_load in ((after.load, True), (after.runtime, False)):
            routes = [[a, *route] for a, b in pairs if b in links.get(a, ()) and (route := _path_back(b, a, links))]
            if routes:
                best = (min(routes, key=lambda r: (len(r), r)), size, at_load)
                break
        if best:
            result.cycles.append(best)
    result.cycles.sort(key=lambda c: (not c[2], len(c[0]), c[0]))

    known = {_directory(renamed.get(p, p)) for p in before.runtime}
    old_dirs = {(_directory(a), _directory(b)) for a, b in old_edges}
    old_tops = {(a.split("/")[0], b.split("/")[0]) for a, b in old_edges}
    pairs = set()
    for a, b in fresh:
        pair = (_directory(a), _directory(b))
        # A link from or to a new directory is expected; between two old ones it is a new dependency.
        if pair[0] != pair[1] and pair not in old_dirs and pair not in pairs and set(pair) <= known:
            pairs.add(pair)
            tops = (a.split("/")[0], b.split("/")[0])
            result.new_links.append((*pair, a, b, tops[0] != tops[1] and tops not in old_tops))

    def distance(link) -> tuple:
        a, b = PurePosixPath(link[0]).parts, PurePosixPath(link[1]).parts
        shared = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        return not link[4], shared, link[1], link[0]
    result.new_links.sort(key=distance)


def _lost_imports(result: ReviewMap, before: code.Links, after: code.Links, head: code.Tree) -> None:
    """Files outside the change that import a deleted or moved file and now get nothing in its place."""
    touched = {f.path for f in result.files}
    users = before.importers()
    for item in result.files:
        if item.status not in "DR" or item.old_path in head or not code.is_source(item.old_path):
            continue
        # The importing file did not change, so an import that lost its target leaves it with fewer links.
        lost = sorted(u for u in users.get(item.old_path, ()) if u in head and u not in touched
                      and len(after.all.get(u, ())) < len(before.all.get(u, ())))
        if lost:
            result.lost.append((item.old_path, lost))


def _interfaces(result: ReviewMap, base: code.Tree, head: code.Tree, uses: code.Uses, importers) -> None:
    touched = {f.path for f in result.files}
    for item in result.files:
        if item.kind not in {"code", "tests"} or item.status in "AD" or not code.is_source(item.old_path):
            continue
        python = item.old_path.endswith(code.PY_SUFFIXES)
        old = code.interface(item.old_path, base.text(item.old_path) or "")
        new = code.interface(item.path, head.text(item.path) or "")
        if old is None or new is None:
            result.unreadable.append(item.path)
            continue
        for name, shape in old[0].items():
            owner, _, member = name.rpartition(".")
            now = new[0].get(name)
            if now is None and (owner or not new[1]):
                continue  # a method may be inherited now; an open list of names proves nothing
            if now is not None and code.still_callable(shape, now, python):
                continue
            method = member if owner and member != "__init__" else None
            offers = uses.offered(item.path, owner or name, importers)
            places = []
            for path in sorted({p for target, _ in offers for p in importers.get(target, ())} - touched):
                misfit = [u.line for u in uses.find(path, offers, method) if now is None or not code.fits(u, now, python)]
                places += [f"{path}:{min(misfit)}"] if misfit else []
            if places:
                star = "*" if python else "..."
                result.breaks.append(Break(item.path, name, shape.show(name, star), now and now.show(name, star), places))
    result.breaks.sort(key=lambda b: (-len(b.places), b.path, b.name))


def build(repo: Path, base: str, head: str) -> ReviewMap:
    result = ReviewMap(changed_files(repo, base, head))
    sources = [f for f in result.files if f.kind == "code"]
    result.other_code = sum(not code.is_source(f.path) for f in sources)
    importers: dict[str, set[str]] = {}
    if any(code.is_source(f.path) for f in result.files):
        try:
            old_tree, new_tree = code.Tree(repo, base), code.Tree(repo, head)
            new_tree.share(old_tree)
            resolver = code.Resolver(new_tree)
            before, after = code.read_links(old_tree), code.read_links(new_tree, resolver=resolver)
            importers = after.importers()
            _lost_imports(result, before, after, new_tree)
            _compare_links(result, before, after, {f.old_path: f.path for f in result.files if f.status == "R"})
            _interfaces(result, old_tree, new_tree, code.Uses(new_tree, resolver), importers)
        except code.TooLarge:
            result.links_note = "too_large"
        except (subprocess.SubprocessError, OSError, ValueError, RecursionError):
            result.links_note = "failed"
    else:
        result.links_note = "no_source"
    tests = {f.path for f in result.files if is_test_path(f.path)}
    broken = {path: 1 for path, _ in result.lost}
    for item in result.breaks:
        broken[item.path] = broken.get(item.path, 0) + 1
    for item in sources:
        if item.status == "R" and not item.lines:
            continue
        used_by = importers.get(item.path, set())
        users = {u for u in used_by if not is_test_path(u)}
        result.order.append((item, len(users), sorted(used_by & tests), broken.get(item.path, 0)))
    result.order.sort(key=lambda row: (-min(row[3], 1), -(row[0].lines * (1 + row[1])), row[0].path))
    return result


# --------------------------------------------------------------------------- text

_RU = {
    "title": "## Карта изменения",
    "note": "Посчитано по git и импортам, без ИИ. Это не оценка риска: карта помогает выбрать, с чего начать.",
    "head": ("Что", "Файлов", "Строк (+/−)"),
    "kinds": {"code": "Код", "tests": "Тесты", "config": "Настройки и CI", "docs": "Документы",
              "data": "Данные и прочее", "generated": "Lock-файлы, снимки, сгенерированное (по имени файла)"},
    "moved": "Перемещено без правок: {n}.",
    "order": "### С чего начать",
    "order_note": "Сначала файлы, после правки которых остались забытые места, затем самые большие и самые используемые.",
    "deleted": "удалён", "new": "новый", "columns": ("Файл", "Строк (+/−)", "Импортируют файлов", "Его тесты в изменении"),
    "forgot": "есть забытые места", "unknown": "—",
    "more": "…и ещё {n}.",
    "breaks_title": "### Забытые места",
    "breaks_note": "Эти файлы не входят в изменение, но пользуются тем, что в нём изменилось, по-старому.",
    "gone": "удалено", "was": "было", "now": "стало", "places": "по-старому: {files}",
    "lost": "файла больше нет по этому пути, его ещё импортируют: {files}",
    "links_title": "### Новые связи в коде",
    "cycle": "Новый цикл импортов: {route}", "knot": " (всего в клубке файлов: {n})", "lazy": ", замыкается импортом внутри функции",
    "link": "{a} теперь зависит от `{b}` ({x} → {y})", "first": ", первая такая связь между `{a}` и `{b}`",
    "many": "`{a}` (каталогов: {n})", "root": "корень",
    "none": "В коде на Python, JavaScript и TypeScript забытых мест, новых циклов и новых связей между каталогами не найдено.",
    "limits": {"too_large": "Связи в коде не считались: проект слишком большой.",
               "failed": "Связи в коде посчитать не удалось.",
               "no_source": "Связи в коде не считались: в изменении нет файлов Python, JavaScript или TypeScript."},
    "other": "Файлов кода на других языках: {n}. Для них связи не считаются.",
    "unreadable": "Не удалось разобрать: {files}.",
}

_EN = {
    "title": "## Map of the change",
    "note": "Counted from git and imports, no AI. It is not a risk score: the map helps you choose where to start.",
    "head": ("What", "Files", "Lines (+/−)"),
    "kinds": {"code": "Code", "tests": "Tests", "config": "Settings and CI", "docs": "Documents",
              "data": "Data and other", "generated": "Lock files, snapshots, generated code (by file name)"},
    "moved": "Moved without edits: {n}.",
    "order": "### Where to start",
    "order_note": "First the files whose edits left something behind, then the largest and most used ones.",
    "deleted": "deleted", "new": "new", "columns": ("File", "Lines (+/−)", "Files that import it", "Its tests in this change"),
    "forgot": "left places behind", "unknown": "—",
    "more": "…and {n} more.",
    "breaks_title": "### Places left behind",
    "breaks_note": "These files are not part of the change but still use, the old way, something it changed.",
    "gone": "removed", "was": "was", "now": "now", "places": "still the old way: {files}",
    "lost": "the file is no longer at this path and is still imported by: {files}",
    "links_title": "### New links in the code",
    "cycle": "New import cycle: {route}", "knot": " (files in the knot: {n})", "lazy": ", closed by an import inside a function",
    "link": "{a} now depends on `{b}` ({x} → {y})", "first": ", the first such link between `{a}` and `{b}`",
    "many": "`{a}` ({n} directories)", "root": "root",
    "none": "In the Python, JavaScript and TypeScript code, no places left behind, new cycles or new links between directories were found.",
    "limits": {"too_large": "Code links were not computed: the project is too large.",
               "failed": "Code links could not be computed.",
               "no_source": "Code links were not computed: the change has no Python, JavaScript or TypeScript files."},
    "other": "Code files in other languages: {n}. Their links are not computed.",
    "unreadable": "Could not be parsed: {files}.",
}


def _safe(text: str, limit: int = 160) -> str:
    """Text from the repository inside a Markdown code span, on one line."""
    text = "".join(c if c.isprintable() else "�" for c in text).replace("`", "'").replace("|", "¦")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _files(paths, more: str) -> str:
    shown = ", ".join(f"`{_safe(p)}`" for p in paths[:MAX_NAMED])
    return shown + (" " + more.format(n=len(paths) - MAX_NAMED) if len(paths) > MAX_NAMED else "")


def _link_rows(links, text) -> list[str]:
    """One row per link; three or more sibling directories that got the same dependency share a row."""
    groups: dict[tuple[str, str], list] = {}
    for link in links:
        groups.setdefault((str(PurePosixPath(link[0]).parent), link[1]), []).append(link)
    rows, done = [], set()
    for link in links:
        a, b, x, y, first = link
        key = (str(PurePosixPath(a).parent), b)
        if key in done:
            continue
        name = f"`{_safe(a) or text['root']}`"
        if len(groups[key]) > 2 and key[0] != ".":
            done.add(key)
            name = text["many"].format(a=_safe(key[0]) + "/*", n=len(groups[key]))
        row = "- " + text["link"].format(a=name, b=_safe(b) or text["root"], x=_safe(PurePosixPath(x).name), y=_safe(PurePosixPath(y).name))
        rows.append(row + (text["first"].format(a=_safe(x.split("/")[0]), b=_safe(y.split("/")[0])) if first else ""))
    return rows


def render(result: ReviewMap, lang: str = "ru") -> list[str]:
    text = _RU if lang == "ru" else _EN
    lines = [text["title"], "", text["note"], "",
             "| {} | {} | {} |".format(*text["head"]), "|---|---:|---:|"]
    for kind in KINDS:
        group = [f for f in result.files if f.kind == kind]
        if group:
            lines.append(f"| {text['kinds'][kind]} | {len(group)} | "
                         f"+{sum(f.added or 0 for f in group)} / −{sum(f.removed or 0 for f in group)} |")
    moved = sum(f.status == "R" and not f.lines for f in result.files)
    if moved:
        lines += ["", text["moved"].format(n=moved)]

    def capped(rows: list[str]) -> list[str]:
        return rows[:MAX_ROWS] + ([text["more"].format(n=len(rows) - MAX_ROWS)] if len(rows) > MAX_ROWS else [])

    linked = not result.links_note
    if result.order:
        rows = []
        for item, users, tests, breaks in result.order[:MAX_ROWS]:
            facts = [text["deleted"]] if item.status == "D" else [text["new"]] if item.status == "A" else []
            facts += [text["forgot"]] if breaks else []
            known = linked and code.is_source(item.path)
            rows.append(f"| `{_safe(item.path)}`{' (' + ', '.join(facts) + ')' if facts else ''} "
                        f"| +{item.added or 0} / −{item.removed or 0} "
                        f"| {users if known else text['unknown']} "
                        f"| {len(tests) if known and item.status != 'D' else text['unknown']} |")
        lines += ["", text["order"], "", text["order_note"], "",
                  "| {} | {} | {} | {} |".format(*text["columns"]), "|---|---:|---:|---:|", *rows]
        if len(result.order) > MAX_ROWS:
            lines += ["", text["more"].format(n=len(result.order) - MAX_ROWS)]
    if result.breaks or result.lost:
        rows = [f"- `{_safe(path)}`: {text['lost'].format(files=_files(users, text['more']))}" for path, users in result.lost]
        for item in result.breaks:
            what = (f"{text['gone']} `{_safe(item.old)}`" if item.new is None
                    else f"{text['was']} `{_safe(item.old)}`, {text['now']} `{_safe(item.new)}`")
            rows.append(f"- `{_safe(item.path)}`: {what}; {text['places'].format(files=_files(item.places, text['more']))}")
        lines += ["", text["breaks_title"], "", text["breaks_note"], "", *capped(rows)]
    if result.cycles or result.new_links:
        rows = []
        for route, size, at_load in result.cycles:
            row = "- " + text["cycle"].format(route=" → ".join(f"`{_safe(p)}`" for p in route))
            rows.append(row + ("" if at_load else text["lazy"]) + (text["knot"].format(n=size) if size > len(route) - 1 else ""))
        rows += _link_rows(result.new_links, text)
        lines += ["", text["links_title"], "", *capped(rows)]
    if linked and not (result.breaks or result.lost or result.cycles or result.new_links):
        lines += ["", text["none"]]
    if result.links_note:
        lines += ["", text["limits"][result.links_note]]
    elif result.other_code:
        lines += ["", text["other"].format(n=result.other_code)]
    if result.unreadable:
        lines += ["", text["unreadable"].format(files=_files(result.unreadable, text["more"]))]
    return lines
