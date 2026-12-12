"""Compare parsed verification settings without executing repository configuration."""
from __future__ import annotations

import ast
import configparser
import copy
import fnmatch
import json
import re
import shlex
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath

from . import _js_test_integrity, _workflow_yaml
from ._pytest_collection import PytestCollection, _glob, _words, tomllib
from ._snapshot_integrity import _CODE_SUFFIXES
from .verify import _git, is_test_path, show_committed_file

_PYTEST_OPTIONS = {"--deselect", "-k", "-m", "--ignore", "--ignore-glob", "--cov-fail-under", "-p"}
_TEST_COMMAND = re.compile(
    r"^\s*(?:(?:[\w./-]+=[^\s]+|(?:uv|poetry|pipenv|hatch)\s+run"
    r"(?:\s+--(?:group|only-group|extra|python|with|package|env-file|directory|project)(?:=|\s+)[^\s-]\S*"
    r"|\s+-p\s+\S+|\s+--[a-z][\w-]*)*|coverage\s+run(?:\s+-m)?|"
    r"python[\d.]*\s+(?:-Im|-m)|npx|npm\s+run|yarn|pnpm)\s+)*"
    r"(?P<check>hatch\s+test|(?:[\w.-]+:)?pytest|py\.test|unittest|tox|nox|ruff\s+check|mypy|pyright|flake8|"
    r"(?:python[\d.]*\s+)?(?:\./)?(?:runtests|run_tests)\.py|"
    r"(?:make|npm)\s+(?:test|check|lint)|jest|vitest|pre-commit\s+run)(?=\s|[;|&]|$)"
)
_COV_COMMAND = re.compile(r"^\s*(?:python[\d.]*\s+-m\s+)?coverage\s+(?:report|html|xml|json)\b")
_COV_OPTION = re.compile(r"(?:^|\s)--(?:cov-)?fail-under(?:=|\s+)(\d+(?:\.\d+)?)(?=\s|$)")
_DISABLED = re.compile(r"(?:\$\{\{\s*)?false(?:\s*\}\})?", re.I)
_MATRIX_TERM = re.compile(r"""\(?\s*matrix\.([\w-]+)\s*==\s*(['"])(.*?)\2\s*\)?""")
_NON_CHECK_JOB = re.compile(r"releas|publish|deploy|\btag|docs?\b|pages|label|stale|bump|changelog|upload|notify|"
                            r"sync|cache|snapshot|canary|version|backport|triage|greet|welcome", re.I)
_CHECK_JOB = re.compile(r"test|check|lint|type|verify|coverage|spec", re.I)
_SHELL_LITERAL = re.compile(r"""'(?:[^']*)'|"(?:[^"\\]|\\.)*"|(?<!\S)\#.*""")


