"""Reading groups supported by direct imports between changed files."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from heapq import nlargest
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ._code_links import Links, TooLarge, is_source

if TYPE_CHECKING:
    from .review_map import Changed

MIN_LINKED_LINES = 500
MIN_CODE_LINES = 80
MIN_CUT_SHARE = 10  # percent: setting a file aside is worth it only when a real piece comes off
MAX_PARTS = 6
MAX_TARGETS = 200_000


@dataclass
class Parts:
    groups: list[list[Changed]]
    shared: str | None
    excluded: Counter[str]
    folded_groups: int
    folded_files: int


def _components(graph: dict[str, set[str]], skip: str | None = None) -> list[list[str]]:
    seen = {skip}
    groups = []
    for start in graph:
        if start in seen:
            continue
        seen.add(start)
        group = [start]
        for path in group:
            for target in graph[path]:
                if target not in seen:
                    seen.add(target)
                    group.append(target)
        groups.append(group)
    return groups


def _least(total: int) -> int:
    return max(MIN_CODE_LINES, (total * MIN_CUT_SHARE + 99) // 100)


def _separator(group: list[str], graph: dict[str, set[str]], weight: dict[str, int]) -> str | None:
    """Score all one-file cuts in one DFS. Weight is changed code lines."""
    total = sum(weight[p] for p in group)
    least = _least(total)
    root = group[0]
    order = {root: 0}
    low = order.copy()
    subtree = {root: weight[root]}
    branches: dict[str, list[int]] = {}
    stack = [(root, iter(graph[root]))]
    while stack:
        path, neighbors = stack[-1]
        for target in neighbors:
            if target not in order:
                order[target] = low[target] = len(order)
                subtree[target] = weight[target]
                stack.append((target, iter(graph[target])))
                break
            if len(stack) == 1 or target != stack[-2][0]:
                low[path] = min(low[path], order[target])
        else:
            stack.pop()
            if stack:
                parent = stack[-1][0]
                low[parent] = min(low[parent], low[path])
                subtree[parent] += subtree[path]
                # This subtree cannot reach above its parent without going through it.
                if low[path] >= order[parent]:
                    branches.setdefault(parent, []).append(subtree[path])

    best = None
    for path, sides in branches.items():
        sides.append(total - weight[path] - sum(sides))
        largest = nlargest(2, sides)
        if largest[1] >= least:
            rank = (-largest[1], -sum(s >= least for s in sides), path)
            if best is None or rank < best:
                best = rank
    return best[2] if best else None


def find(files: list[Changed], before: Links, after: Links) -> Parts | None:
    if sum(f.lines for f in files if f.kind in {"code", "tests"}) < MIN_LINKED_LINES:
        return None
    eligible = {}
    excluded = Counter()
    for f in files:
        links = before if f.status == "D" else after
        if f.kind not in {"code", "tests"}:
            excluded[f.kind] += 1
        elif not is_source(f.path):
            excluded["unsupported"] += 1
        elif f.path not in links.all or f.path in links.unreadable:
            excluded["unread"] += 1
        else:
            eligible[f.path] = f

    # Translate base targets only. The old spelling may have a different owner at head.
    old_names = {f.old_path: f.path for f in eligible.values() if f.status in {"D", "R", "M", "T"}}
    deleted_rust = {f.old_path for f in eligible.values() if f.status == "D" and f.path.endswith(".rs")}
    try:
        head_sources = {p for p, f in eligible.items() if f.status != "D" and p.endswith(".rs")}
        named, loose = after.rust.group_imports(head_sources, head_sources) if after.rust else ({}, {})
        old_sources = {p for p in old_names if p.endswith(".rs")}
        old_named, old_loose = before.rust.group_imports(old_sources, deleted_rust) if before.rust else ({}, {})
        # Deleted importers can also point at surviving files under their old names.
        if before.rust and deleted_rust:
            for table, more in zip((old_named, old_loose), before.rust.group_imports(deleted_rust, old_sources)):
                for path, targets in more.items():
                    table[path].update(targets)
    except TooLarge:
        return None
    graph: dict[str, set[str]] = {}
    proven: dict[str, set[str]] = {}
    visited = 0
    for path, f in eligible.items():
        deleted = f.status == "D"
        links = before if deleted else after
        certain = links.all[path] | (old_named if deleted else named).get(path, set())
        targets = certain | (old_loose if deleted else loose).get(path, set())
        visited += len(targets)
        if deleted_rust and before.rust and f.status in {"M", "R", "T"} and f.old_path.endswith(".rs"):
            # A surviving importer can remove its last reference in the same
            # change that deletes the target. Only the base can supply this edge.
            previous = before.all.get(f.old_path, set()) | old_named.get(f.old_path, set())
            certain = certain | (previous & deleted_rust)
            previous = previous | old_loose.get(f.old_path, set())
            visited += len(previous)
            targets = targets | (previous & deleted_rust)
        if visited > MAX_TARGETS:
            return None
        for target in targets:
            name = old_names.get(target) if deleted else target
            if name in eligible and name != path:
                graph.setdefault(path, set()).add(name)
                graph.setdefault(name, set()).add(path)
                if target in certain:
                    proven.setdefault(path, set()).add(name)
                    proven.setdefault(name, set()).add(path)

    if sum(eligible[p].lines for p in graph) < MIN_LINKED_LINES:
        return None
    excluded["unlinked"] = len(eligible) - len(graph)
    weight = {p: eligible[p].lines if eligible[p].kind == "code" else 0 for p in graph}
    groups = _components(graph)
    substantial = [g for g in groups if sum(weight[p] for p in g) >= MIN_CODE_LINES]
    shared, least = None, MIN_CODE_LINES
    if len(substantial) < 2:
        if not substantial:
            return None
        shared = _separator(substantial[0], graph, weight)
        if shared is None:
            return None
        least = _least(sum(weight[p] for p in substantial[0]))
        groups = _components(graph, shared)

        # "It ties the parts together" needs a real link to each part, not only an unresolved path.
        if any(not proven.get(shared, set()).intersection(g) for g in groups if sum(weight[p] for p in g) >= least):
            return None

    # Sort largest code changes first. Paths settle ties across Git and hash orders.
    ranked = sorted(((sum(weight[p] for p in g), min(g), g) for g in groups),
                    key=lambda row: (-row[0], row[1]))
    shown = []
    folded_files = 0
    for size, _, group in ranked:
        if size >= least and len(shown) < MAX_PARTS:
            shown.append([eligible[p] for p in sorted(group)])
        else:
            folded_files += len(group)
    return Parts(shown, shared, excluded, len(groups) - len(shown), folded_files)


_RU = {
    "title": "### Части изменения",
    "shared": "Сначала прочтите `{}`: он связывает части между собой. Остальное можно читать по отдельности, прямых "
              "импортов между частями не найдено.",
    "separate": "Части можно читать по отдельности: прямых импортов между ними не найдено.",
    "scope": "Через неизменённые файлы, данные и настройки они всё ещё могут быть связаны.",
    "columns": "Основные каталоги | Файлов | Строк (+/−) | Тесты в изменении | С чего начать",
    "folded": "Других групп: {0}, файлов в них: {1}.",
    "outside": "Не вошли в части",
    "docs": "документы", "config": "настройки", "generated": "сгенерированные",
    "data": "данные", "unsupported": "другие языки", "unread": "не разобраны",
    "unlinked": "код и тесты без найденных связей с другими файлами в группах", "more": "и ещё {n}",
}
_EN = {
    "title": "### Parts of the change",
    "shared": "Read `{}` first: it ties the parts together. The rest can be read separately, no direct imports between "
              "the parts were found.",
    "separate": "The parts can be read separately: no direct imports between them were found.",
    "scope": "They may still be connected through unchanged files, data or settings.",
    "columns": "Main directories | Files | Lines (+/−) | Changed tests | Start with",
    "folded": "Other groups: {0} ({1} files).",
    "outside": "Not in any part",
    "docs": "docs", "config": "settings", "generated": "generated",
    "data": "data", "unsupported": "other languages", "unread": "unparsed",
    "unlinked": "code and tests without a detected link to another grouped file", "more": "and {n} more",
}


def render(parts: Parts, lang: str) -> list[str]:
    from .review_map import _files, _safe

    t = _RU if lang == "ru" else _EN
    note = t["shared"].format(_safe(parts.shared)) if parts.shared else t["separate"]
    lines = ["", t["title"], "", note + " " + t["scope"], "",
             "| " + t["columns"] + " |", "|---|---:|---:|---|---|"]
    for group in parts.groups:
        code = [f for f in group if f.kind == "code"]
        start = min(code, key=lambda f: (-f.lines, f.path))
        dirs = Counter()
        for f in code:
            dirs[str(PurePosixPath(f.path).parent)] += f.lines
        directories = sorted(dirs, key=lambda d: (-dirs[d], d))[:2]
        tests = [f.path for f in group if f.kind == "tests"]
        delta = (f"+{sum(f.added for f in group)} / −{sum(f.removed for f in group)}"
                 if all(f.added is not None and f.removed is not None for f in group) else "—")
        lines.append(f"| {_files(directories, t['more'])} | {len(group)} | {delta} | "
                     f"{_files(tests, t['more']) or '—'} | `{_safe(start.path)}` |")
    if parts.folded_groups:
        lines += ["", t["folded"].format(parts.folded_groups, parts.folded_files)]
    outside = [f"{t[k]} ({n})" for k, n in sorted(parts.excluded.items()) if n]
    if outside:
        lines += ["", t["outside"] + ": " + ", ".join(outside) + "."]
    return lines
