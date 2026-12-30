"""Join caller-supplied line coverage with zero-context Git hunks at head."""
from __future__ import annotations

import ast
import codecs
import io
import os
import re
import stat
import subprocess
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from ._code_links import Tree, git_env
from .review_map import Changed, _safe, kind_of

_MAX_REPORT_BYTES = 64 * 1024 * 1024
_HUNK = re.compile(rb"^@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,([0-9]+))? @@")
_DRIVE = re.compile(r"^[A-Za-z]:")
_LCOV_FIELD = re.compile(rb"^[A-Z][A-Z0-9_]*:")
_ENTITIES = tuple("<!ENTITY".encode(encoding) for encoding in ("ascii", "utf-16-le", "utf-16-be"))


@dataclass
class FileGaps:
    path: str
    measured: int
    missed: list[tuple[int, int]]
    # A displayed range can bridge lines that do not contribute to this count.
    _missed_count: int | None = field(default=None, compare=False, repr=False)

    @property
    def missed_count(self) -> int:
        if self._missed_count is not None:
            return self._missed_count
        return sum(end - start + 1 for start, end in self.missed)


@dataclass
class DiffCoverage:
    files: list[FileGaps]
    no_data: list[str]
    problems: list[str]
    problem_reports: list[str] = field(default_factory=list, compare=False)


@dataclass
class _Hunks:
    starts: list[int] = field(default_factory=list)
    ends: list[int] = field(default_factory=list)
    blank: set[int] = field(default_factory=set)


class _ReportProblem(Exception):
    pass


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=git_env(), capture_output=True, check=True, timeout=300,
    ).stdout


def _patch_path(line: bytes) -> str:
    # Git C-quotes control characters and non-ASCII bytes with core.quotePath.
    raw = line[4:].rstrip(b"\n").removesuffix(b"\t")
    if raw.startswith(b'"'):
        raw = ast.literal_eval("b" + raw.decode("ascii"))
    return raw.removeprefix(b"b/").decode("utf-8", "surrogateescape")


def _changed_hunks(repo: Path, base: str, head: str, paths: set[str]) -> dict[str, _Hunks]:
    if not paths:
        return {}
    opts = (
        "-c", "core.quotePath=true", "diff", "--unified=0", "--inter-hunk-context=0",
        "--no-color", "--no-relative", "--src-prefix=a/", "--dst-prefix=b/",
        "--output-indicator-new=+", "--output-indicator-old=-", "--output-indicator-context= ",
        "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--submodule=short",
    )
    try:
        patch = _git(repo, *opts, "-M", "--end-of-options", base, head, "--")
    except subprocess.CalledProcessError:
        patch = _git(repo, *opts, "--no-renames", "--end-of-options", base, head, "--")
    result: dict[str, _Hunks] = {}
    hunks = None
    at_header = False
    number = 0
    for line in io.BytesIO(patch):
        if line.startswith(b"diff --git "):
            hunks, at_header = None, True
        elif at_header and line.startswith(b"+++ "):
            at_header = False
            path = _patch_path(line)
            if path in paths:
                hunks = result.setdefault(path, _Hunks())
        elif hunks is not None and line.startswith(b"@@ "):
            match = _HUNK.match(line)
            if match:
                number = int(match[1])
                count = int(match[2] or b"1")
                if count:
                    hunks.starts.append(number)
                    hunks.ends.append(number + count - 1)
        elif hunks is not None and line.startswith(b"+"):
            if not line[1:].decode("utf-8", "replace").strip():
                hunks.blank.add(number)
            number += 1
    return {path: hunks for path, hunks in result.items() if hunks.starts}


def _path_parts(path: str) -> tuple[str, ...] | None:
    parts = tuple(part for part in path.replace("\\", "/").split("/") if part not in ("", "."))
    return None if ".." in parts or "\0" in path else parts


def _absolute(path: str) -> bool:
    return path.startswith(("/", "\\")) or bool(_DRIVE.match(path))