def _table(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("expected mapping")
    return value


def _ini(text: str) -> dict:
    parser = configparser.RawConfigParser(inline_comment_prefixes=("#",))
    parser.read_string(text)
    return {section: dict(parser.items(section)) for section in parser.sections()}


def _parse_config(path: str, text: str) -> tuple[dict, dict, dict]:
    name = PurePosixPath(path).name
    if name.endswith(".toml"):
        data = tomllib.loads(text)
        tool = _table(data.get("tool"))
        pytest = _table(tool.get("pytest") if name == "pyproject.toml" else data.get("pytest"))
        coverage = _table(tool.get("coverage"))
        return _table(pytest.get("ini_options", pytest)), _table(coverage.get("run")), _table(coverage.get("report"))
    if name.endswith((".ini", ".cfg")) or name == ".coveragerc":
        data = _ini(text)
        prefix = "" if name == ".coveragerc" else "coverage:"
        return (data.get("tool:pytest", data.get("pytest", {})),
                data.get(prefix + "run", {}), data.get(prefix + "report", {}))
    raise ValueError("unsupported configuration format")


def _coverage_yaml(path: str, text: str) -> tuple[dict[str, float], dict]:
    name = PurePosixPath(path).name
    if name in {".nycrc.yml", ".nycrc.yaml", ".nycrc.json", ".nycrc"}:
        data = _table(json.loads(text) if text.lstrip().startswith("{") else _workflow_yaml.loads(text))
        thresholds = {name: _threshold(data.get(name)) for name in ("lines", "functions", "branches", "statements")
                      if _boolean(data.get("check-coverage"))}
        return thresholds, {"omit": _lines(data, "exclude")}
    if name in {"codecov.yml", "codecov.yaml", ".codecov.yml", ".codecov.yaml"}:
        data = _workflow_yaml.loads(text)
        status = _table(_table(data.get("coverage")).get("status"))
        thresholds = {}
        for scope in ("project", "patch"):
            for name, entry in _table(status.get(scope)).items():
                target = str(_table(entry).get("target", "")).removesuffix("%")
                if re.fullmatch(r"\d+(?:\.\d+)?", target):
                    thresholds[scope + "." + name] = _threshold(target)
        return thresholds, {"omit": _lines(data, "ignore")}
    raise ValueError("unsupported coverage configuration format")


def _options(words: tuple[str, ...]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for index, word in enumerate(words):
        if word == "--":
            break
        flag, equals, value = word.partition("=")
        if flag not in _PYTEST_OPTIONS and flag[:2] in {"-k", "-m", "-p"}:
            flag, equals, value = flag[:2], "=", word[2:].removeprefix("=")
        if flag not in _PYTEST_OPTIONS:
            continue
        if not equals:
            if index + 1 == len(words):
                raise ValueError("missing pytest option value")
            value = words[index + 1]
        if flag != "-p" or value.startswith("no:"):
            result.setdefault(flag, []).append(value)
    return result


def _threshold(value) -> float:
    if value is None:
        return 0
    if isinstance(value, bool) or not re.fullmatch(r"\d+(?:\.\d+)?", str(value).strip()):
        raise ValueError("unsupported coverage threshold")
    return float(value)


def _boolean(value) -> bool:
    if value is None:
        return False
    word = str(value).strip().lower()
    if word in {"true", "yes", "on", "1"}:
        return True
    if word in {"false", "no", "off", "0"}:
        return False
    raise ValueError("unsupported boolean setting")


def _allows_failure(value) -> bool:
    if isinstance(value, str) and value.startswith("${{"):
        return not _DISABLED.fullmatch(value)
    return _boolean(value)


def _lines(options: dict, key: str) -> list[str]:
    value = options.get(key, [])
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if isinstance(value, list) and all(isinstance(line, str) for line in value):
        return value
    raise ValueError("expected configuration line list")


def _warnings_weaker(old: dict, new: dict) -> bool:
    previous = _lines(old, "filterwarnings")
    current = _lines(new, "filterwarnings")

    def action(filters, selector):
        for line in reversed(filters):
            name, _, scope = line.partition(":")
            if scope.rstrip(":") in {"", selector}:
                return name.strip()
        return None

    def broad(selector):
        # action:message:category:module:lineno. A filter naming a message or a module silences
        # one known warning; only a bare or category-wide ignore hides new failures.
        parts = (selector.split(":") + ["", "", "", ""])[:4]
        message, _, module = parts[0], parts[1], parts[2]
        return not message.strip() and not module.strip()

    selectors = {line.partition(":")[2].rstrip(":") for line in previous + current}
    return any(action(previous, scope) == "error" and action(current, scope) == "ignore" and broad(scope)
               for scope in selectors)


@dataclass
class ConfigSources:
    root: Path
    base: str
    head: str | None
    # One gate call reads a protected file several times (its reasons, then whether it changes the test run).
    _reads: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    _folders: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    def folder_has_files(self, ref: str | None, folder: str) -> bool:
        """Whether ``folder`` holds any file at ``ref`` (the working tree when ``ref`` is None)."""
        if ref is None:
            return (self.root / folder).exists()
        if ref not in self._folders:
            proc = _git(self.root, "ls-tree", "-r", "-z", "--name-only", ref)
            if proc is None or proc.returncode:
                raise ValueError("file list unavailable")
            self._folders[ref] = {str(parent) for name in filter(None, proc.stdout.split("\0"))
                                  for parent in PurePosixPath(name).parents}
        return folder in self._folders[ref]

    @cached_property
    def raised_python_floor(self):
        """Recognize a simple PEP 621 minimum; leave compound constraints unresolved."""
        bounds = []
        try:
            for ref in (self.base, self.head):
                project = _table(tomllib.loads(self.read(ref, "pyproject.toml")).get("project"))
                # ">=3.10" or a compound ">=3.10, <4.0": take the single lower bound if there is one.
                floors = [re.fullmatch(r">=\s*(\d+)\.(\d+)(?:\.\d+)?", part.strip())
                          for part in str(project.get("requires-python", "")).split(",")]
                floors = [match for match in floors if match]
                if len(floors) != 1:
                    return None
                bounds.append(tuple(map(int, floors[0].groups())))
        except (ValueError, OSError):
            return None
        return bounds if bounds[0] < bounds[1] else None

    def read(self, ref: str | None, path: str) -> str:
        if ref is None:
            return self._read(ref, path)
        if (ref, path) not in self._reads:
            self._reads[ref, path] = self._read(ref, path)
        return self._reads[ref, path]

    def _read(self, ref: str | None, path: str) -> str:
        if ref is None:
            file = self.root / path
            if not file.resolve().is_relative_to(self.root.resolve()) or file.is_symlink():
                raise ValueError("unsupported configuration path")
            try:
                if file.stat().st_size > 1_000_000:
                    raise ValueError("configuration exceeds size limit")
                return file.read_text(encoding="utf-8")
            except FileNotFoundError:
                return ""
        proc = _git(self.root, "ls-tree", "-z", ref, "--", ":(literal)" + path)
        if proc is None or proc.returncode:
            raise ValueError("configuration tree unavailable")
        if not proc.stdout:
            return ""
        if proc.stdout.split(" ", 1)[0] not in {"100644", "100755"}:
            raise ValueError("unsupported configuration path")
        text = show_committed_file(self.root, ref, path)
        if text is None or len(text) > 1_000_000:
            raise ValueError("configuration unreadable or too large")
        return text

    @cached_property
    def files(self) -> tuple[str, ...]:
        proc = _git(self.root, "ls-tree", "-r", "-z", "--name-only", self.base)
        if proc is None or proc.returncode:
            raise ValueError("base file list unavailable")
        return tuple(filter(None, proc.stdout.split("\0")))

    def testpaths_narrowed(self, path: str, previous: dict, current: dict) -> bool:
        old, new = (_words(options, "testpaths") for options in (previous, current))
        if not new or new == old:
            return False
        parent = PurePosixPath(path).parent

        def selected(patterns):
            if not patterns or "." in patterns:
                return None
            return tuple(PurePosixPath(pattern).parts for pattern in patterns)

        before, after = selected(old), selected(new)
        if after is None:
            return False

        def matches(parts, patterns):
            return patterns is None or any(_glob(parts[:end], pattern)
                                           for pattern in patterns for end in range(1, len(parts) + 1))

        defaults = PytestCollection()
        collection = PytestCollection((parent,), _words(previous, "norecursedirs", defaults.norecurse),
                                      _words(previous, "python_files", defaults.python_files))
        files = [PurePosixPath(file).relative_to(parent).parts for file in self.files
                 if file.endswith(".py") and collection.test_file(file)]
        # A resolved directory can contain zero tests. Only *unresolved*
        # testpaths cause pytest to retry discovery from the project root.
        resolved = any(matches(PurePosixPath(file).relative_to(parent).parts, after)
                       for file in self.files if PurePosixPath(file).is_relative_to(parent))
        if before is not None and not any(matches(PurePosixPath(file).relative_to(parent).parts, before)
                                          for file in self.files if PurePosixPath(file).is_relative_to(parent)):
            before = None
        return resolved and any(
            matches(file, before) and not matches(file, after) for file in files
        )

    def coverage_excluded(self, old_run: dict, new_run: dict, old_report: dict, new_report: dict) -> bool:
        def omit(run, report):
            return {pattern.strip() for section in (run, report) for line in _lines(section, "omit")
                    for pattern in line.split(",") if pattern.strip()}

        old_omit, new_omit = omit(old_run, old_report), omit(new_run, new_report)
        old_lines, new_lines = set(_lines(old_report, "exclude_lines")), set(_lines(new_report, "exclude_lines"))
        if not (new_omit - old_omit or new_lines - old_lines):
            return False
        added = [re.compile(pattern) for pattern in sorted(new_lines - old_lines)]
        previous = [re.compile(pattern) for pattern in sorted(old_lines)]

        def omitted(path, patterns):
            return any(fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, pattern.removeprefix("*/"))
                       or ("/" not in pattern and fnmatch.fnmatchcase(PurePosixPath(path).name, pattern))
                       for pattern in patterns)

        for path in self.files:
            if PurePosixPath(path).suffix.lower() not in _CODE_SUFFIXES or is_test_path(path) or omitted(path, old_omit):
                continue
            if omitted(path, new_omit):
                return True
            if added:
                content = show_committed_file(self.root, self.base, path)
                if content is not None and any(
                    any(pattern.search(line) for pattern in added)
                    and not any(pattern.search(line) for pattern in previous)
                    for line in content.splitlines()
                ):
                    return True
        return False


def _coverage_reasons(path, old, new, sources):
    before, old_run = _coverage_yaml(path, old)
    after, new_run = _coverage_yaml(path, new)
    if any(after.get(key, 0) < threshold for key, threshold in before.items()):
        yield "threshold_lowered"
    if sources.coverage_excluded(old_run, new_run, {}, {}):
        yield "source_excluded_from_coverage"


_PYTEST_CONFIG_FILES = ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")


def _effective_base_pytest(path, sources):
    """The pytest section in force at base in this directory, from whichever file held it, and
    whether that section is pytest's native TOML table."""
    parent = PurePosixPath(path).parent
    for name in _PYTEST_CONFIG_FILES:
        candidate = str(parent / name) if str(parent) != "." else name
        if candidate == path:
            continue
        try:
            text = sources.read(sources.base, candidate)
            options = _parse_config(candidate, text)[0]
        except (configparser.Error, OSError, ValueError, TypeError, tomllib.TOMLDecodeError):
            continue
        if options:
            return options, _native_pytest_table(candidate, text)
    return {}, False


def _native_pytest_table(path, text) -> bool:
    """pytest 9's own TOML table: ``[tool.pytest]`` without ``ini_options`` in pyproject.toml, or
    ``[pytest]`` in pytest.toml. pytest 8 does not read it at all."""
    name = PurePosixPath(path).name
    if not name.endswith(".toml"):
        return False
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, TypeError):
        return False
    if name == "pyproject.toml":
        table = _table(_table(data.get("tool")).get("pytest"))
        return bool(table) and "ini_options" not in table
    return bool(_table(data.get("pytest")))


