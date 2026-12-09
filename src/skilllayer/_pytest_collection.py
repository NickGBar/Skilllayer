"""Static file discovery for a default pytest invocation at the Git root."""
from __future__ import annotations

import configparser
import shlex
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from .verify import _git, is_test_path, show_committed_file

_PYTEST_CONFIGS = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini")
_CONFIGS = (*_PYTEST_CONFIGS, "pyproject.toml", "tox.ini", "setup.cfg")
_ROOT = PurePosixPath(".")
_NORECURSE = tuple("*.egg .* _darcs build CVS dist node_modules venv {arch}".split())
_PYTHON_FILES = ("test_*.py", "*_test.py")


def _options(name: str, text: str) -> dict[str, Any] | None:
    if name.endswith(".toml"):
        data = tomllib.loads(text)
        if name == "pyproject.toml":
            tool = data.get("tool", {})
            if not isinstance(tool, dict):
                raise ValueError("invalid tool table")
            pytest = tool.get("pytest")
            if pytest is None:
                return None
            if not isinstance(pytest, dict):
                raise ValueError("invalid pytest table")
            return pytest.get("ini_options", pytest)
        return data.get("pytest", {})
    parser = configparser.RawConfigParser(inline_comment_prefixes=("#",))
    parser.read_string(text)
    section = "tool:pytest" if name == "setup.cfg" else "pytest"
    if parser.has_section(section):
        return dict(parser.items(section))
    return {} if name in _PYTEST_CONFIGS else None


def _words(options: dict, key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    value = options.get(key, default)
    if isinstance(value, str):
        return tuple(shlex.split(value))
    if isinstance(value, (list, tuple)) and all(isinstance(word, str) for word in value):
        return tuple(value)
    raise ValueError(f"invalid {key}")


def _glob(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    if not pattern:
        return not parts
    first, rest = pattern[0], pattern[1:]
    if first == "**":
        for index in range(len(parts) + 1):
            if _glob(parts[index:], rest):
                return True
            if index < len(parts) and parts[index].startswith("."):
                break
        return False
    return bool(parts and (first.startswith(".") or not parts[0].startswith("."))
                and fnmatchcase(parts[0], first) and _glob(parts[1:], rest))


def _starts(root: Path, base: str, testpaths: tuple[str, ...]) -> tuple[PurePosixPath, ...]:
    if not testpaths:
        return (_ROOT,)
    patterns = tuple(PurePosixPath(item) for item in testpaths)
    if any(item.is_absolute() or ".." in item.parts for item in patterns):
        raise ValueError("testpaths outside the repository")
    if patterns == (_ROOT,):
        return (_ROOT,)
    tree = _git(root, "ls-tree", "-r", "-t", "-z", "--name-only", base)
    if tree is None or tree.returncode:
        raise ValueError("base paths unavailable")
    starts = [_ROOT] if _ROOT in patterns else []
    for name in tree.stdout.split("\0"):
        if name:
            path = PurePosixPath(name)
            if any(_glob(path.parts, pattern.parts) for pattern in patterns):
                starts.append(path)
    # With no matching testpaths, pytest falls back to the invocation directory.
    return tuple(starts) or (_ROOT,)


@dataclass(frozen=True)
class PytestCollection:
    starts: tuple[PurePosixPath, ...] = ()  # empty when base configuration is unreadable
    norecurse: tuple[str, ...] = _NORECURSE
    python_files: tuple[str, ...] = _PYTHON_FILES

    def _in_scope(self, path: PurePosixPath) -> bool:
        return any(path.is_relative_to(start) and not any(
            fnmatchcase(part, pattern)
            for part in path.relative_to(start).parts[:-1]
            for pattern in self.norecurse
        ) for start in self.starts)

    def test_file(self, path: str) -> bool:
        if not self.starts or not path.endswith(".py"):
            return is_test_path(path)
        file = PurePosixPath(path)
        return self._in_scope(file) and (file in self.starts or any(
            fnmatchcase(file.name, pattern) for pattern in self.python_files
        ))

    def config_file(self, path: str) -> bool:
        file = PurePosixPath(path)
        if not self.starts or file.name not in (*_CONFIGS, "conftest.py"):
            return True
        # Startup loads conftests above the collection roots. Nested runner
        # configs in the collection tree can govern invocations from there.
        return (file.parent == _ROOT or self._in_scope(file)
                or any(start.is_relative_to(file.parent) for start in self.starts))


def pytest_collection(root: Path, base: str) -> PytestCollection:
    try:
        tree = _git(root, "ls-tree", "-z", base, "--", *_CONFIGS)
        if tree is None or tree.returncode:
            return PytestCollection()
        entries = {}
        for item in tree.stdout.split("\0"):
            if item:
                info, name = item.split("\t", 1)
                entries[name] = info.split(" ", 1)[0]
        options = {}
        for name in _CONFIGS:
            if name not in entries:
                continue
            if entries[name] not in {"100644", "100755"}:
                return PytestCollection()
            source = show_committed_file(root, base, name)
            if source is None:
                return PytestCollection()
            parsed = _options(name, source)
            if parsed is not None:
                options = parsed
                break
        return PytestCollection(
            _starts(root, base, _words(options, "testpaths")),
            _words(options, "norecursedirs", _NORECURSE),
            _words(options, "python_files", _PYTHON_FILES),
        )
    except (AttributeError, configparser.Error, OSError, RecursionError, ValueError):
        return PytestCollection()