class _Paths:
    """Find which file at head each name in a report means.

    A report may come from a container with another root, or from a package inside the repository. One name alone
    does not show that root: ``/usr/lib/python3/utils.py`` ends like our ``utils.py``. So names are resolved
    together, and the root that explains most of them is used. Without a single best root the names stay unmatched.
    """

    def __init__(self, repo: Path, tree: Tree):
        self.root = _path_parts(str(repo.resolve())) or ()
        self.files = tree.blobs
        self.by_name: dict[str, list[tuple[str, ...]]] = {}
        for path in self.files:
            parts = tuple(path.split("/"))
            self.by_name.setdefault(parts[-1], []).append(parts)

    def _inside(self, parts: tuple[str, ...]) -> str | None:
        path = "/".join(parts[len(self.root):]) if parts[:len(self.root)] == self.root else ""
        return path if path in self.files else None

    def resolve(self, names, sources: list[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        absolute, relative = {}, {}
        for name in names:
            parts = _path_parts(name)
            if parts:
                (absolute if _absolute(name) else relative)[name] = parts
        roots, foreign, exact = [], [], False
        for source in sources:
            parts = _path_parts(source)
            if parts is None:
                continue
            if not _absolute(source):
                roots += [self.root + parts] if parts else []  # "." says nothing about the directory
            elif parts[:len(self.root)] == self.root:
                roots.append(parts)
                exact = True
            else:
                foreign.append(parts)
        for name, parts in absolute.items():
            if (path := self._inside(parts)) is not None:
                found[name] = path
        for root in roots:
            for name, parts in relative.items():
                if name not in found and (path := self._inside(root + parts)) is not None:
                    found[name] = path
        self._shared_root({n: p for n, p in absolute.items() if n not in found}, found)
        for source in foreign:
            self._shared_directory({n: p for n, p in relative.items() if n not in found}, source, found)
        if not foreign and not exact:
            self._shared_directory({n: p for n, p in relative.items() if n not in found}, None, found)
        return found

    def _shared_root(self, names: dict[str, tuple[str, ...]], found: dict[str, str]) -> None:
        """Absolute names from another machine: ``<root>/<path at head>``."""
        votes: dict[tuple[str, ...], dict[str, str]] = {}
        for name, parts in names.items():
            for tracked in self.by_name.get(parts[-1], ()):
                if parts[-len(tracked):] == tracked:
                    votes.setdefault(parts[:-len(tracked)], {})[name] = "/".join(tracked)
        # One file in the root directory is only a shared file name, not evidence of a root.
        votes = {root: hit for root, hit in votes.items() if len(hit) > 1 or "/" in next(iter(hit.values()))}
        self._take_best(votes, lambda root: 0, found)

    def _shared_directory(self, names: dict[str, tuple[str, ...]], source: tuple[str, ...] | None,
                          found: dict[str, str]) -> None:
        """Relative names: ``<directory at head>/<name>``. The directory may repeat the end of the source root."""
        votes: dict[tuple[str, ...], dict[str, str]] = {}
        for name, parts in names.items():
            for tracked in self.by_name.get(parts[-1], ()):
                if tracked[-len(parts):] == parts:
                    votes.setdefault(tracked[:-len(parts)], {})[name] = "/".join(tracked)

        def repeated(directory: tuple[str, ...]) -> int:
            if source is None:
                return int(not directory)  # without a source root, names are normally relative to the repository
            return len(directory) if directory and source[-len(directory):] == directory else 0

        if source is None:
            votes = {d: hit for d, hit in votes.items() if not d or len(hit) > 1 or any("/" in n for n in hit)}
        else:
            votes = {d: hit for d, hit in votes.items()
                     if len(hit) > 1 or repeated(d) or any(len(names[n]) > 1 for n in hit)}
        self._take_best(votes, repeated, found)

    @staticmethod
    def _take_best(votes, tie_break, found: dict[str, str]) -> None:
        ranked = sorted(((len(hit), tie_break(root)), root) for root, hit in votes.items())
        if ranked and (len(ranked) == 1 or ranked[-1][0] != ranked[-2][0]):
            found.update(votes[ranked[-1][1]])


class _Report:
    """Lines by the name the report uses; ``finish`` turns names into files at head."""

    def __init__(self, paths: _Paths, hunks: dict[str, _Hunks]):
        self.paths = paths
        self.hunks = hunks
        self.sources: list[str] = []
        self.names: dict[str, int] = {}  # highest line number per name
        self.lines: dict[str, dict[int, bool]] = {}  # kept only for names that can be a changed file
        # A line past the end of every changed file with that name needs no entry: the report is of another version.
        self.reach: dict[str, int] = {}
        for path, item in hunks.items():
            name = path.rsplit("/", 1)[-1]
            self.reach[name] = max(self.reach.get(name, 0), item.ends[-1])
        self.last: dict[str, int] = {}
        self.hits: dict[str, dict[int, bool]] = {}

    def file(self, filename: str) -> tuple[str, int]:
        if not filename:
            raise _ReportProblem("unknown_format")
        self.names.setdefault(filename, 0)
        return filename, self.reach.get(filename.replace("\\", "/").rsplit("/", 1)[-1], 0)

    def line(self, file: tuple[str, int], number: str, hits: str) -> None:
        if not (number.isascii() and number.isdecimal() and hits.isascii() and hits.isdecimal()):
            raise _ReportProblem("unknown_format")
        digits = number.lstrip("0")
        if not digits:
            raise _ReportProblem("unknown_format")
        name, reach = file
        # Even a huge decimal stays a version mismatch, without a huge int conversion.
        line = int(digits) if len(digits) <= 18 else 10**18
        if line > self.names[name]:
            self.names[name] = line
        if line <= reach:
            found = self.lines.setdefault(name, {})
            found[line] = bool(hits.lstrip("0")) or found.get(line, False)

    def finish(self) -> None:
        for name, path in self.paths.resolve(self.names, self.sources).items():
            self.last[path] = max(self.last.get(path, 0), self.names[name])
            hunks = self.hunks.get(path)
            if hunks is None:
                continue
            for line, ran in self.lines.get(name, {}).items():
                hunk = bisect_right(hunks.starts, line) - 1
                if hunk >= 0 and line <= hunks.ends[hunk]:
                    found = self.hits.setdefault(path, {})
                    found[line] = ran or found.get(line, False)


def _count_lines(tree: Tree, report: _Report, counts: dict[str, int]) -> None:
    checks = {tree.blobs[path][0] for path, line in report.last.items() if line}
    missing = checks - counts.keys()
    if missing:
        with subprocess.Popen(
            ["git", "-C", str(tree.repo), "cat-file", "--batch"], env=git_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as git, git.stdin as request:
            for sha in sorted(missing):
                request.write(sha.encode("ascii") + b"\n")
                request.flush()
                header = git.stdout.readline().split()
                if len(header) != 3 or header[1] != b"blob":
                    raise _ReportProblem("unreadable")
                remaining = int(header[2])
                lines, last = 0, b""
                while remaining:
                    chunk = git.stdout.read(min(remaining, 64 * 1024))
                    if not chunk:
                        raise _ReportProblem("unreadable")
                    remaining -= len(chunk)
                    lines += chunk.count(b"\n")
                    last = chunk[-1:]
                if git.stdout.read(1) != b"\n":
                    raise _ReportProblem("unreadable")
                counts[sha] = lines + int(last not in (b"", b"\n"))
    for path, number in report.last.items():
        if number and number > counts[tree.blobs[path][0]]:
            raise _ReportProblem("other_version")


class _XMLInput:
    """Check every chunk before giving it to ElementTree, including split declarations."""

    def __init__(self, stream):
        self.stream = stream
        self.tail = b""
        self.size = 0

    def read(self, size: int) -> bytes:
        chunk = self.stream.read(size)
        self.size += len(chunk)
        if self.size > _MAX_REPORT_BYTES:
            raise _ReportProblem("too_large")
        checked = self.tail + chunk
        # Expat accepts ASCII-compatible encodings and both UTF-16 byte orders.
        if any(token in checked for token in _ENTITIES):
            raise _ReportProblem("unknown_format")
        self.tail = checked[-(len(_ENTITIES[-1]) - 1):]
        return chunk


def _xml_events(stream):
    stack = []
    for event, element in ET.iterparse(_XMLInput(stream), events=("start", "end")):
        if event == "start":
            if not stack and element.tag != "coverage":
                raise _ReportProblem("unknown_format")
            stack.append(element)
        parent = stack[-2] if len(stack) > 1 else None
        yield event, element, parent.tag if parent is not None else None
        if event == "end":
            stack.pop()
            if parent is not None:
                parent.remove(element)
            element.clear()


def _read_xml(stream, report: _Report) -> None:
    file = None
    for event, element, parent in _xml_events(stream):
        if element.tag == "class":
            if event == "start":
                if file is not None:
                    raise _ReportProblem("unknown_format")
                file = report.file(element.get("filename", ""))
            else:
                file = None
        elif element.tag == "line" and event == "start" and file is not None:
            report.line(file, element.get("number", ""), element.get("hits", ""))
        elif element.tag == "source" and event == "end" and parent == "sources" and element.text:
            report.sources.append(element.text.strip())


def _read_lcov(stream, report: _Report) -> None:
    active = False
    path = None
    remaining = _MAX_REPORT_BYTES
    first = True
    while raw := stream.readline(remaining + 1):
        remaining -= len(raw)
        if remaining < 0:
            raise _ReportProblem("too_large")
        if first:
            raw = raw.removeprefix(b"\xef\xbb\xbf")
            first = False
        line = raw.rstrip(b"\r\n")
        if line.startswith(b"SF:") and not active:
            active = True
            path = report.file(line[3:].decode("utf-8", "surrogateescape"))
        elif line.startswith(b"DA:") and active:
            fields = line[3:].split(b",")
            if len(fields) not in (2, 3):
                raise _ReportProblem("unknown_format")
            report.line(path, fields[0].decode("ascii"), fields[1].decode("ascii"))
        elif line == b"end_of_record" and active:
            active = False
        elif line.strip() and (line.startswith((b"SF:", b"DA:")) or not _LCOV_FIELD.match(line)):
            raise _ReportProblem("unknown_format")
    if active:
        raise _ReportProblem("unknown_format")


def _read_report(path: Path, report: _Report) -> None:
    try:
        path = path.expanduser()
    except RuntimeError as exc:
        raise _ReportProblem("unreadable") from exc
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise _ReportProblem("unreadable")
        if info.st_size > _MAX_REPORT_BYTES:
            raise _ReportProblem("too_large")
        prefix = stream.read(8192).removeprefix(codecs.BOM_UTF8).lstrip()
        while not prefix and (chunk := stream.read(8192)):
            if stream.tell() > _MAX_REPORT_BYTES:
                raise _ReportProblem("too_large")
            prefix = chunk.lstrip()
        stream.seek(0)
        if prefix.startswith((b"<", b"\0<", codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            _read_xml(stream, report)
        elif prefix.startswith((b"TN:", b"SF:")):
            _read_lcov(stream, report)
        else:
            raise _ReportProblem("unknown_format")


def _file_gaps(path: str, hunks: _Hunks, hits: dict[int, bool]) -> FileGaps:
    missed: list[tuple[int, int]] = []
    measured = missed_count = 0
    first = None
    current_hunk = -1
    last = 0
    for line, ran in sorted(hits.items()):
        hunk = bisect_right(hunks.starts, line) - 1
        if first is not None and (ran or hunk != current_hunk):
            missed.append((first, last))
            first = None
        current_hunk = hunk
        if line in hunks.blank:
            continue
        measured += 1
        if not ran:
            missed_count += 1
            if first is None:
                first = line
            last = line
    if first is not None:
        missed.append((first, last))
    return FileGaps(path, measured, missed, missed_count)


def measure(repo: Path, base: str, head: str, reports: list[Path], changed: list[Changed]) -> DiffCoverage:
    """Use the merge-base-to-head inventory from the review map and validate each report independently."""
    result = DiffCoverage([], [], [])
    if not reports:
        return result
    candidates = {item.path for item in changed if item.added and item.status != "D" and kind_of(item.path) == "code"}
    try:
        head = _git(repo, "rev-parse", "--verify", "--end-of-options", head + "^{commit}").decode().strip()
        base = _git(repo, "merge-base", "--", base, head).decode().strip()
        tree = Tree(repo, head)
        hunks = _changed_hunks(repo, base, head, candidates & tree.blobs.keys())
        paths = _Paths(repo, tree)
    except (OSError, subprocess.SubprocessError, ValueError):
        return DiffCoverage([], sorted(candidates), ["unreadable"] * len(reports), [p.name for p in reports])

    mentioned: set[str] = set()
    hits: dict[str, dict[int, bool]] = {}
    counts: dict[str, int] = {}
    for path in reports:
        report = _Report(paths, hunks)
        try:
            _read_report(path, report)
            report.finish()
            if not report.last:
                raise _ReportProblem("no_paths_match")
            _count_lines(tree, report, counts)
        except (_ReportProblem, OSError, ValueError, LookupError, ET.ParseError) as exc:
            if isinstance(exc, _ReportProblem):
                reason = str(exc)
            elif isinstance(exc, OSError):
                reason = "unreadable"
            else:
                reason = "unknown_format"
            result.problems.append(reason)
            result.problem_reports.append(path.name)
            continue
        mentioned.update(report.last)
        for file, incoming in report.hits.items():
            combined = hits.setdefault(file, {})
            for line, ran in incoming.items():
                combined[line] = ran or combined.get(line, False)

    result.no_data = sorted(hunks.keys() - mentioned)
    for file, lines in sorted(hits.items()):
        gaps = _file_gaps(file, hunks[file], lines)
        if gaps.measured:
            result.files.append(gaps)
    return result


_RU = {
    "title": "## Строки, которые не выполнил ни один тест",
    "not_measured": "Покрытие изменённых строк не измерялось.",
    "summary": "Из {measured} изменённых строк, которые учитывает отчёт, тесты выполнили {ran}.",
    "summary_one": "Отчёт учитывает одну изменённую строку. Тесты выполнили {ran}.",
    "none_missed": "Тесты выполнили все измеренные изменённые строки.",
    "none_measured": "Нет измеренных изменённых строк.",
    "more": "…и ещё {n}",
    "lines": "строк: {n}",
    "one_line": "1 строка",
    "no_data": "Нет данных: {files}. Включите эти файлы в замер (для pytest-cov: `--cov=<package>`).",
    "note": "Выполнение строки не доказывает, что тест её проверил, а соответствие переданного пользователем отчёта этому коммиту не подтверждено.",
    "unreadable": "Не удалось прочитать отчёт или данные Git для его проверки.",
    "unknown_format": "Формат не распознан или отчёт содержит недопустимые данные.",
    "too_large": "Размер отчёта превышает 64 МиБ.",
    "other_version": "Отчёт пропущен. Номер строки выходит за конец файла в проверяемом коммите.",
    "no_paths_match": "Ни один путь из отчёта не удалось сопоставить с файлами проверяемого коммита.",
}

_EN = {
    "title": "## Lines no test ran",
    "not_measured": "Coverage of changed lines was not measured.",
    "summary": "Of {measured} changed lines the report can measure, tests ran {ran}.",
    "summary_one": "Of the one changed line the report can measure, tests ran {ran}.",
    "none_missed": "Tests ran all measured changed lines.",
    "none_measured": "There are no measured changed lines.",
    "more": "…and {n} more",
    "lines": "{n} lines",
    "one_line": "1 line",
    "no_data": "No data: {files}. Include these files in the coverage run (for pytest-cov: `--cov=<package>`).",
    "note": "Running a line does not prove a test checked it, and the caller-supplied report has not been verified against this commit.",
    "unreadable": "Could not read the report or the Git data needed to check it.",
    "unknown_format": "The format is unrecognized or the report contains invalid data.",
    "too_large": "The report exceeds 64 MiB.",
    "other_version": "The report was ignored because a line number is past the end of a file at the commit under review.",
    "no_paths_match": "No report paths could be matched to files at the commit under review.",
}


def _limited(items: list[str], limit: int, more: str) -> list[str]:
    return items[:limit] + ([more.format(n=len(items) - limit)] if len(items) > limit else [])


def render(result: DiffCoverage | None, lang: str, *, limit: int) -> list[str]:
    text = _RU if lang == "ru" else _EN
    if result is None:
        return [text["not_measured"]]
    measured = sum(file.measured for file in result.files)
    missed = sum(file.missed_count for file in result.files)
    summary = text["summary_one"] if measured == 1 else text["summary"]
    lines = [text["title"], "", summary.format(measured=measured, ran=measured - missed)]
    if missed:
        files = sorted((file for file in result.files if file.missed), key=lambda f: (-f.missed_count, f.path))
        cap = min(max(0, limit), 10)
        lines.append("")
        for file in files[:cap]:
            ranges = [str(start) if start == end else f"{start}–{end}" for start, end in file.missed[:8]]
            if len(file.missed) > 8:
                ranges.append(text["more"].format(n=len(file.missed) - 8))
            count = text["one_line"] if file.missed_count == 1 else text["lines"].format(n=file.missed_count)
            lines.append(f"- `{_safe(file.path)}`: {', '.join(ranges)} ({count})")
        if len(files) > cap:
            lines.append("- " + text["more"].format(n=len(files) - cap))
    else:
        lines += ["", text["none_missed" if measured else "none_measured"]]
    if result.no_data:
        files = [f"`{_safe(path)}`" for path in result.no_data]
        lines += ["", text["no_data"].format(files=", ".join(_limited(files, 5, text["more"])))]
    if result.problems:
        lines.append("")
        for index, reason in enumerate(result.problems):
            name = result.problem_reports[index] if index < len(result.problem_reports) else ""
            prefix = f"`{_safe(name)}`: " if name else ""
            lines.append(f"- {prefix}{text[reason]}")
    return [*lines, "", text["note"]]