def _strict_xfail(options, native: bool) -> bool:
    """Whether a non-strict xfail fails the run. An explicit strict_xfail/xfail_strict wins; otherwise
    pytest 9's ``strict = true`` turns it on. pytest 8 ignores ``strict``, so it counts only where pytest 9
    is certain: its native TOML table, or a section that sets ``minversion`` to 9 or later."""
    explicit = options.get("strict_xfail", options.get("xfail_strict"))
    if explicit is not None:
        return _boolean(explicit)
    minimum = re.match(r"\s*(\d+)", str(options.get("minversion", "")))
    if native or (minimum and int(minimum.group(1)) >= 9):
        return _boolean(options.get("strict"))
    return False


def _config_reasons(path, old, new, sources):
    before, old_run, old_report = _parse_config(path, old)
    after, new_run, new_report = _parse_config(path, new)
    old_native, new_native = _native_pytest_table(path, old), _native_pytest_table(path, new)
    if not before and after and PurePosixPath(path).name in _PYTEST_CONFIG_FILES:
        before, old_native = _effective_base_pytest(path, sources)
    old_opts, new_opts = [_options(_words(options, "addopts")) for options in (before, after)]
    if (_threshold(new_report.get("fail_under")) < _threshold(old_report.get("fail_under"))
            or _threshold(after.get("fail_under")) < _threshold(before.get("fail_under"))
            or _threshold(new_opts.get("--cov-fail-under", [None])[-1])
            < _threshold(old_opts.get("--cov-fail-under", [None])[-1])):
        yield "threshold_lowered"
    if any(set(values) - set(old_opts.get(flag, ()))
           for flag, values in new_opts.items() if flag != "--cov-fail-under"):
        yield "pytest_filters_added"
    if sources.testpaths_narrowed(path, before, after):
        yield "testpaths_narrowed"
    if _strict_xfail(before, old_native) and not _strict_xfail(after, new_native):
        yield "xfail_strict_disabled"
    if _warnings_weaker(before, after):
        yield "warnings_ignored"
    if sources.coverage_excluded(old_run, new_run, old_report, new_report):
        yield "source_excluded_from_coverage"


def _ci_check(command, match):
    tool = match["check"]
    rest = re.sub(r"\$\{\{.*?\}\}", "$EXPR", command[match.end():])  # a workflow expression is one word
    args = shlex.split(rest.split("||", 1)[0].split(";", 1)[0], comments=True)
    if tool in {"tox", "nox"}:
        # An environment named by a shell or workflow variable ($PY, ${{ matrix.tox }}) is the
        # matrix's own test environment; renaming the variable does not change the check.
        args = ["<matrix>" if "$" in arg else arg for arg in args]
        # Only the default invocation and recognizable test environments prove
        # that the suite ran. Lint, listing, and build-only sessions do not.
        if args and not re.fullmatch(r"(?:(?:run|-r)\s+)?(?:(?:-e|-s|--session) ?(?:py[0-9.]*|tests?|unit|<matrix>))"
                                     r"|(?:-q|run)", " ".join(args)):
            return " ".join([tool, *args])
        return "python tests"
    if tool.rsplit(":", 1)[-1] in {"pytest", "py.test", "unittest", "hatch test"}:
        if any(arg in {"--collect-only", "--co", "--help", "--version", "-h"} for arg in args):
            return "collection or tool information"
        # Preserve positional suite selectors across runner migrations.
        option_values = {index + 1 for index, arg in enumerate(args) if arg in _PYTEST_OPTIONS or
                         arg in {"--rootdir", "--basetemp", "--junitxml", "--tb", "-c", "--cov-report", "-n"}}
        selectors = [arg for i, arg in enumerate(args) if not arg.startswith("-") and i not in option_values
                     and arg not in {".", "discover"}]
        return "python tests" + (" " + " ".join(selectors) if selectors else "")
    return tool


@dataclass
class _Step:
    key: str
    commands: list[str]
    allow_failure: bool
    disabled: bool
    action: str = ""

    @cached_property
    def checks(self) -> tuple[str, ...]:
        checks = []
        if self.action and re.match(r"^(?:run\s+)?(?:unit\s+|integration\s+)?(?:tests?|checks?|lint|typecheck)\b",
                                    self.key, re.I):
            checks.append("action:" + self.action)
        for command in self.commands:
            if match := _TEST_COMMAND.match(command):
                checks.append(_ci_check(command, match))
            elif _COV_COMMAND.match(command):
                checks.append("coverage")
        return tuple(checks)

    @cached_property
    def threshold(self) -> float:
        values = [float(value) for command in self.commands
                  if _COV_COMMAND.match(command) or _TEST_COMMAND.match(command)
                  for value in _COV_OPTION.findall(command)]
        return max(values, default=0)

    @cached_property
    def masks_failure(self) -> bool:
        commands = [_SHELL_LITERAL.sub(" ", command) for command in self.commands]
        return any((_TEST_COMMAND.match(command) or _COV_COMMAND.match(command)) and (
            re.search(r"\|\|\s*true(?:\s|;|$)", command)
            or any(re.search(r"(?:^|;)\s*exit\s+0(?:\s|;|$)", later) for later in commands[index:])
        ) for index, command in enumerate(commands))

    @cached_property
    def filters(self) -> set[tuple[str, str]]:
        filters = set()
        for command in self.commands:
            if _TEST_COMMAND.match(command) and re.search(r"\b(?:pytest|py\.test)\b", command):
                options = _options(tuple(shlex.split(command, comments=True)))
                filters.update((flag, value) for flag, values in options.items()
                               if flag != "--cov-fail-under" for value in values)
        return filters


def _commands(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        # Workflow expressions are masked while splitting: ``&&`` inside ``${{ }}`` is not a shell operator.
        expressions = []

        def mask(match):
            expressions.append(match.group())
            return f"\x00{len(expressions) - 1}\x00"

        masked = re.sub(r"\$\{\{.*?\}\}", mask, value, flags=re.S)
        commands = []
        for command in re.split(r"\n|\s+&&\s+", masked):
            command = command.strip()
            # A leading expression is an optional wrapper (``${{ cond && 'bash x.sh' || '' }} tox run``);
            # the command after it still runs.
            command = re.sub(r"^(?:\x00\d+\x00\s+)+", "", command) or command
            command = re.sub(r"\x00(\d+)\x00", lambda match: expressions[int(match[1])], command)
            if command:
                commands.append(command)
        return commands
    if isinstance(value, list):
        return [command for item in value for command in _commands(item)]
    raise ValueError("unsupported workflow script")


def _flat_steps(steps) -> list[dict]:
    """Steps, with GitHub's ``parallel:`` groups expanded into the steps they run."""
    if not isinstance(steps, list):
        raise ValueError("expected workflow steps")
    flat = []
    for step in map(_table, steps):
        if set(step) == {"parallel"}:
            flat.extend(_flat_steps(step["parallel"]))
        else:
            flat.append(step)
    return flat


def _steps(job: dict) -> list[_Step]:
    steps = _flat_steps(job.get("steps") or [])
    if "script" in job:
        steps.append({"run": job["script"]})
    return [_Step(str(step.get("name") or step.get("id") or ""), _commands(step.get("run")),
                  _allows_failure(step.get("continue-on-error")) or _allows_failure(step.get("allow_failure")),
                  bool(_DISABLED.fullmatch(str(step.get("if")))), str(step.get("uses", "")).partition("@")[0])
            for step in steps]


def _jobs(doc: dict, gitlab: bool) -> dict[str, dict]:
    if gitlab:
        return {key: value for key, value in doc.items()
                if isinstance(value, dict) and "script" in value and not key.startswith(".")}
    return {key: _table(value) for key, value in _table(doc.get("jobs")).items()}


def _events(value) -> dict:
    if isinstance(value, dict):
        return {key: item if isinstance(item, dict) else {} for key, item in value.items()}
    if isinstance(value, (list, str)):
        return {name: {} for name in value} if isinstance(value, list) else {value: {}}
    return {}


def _narrowed_list(old, new) -> bool:
    if not isinstance(new, list):
        return False
    if not new:
        return isinstance(old, list) and bool(old)
    if not old:
        return True
    if not isinstance(old, list):
        return False
    return any(isinstance(item, str) and not any(isinstance(pattern, str)
               and fnmatch.fnmatchcase(item, pattern) for pattern in new) for item in old)


_DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
_DOC_DIRS = ("docs/", "doc/", "changes/", "changelog.d/", ".github/ISSUE_TEMPLATE/")


def _documentation_only(pattern) -> bool:
    """A paths-ignore glob that can only match documentation files."""
    if not isinstance(pattern, str) or pattern.startswith("!"):
        return False
    text = pattern.lstrip("./")
    if text.startswith(_DOC_DIRS):
        return True
    leaf = text.rsplit("/", 1)[-1]
    return leaf.startswith("*") and leaf.endswith(_DOC_SUFFIXES) and "*" not in leaf[1:]


def _trigger_narrowed(old, new):
    before, after = _events(old), _events(new)
    for event in before:
        if event not in after:
            return True
        for key in ("branches", "paths", "tags", "types"):
            if _narrowed_list(before[event].get(key), after[event].get(key)):
                return True
        for key in ("branches-ignore", "paths-ignore", "tags-ignore"):
            added = [value for value in (after[event].get(key) or []) if value not in (before[event].get(key) or [])]
            if key == "paths-ignore":
                added = [value for value in added if not _documentation_only(value)]
            if added:
                return True
    return False


_PY_VERSION_RE = re.compile(r"(?:^|[^\d.])(?:py(?:thon)?-?)?(3)\.?(\d{1,2})(?:-dev)?(?![\d.])", re.I)


def _python_version(value):
    """The (major, minor) a matrix value names, such as '3.10', 'pypy-3.10' or 'py310'."""
    if isinstance(value, dict):
        found = [_python_version(item) for item in value.values()]
        found = [item for item in found if item]
        return min(found) if found else None
    if not isinstance(value, (str, int, float)):
        return None
    match = _PY_VERSION_RE.search(str(value))
    return (int(match.group(1)), int(match.group(2))) if match else None


_NON_TEST_TASKS = {"docs", "doc", "documentation", "lint", "style", "typing", "mypy", "pyright", "pre-commit"}


def _row_identity(value):
    """What a matrix value selects, ignoring pins and pre-release tags: '3.14-dev' is '3.14',
    'pypy3.11-v8.0.0' is 'pypy3.11'; free-threaded '3.13t' stays distinct from '3.13'."""
    if isinstance(value, dict):
        return tuple(sorted((key, _row_identity(item)) for key, item in value.items()))
    version = _python_version(value) if isinstance(value, (str, int, float)) else None
    if version is None:
        return value if isinstance(value, (str, int, float, bool, type(None))) else repr(value)
    text = str(value).lower()
    threaded = bool(re.search(rf"{version[0]}\.?{version[1]}t(?![a-z])", text))
    return ("pypy" if "pypy" in text else "python", version, threaded)


def _non_test_row(item) -> bool:
    """A matrix include row for a docs, lint or typing task rather than the test suite."""
    return isinstance(item, dict) and any(
        isinstance(value, str) and value.strip().lower() in _NON_TEST_TASKS for value in item.values())


def _matrix_narrowed(old, new, floor=None) -> bool:
    """floor: the new requires-python minimum when this diff raised it; rows below it may go."""
    def dropped_for_floor(value):
        version = _python_version(value)
        return floor is not None and version is not None and version < floor

    before, after = [_table(_table(job.get("strategy")).get("matrix")) for job in (old, new)]
    if any(value not in (before.get("exclude") or []) for value in (after.get("exclude") or [])):
        return True
    if not before or not after:
        return bool(before and not after and any(isinstance(values, list) and len(values) > 1
                                                 for key, values in before.items() if key != "exclude"))
    for key, values in before.items():
        if key in {"exclude", "include"} or not isinstance(values, list) or len(values) <= 1:
            continue
        if key not in after:
            return True
        current = after[key] if isinstance(after[key], list) else [after[key]]
        kept = {_row_identity(value) for value in current}
        if any(_row_identity(value) not in kept and not dropped_for_floor(value) for value in values):
            if len(current) < len(values):
                return True
    previous, current = before.get("include") or [], after.get("include") or []
    kept = [item for item in previous if not dropped_for_floor(item) and not _non_test_row(item)]
    current = [item for item in current if not _non_test_row(item)]
    return bool(previous) and len(current) < len(kept)


def _new_rows_only(value, prior: dict) -> bool:
    """``continue-on-error: ${{ matrix.ts == 'next' }}`` where every named value is a matrix row
    the job did not have before: only the new rows may fail, the old ones still gate."""
    if not isinstance(value, str):
        return False
    inner = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", value.strip())
    if not inner:
        return False
    try:
        matrix = _table(_table(prior.get("strategy")).get("matrix"))
    except ValueError:
        return False
    for term in re.split(r"\s*\|\|\s*", inner.group(1)):
        match = _MATRIX_TERM.fullmatch(term.strip())
        if not match:
            return False
        key, wanted = match.group(1), match.group(3)
        values = matrix.get(key)
        seen = {str(item) for item in values} if isinstance(values, list) else (
            {str(values)} if values is not None else set())
        includes = matrix.get("include")
        if isinstance(includes, list):
            seen |= {str(item[key]) for item in includes if isinstance(item, dict) and key in item}
        if wanted in seen:
            return False
    return True


def _gating_job(name: str, job: dict, checked: bool) -> bool:
    """Whether removing this job can remove a check. A job that may fail without failing the
    workflow did not gate anything; a release or docs job with no recognizable check is not one."""
    allowed = job.get("continue-on-error", job.get("allow_failure"))
    if allowed is True or str(allowed).strip().lower() == "true":
        return False
    if checked:
        return True
    label = f"{name} {job.get('name') or ''}"
    return not (_NON_CHECK_JOB.search(label) and not _CHECK_JOB.search(label))


def _ci_reasons(path, old, new, floor=None):
    before, after = _workflow_yaml.loads(old), _workflow_yaml.loads(new)
    gitlab = path.startswith(".gitlab")
    old_jobs, new_jobs = _jobs(before, gitlab), _jobs(after, gitlab)
    old_checks = {name: steps for name, job in old_jobs.items()
                  if (steps := [step for step in _steps(job) if step.checks or step.threshold])}
    new_checks = {name: steps for name, job in new_jobs.items()
                  if (steps := [step for step in _steps(job) if step.checks or step.threshold])}
    lint = {"ruff check", "mypy", "pyright", "flake8", "pre-commit run", "make lint", "npm lint"}
    test_jobs = [name for name, steps in old_checks.items()
                 if any(check not in lint for step in steps for check in step.checks)]
    if len(test_jobs) == 1 and test_jobs[0] in new_checks:
        name = test_jobs[0]
        if _trigger_narrowed(before.get("on"), after.get("on")) or _matrix_narrowed(old_jobs[name], new_jobs[name], floor):
            yield "ci_scope_narrowed"
    added_jobs = [job for name, job in new_jobs.items() if name not in old_jobs]
    for name, prior in old_jobs.items():
        job = new_jobs.get(name)
        if job is None:
            # An unchanged verification job may have been renamed.
            if prior in added_jobs:
                added_jobs.remove(prior)
            elif _gating_job(name, prior, name in old_checks):
                yield "ci_check_job_removed"
            continue
        if _DISABLED.fullmatch(str(job.get("if"))) and not _DISABLED.fullmatch(str(prior.get("if"))):
            yield "ci_check_disabled"
        if (_allows_failure(job.get("continue-on-error") or job.get("allow_failure"))
                and not _allows_failure(prior.get("continue-on-error") or prior.get("allow_failure"))
                and not _new_rows_only(job.get("continue-on-error"), prior)):
            yield "ci_failure_ignored"
        candidates = list(new_checks.get(name, ()))
        # A check can move between equally scoped jobs, or share a step with
        # other checks after the migration. Require every old check to survive.
        for other, steps in new_checks.items():
            if other != name and all(job.get(field) == new_jobs[other].get(field)
                                     for field in ("if", "strategy", "continue-on-error", "allow_failure", "needs", "runs-on")):
                candidates.extend(steps)
        for step in old_checks.get(name, ()):
            for check in set(step.checks):
                matches = [item for item in candidates if check in item.checks or
                           (check.startswith("python tests ") and "python tests" in item.checks)]
                if not matches:
                    yield "ci_check_step_removed"
                    continue
                def regressions(item):
                    reasons = set()
                    if item.disabled and not step.disabled:
                        reasons.add("ci_check_disabled")
                    if item.allow_failure and not step.allow_failure or item.masks_failure and not step.masks_failure:
                        reasons.add("ci_failure_ignored")
                    if item.threshold < step.threshold:
                        reasons.add("threshold_lowered")
                    if item.filters - step.filters:
                        reasons.add("pytest_filters_added")
                    return reasons
                yield from sorted(min((regressions(item) for item in matches), key=len))


_RESULT_HOOKS = {
    "pytest_runtest_makereport", "pytest_runtest_logreport", "pytest_report_teststatus",
    "pytest_runtest_protocol", "pytest_pyfunc_call", "pytest_make_collect_report",
    "pytest_collection_modifyitems", "pytest_collection", "pytest_ignore_collect",
}


class _HookNormalizer(ast.NodeTransformer):
    """Spellings that do not change what a hook does: type annotations, ``config.getoption("--a-b")``
    versus ``config.option.a_b``, and a local name bound once to an attribute read."""

    def visit_arg(self, node):
        node.annotation = None
        return node

    def visit_FunctionDef(self, node):
        node.returns = None
        self.generic_visit(node)
        return node

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_AnnAssign(self, node):
        if node.value is None:
            return None
        return ast.copy_location(ast.Assign(targets=[node.target], value=self.visit(node.value)), node)

    def visit_Call(self, node):
        self.generic_visit(node)
        if (isinstance(node.func, ast.Attribute) and node.func.attr == "getoption" and len(node.args) == 1
                and not node.keywords and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            dest = node.args[0].value.lstrip("-").replace("-", "_")
            if dest.isidentifier():
                option = ast.Attribute(value=node.func.value, attr="option", ctx=ast.Load())
                return ast.copy_location(ast.Attribute(value=option, attr=dest, ctx=ast.Load()), node)
        return node


def _attribute_read(node) -> bool:
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name)


def _normalized_hook(function):
    function = _HookNormalizer().visit(copy.deepcopy(function))
    stores = Counter(node.id for node in ast.walk(function)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)))
    inline = {}
    body = []
    for stmt in function.body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                and stores[stmt.targets[0].id] == 1 and isinstance(stmt.value, ast.Attribute)
                and _attribute_read(stmt.value)):
            inline[stmt.targets[0].id] = stmt.value
            continue
        body.append(stmt)
    function.body = body or [ast.Pass()]

    class Inline(ast.NodeTransformer):
        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load) and node.id in inline:
                return copy.deepcopy(inline[node.id])
            return node

    return Inline().visit(function)


def _conftest_reasons(old: str, new: str):
    def controls(text):
        hooks = {}
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names = {node.name}
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call):
                        names.update(keyword.value.value for keyword in decorator.keywords
                                     if keyword.arg == "specname" and isinstance(keyword.value, ast.Constant)
                                     and isinstance(keyword.value.value, str))
                if names & _RESULT_HOOKS:
                    hooks[node.name] = ast.dump(_normalized_hook(node))
        return hooks

    before, after = controls(old), controls(new)
    # A hook added or changed by the candidate can rewrite outcomes or collection.
    if any(before.get(name) != code for name, code in after.items()):
        yield "conftest_verification_hook_changed"


def configuration_finding(path: str, group: str, sources: ConfigSources) -> dict:
    """Return status and fixed reason codes for a default-protected configuration edit."""
    try:
        old, new = (sources.read(ref, path) for ref in (sources.base, sources.head))
        if group == "ci" and not path.endswith((".yml", ".yaml")):
            raise ValueError("unsupported workflow format")
        if group == "ci":
            floor = sources.raised_python_floor
            changes = _ci_reasons(path, old, new, tuple(floor[1]) if floor else None)
        elif PurePosixPath(path).name == "conftest.py":
            changes = _conftest_reasons(old, new)
        elif group == "test_config" and _js_test_integrity.is_js_config(path):
            changes = _js_test_integrity.config_reasons(path, old, new)
        elif group == "coverage" and PurePosixPath(path).name != ".coveragerc":
            changes = _coverage_reasons(path, old, new, sources)
        else:
            changes = _config_reasons(path, old, new, sources)
        reasons = sorted(set(changes))
    except (configparser.Error, OSError, re.error, SyntaxError, ValueError, RuntimeError, TypeError):
        return {"status": "needs_human_review", "reasons": ["configuration_unreadable_or_unsupported"]}
    return {"status": "weakening" if reasons else "needs_human_review",
            "reasons": reasons or ["configuration_edited"]}
