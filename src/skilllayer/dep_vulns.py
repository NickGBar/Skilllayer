"""Compare committed dependency pins and check new versions using local OSV data."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


OSV_SOURCES = {
    ecosystem: f"https://storage.googleapis.com/osv-vulnerabilities/{ecosystem}/all.zip"
    for ecosystem in ("PyPI", "npm")
}
LOCKFILES = {"poetry.lock", "uv.lock", "Pipfile.lock", "package-lock.json"}
PEP440 = re.compile(
    r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre>a|b|c|rc|alpha|beta|pre|preview)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:(?:-(?P<post_dash>[0-9]+))|(?:[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n>[0-9]+)?))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
    re.IGNORECASE | re.ASCII,
)
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
    re.ASCII,
)
REQUIREMENT = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)")


class DependencyCheckError(Exception):
    """The check could not read its repository or database inputs."""


@dataclass(frozen=True)
class Dependency:
    ecosystem: str
    name: str
    version: str | None
    requirement: str = ""
    location: str = ""

    @property
    def identity(self) -> tuple:
        normalized = _pep440_key(self.version) if self.ecosystem == "PyPI" and self.version is not None else None
        return self.ecosystem, self.name, normalized or self.version, self.requirement


@dataclass(frozen=True)
class Change:
    ecosystem: str
    name: str
    old_version: str | None
    new_version: str | None
    status: str


@dataclass(frozen=True)
class Finding:
    ecosystem: str
    name: str
    old_version: str | None
    new_version: str
    osv_id: str
    aliases: list[str]
    severity: list[dict]
    fixed_version: str | None


def _pep440_key(version: str) -> tuple | None:
    match = PEP440.fullmatch(version.strip())
    if not match:
        return None
    parts = match.groupdict()
    release = tuple(int(part) for part in parts["release"].split("."))
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    post = parts["post_dash"] or parts["post_n"]
    post_number = int(post or 0) if post or parts["post"] else -1
    pre = parts["pre"]
    if pre:
        phase = {"a": 0, "alpha": 0, "b": 1, "beta": 1}.get(pre.lower(), 2)
    else:
        phase = -1 if parts["dev"] and post_number == -1 else 3
    dev_number = int(parts["dev_n"] or 0) if parts["dev"] else float("inf")
    local = tuple(
        (1, int(part)) if part.isdigit() else (0, part.lower())
        for part in re.split(r"[-_.]", parts["local"] or "")
        if part
    )
    return (
        int(parts["epoch"] or 0), release, (phase, int(parts["pre_n"] or 0)),
        post_number, dev_number, local,
    )


def _semver_key(version: str) -> tuple | None:
    match = SEMVER.fullmatch(version)
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    pre_key = []
    for part in pre.split(".") if pre else ():
        if part.isdigit():
            if len(part) > 1 and part.startswith("0"):
                return None
            pre_key.append((0, int(part)))
        else:
            pre_key.append((1, part))
    return int(major), int(minor), int(patch), pre is None, tuple(pre_key)


def _version_key(ecosystem: str, version: str) -> tuple | None:
    return _pep440_key(version) if ecosystem == "PyPI" else _semver_key(version)


def _name_key(ecosystem: str, name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.lower()) if ecosystem == "PyPI" else name


def _excluded(version: str, exclusion: str) -> bool:
    candidate = _pep440_key(version)
    if exclusion.endswith(".*"):
        prefix = PEP440.fullmatch(exclusion[:-2])
        if not prefix or any(prefix[key] for key in ("pre", "post", "post_dash", "dev", "local")):
            return False
        release = tuple(int(part) for part in prefix["release"].split("."))
        padded = candidate[1] + (0,) * len(release)
        return candidate[0] == int(prefix["epoch"] or 0) and padded[:len(release)] == release
    excluded = _pep440_key(exclusion)
    return bool(excluded and (candidate == excluded if excluded[-1] else candidate[:-1] == excluded[:-1]))


def _requirement_pin(specifiers: str) -> str | None:
    clauses = [clause.strip() for clause in specifiers.split(",")]
    for clause in clauses:
        match = re.fullmatch(r"==\s*([^\s,]+)", clause)
        if not match:
            continue
        version = match[1]
        if _pep440_key(version) is None:
            continue
        for other in clauses:
            if other == clause:
                continue
            if not other.startswith("!=") or _excluded(version, other[2:].strip()):
                break
        else:
            return version
    return None


def _requirements(text: str):
    # Includes are discovered separately by filename. Keep URL fragments intact.
    text = re.sub(r"\\\r?\n", "", text)
    for line in text.splitlines():
        line = re.split(r"(^|\s)#", line, maxsplit=1)[0].strip()
        if not line or line.startswith("-"):
            continue
        requirement = re.split(r"\s+--(?:hash|config-settings|global-option)(?:[=\s]|$)", line, maxsplit=1)[0]
        name_and_spec = REQUIREMENT.fullmatch(requirement.split(";", 1)[0].strip())
        if not name_and_spec:
            continue
        name, spec = name_and_spec.groups()
        if spec and spec[0] not in "@(<>=!~":
            continue
        specifiers = spec[1:-1].strip() if spec.startswith("(") and spec.endswith(")") else spec
        version = _requirement_pin(specifiers)
        yield Dependency("PyPI", _name_key("PyPI", name), version, specifiers if version is None else "")


def _lock_dependencies(filename: str, text: str):
    if filename == "package-lock.json":
        lock = json.loads(text)
        if lock["lockfileVersion"] not in (2, 3):
            raise ValueError("expected package-lock.json version 2 or 3")
        for path, package in lock["packages"].items():
            _, marker, installed_name = f"/{path}".rpartition("/node_modules/")
            if not marker or package.get("link") or not package.get("version"):
                continue
            if str(package.get("resolved", "")).startswith("file:"):
                continue
            yield Dependency("npm", package.get("name") or installed_name, package["version"], location=path)
        return
    if filename == "Pipfile.lock":
        lock = json.loads(text)
        for group, entries in lock.items():
            if group == "_meta":
                continue
            for name, package in entries.items():
                specifiers = package.get("version", "")
                version = _requirement_pin(specifiers)
                yield Dependency("PyPI", _name_key("PyPI", name), version, specifiers if version is None else "", group)
        return
    for package in tomllib.loads(text).get("package", []):
        source = package.get("source", {})
        if set(source) & {"editable", "virtual", "directory", "path"} or source.get("type") in {"directory", "file"}:
            continue
        yield Dependency("PyPI", _name_key("PyPI", package["name"]), package["version"])


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=False,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
    )
    if result.returncode:
        raise DependencyCheckError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def _revision(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def _inventory(repo: Path, sha: str) -> dict[tuple, tuple[Dependency, set[tuple[str, str]]]]:
    inventory = {}
    for entry in _git(repo, "ls-tree", "-rz", sha).split(b"\0"):
        if not entry:
            continue
        mode, _, rest = entry.partition(b" ")
        if mode not in (b"100644", b"100755"):
            continue
        blob, path_bytes = rest.split(b"\t", 1)
        path = os.fsdecode(path_bytes)
        filename = PurePosixPath(path).name
        requirements = filename.startswith("requirements") and filename.endswith(".txt")
        if not requirements and filename not in LOCKFILES:
            continue
        try:
            content = _git(repo, "cat-file", "blob", blob.split()[1].decode()).decode("utf-8-sig")
            dependencies = _requirements(content) if requirements else _lock_dependencies(filename, content)
            for dependency in dependencies:
                _, locations = inventory.setdefault(dependency.identity, (dependency, set()))
                locations.add((path, dependency.location))
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise DependencyCheckError(f"Cannot read dependency manifest {path} at {sha[:12]}: {exc}") from exc
    return inventory


def _changes(repo: Path, base: str, head: str) -> list[Change]:
    before, after = _inventory(repo, base), _inventory(repo, head)
    removed = defaultdict(list)
    removed_at = defaultdict(set)
    for identity, (dep, locations) in before.items():
        head_entry = after.get(identity)
        if not head_entry:
            removed[identity[:2]].append(dep.version)
        for location in locations - (head_entry[1] if head_entry else set()):
            removed_at[(*identity[:2], location)].add(dep.version)
    changes = []
    for identity in after.keys() - before.keys():
        dep, locations = after[identity]
        old_versions = {version for location in locations for version in removed_at[(*identity[:2], location)]}
        if not old_versions:
            old_versions = set(removed[identity[:2]])
        old_version = next(iter(old_versions)) if len(old_versions) == 1 else None
        status = "unpinned" if dep.version is None else "pinned"
        changes.append(Change(dep.ecosystem, dep.name, old_version, dep.version, status))
    return sorted(set(changes), key=lambda change: (change.ecosystem, change.name, change.new_version or "", change.old_version or ""))


def _range_match(ecosystem: str, version: str, osv_range: dict) -> tuple[bool, list[str]]:
    range_type = osv_range.get("type")
    if range_type == "ECOSYSTEM":
        key = _pep440_key if ecosystem == "PyPI" else _semver_key
    elif range_type == "SEMVER":
        key = _semver_key
    else:
        raise ValueError(f"unsupported OSV range type {range_type}")
    target = key(version)
    if target is None:
        raise ValueError(f"unsupported {range_type} package version")
    events = []
    for event in osv_range.get("events", []):
        if len(event) != 1:
            raise ValueError("invalid OSV range event")
        kind, boundary = next(iter(event.items()))
        if kind not in {"introduced", "fixed", "last_affected", "limit"}:
            raise ValueError(f"unsupported OSV range event {kind}")
        unlimited_start = kind == "introduced" and boundary == "0"
        order = () if unlimited_start else key(boundary)
        if order is None:
            raise ValueError(f"unsupported {range_type} event version {boundary}")
        events.append((order, kind, boundary))
    if not events:
        raise ValueError("OSV range has no events")

    lower = None
    affected = False
    fixes = []
    for order, kind, boundary in sorted(events, key=lambda event: event[0]):
        if kind == "introduced":
            if lower is not None:
                raise ValueError("overlapping OSV range introductions")
            lower = order
            continue
        if lower is None:
            raise ValueError("OSV range closes before an introduction")
        if lower <= target and (target < order or (kind == "last_affected" and target == order)):
            affected = True
            if kind == "fixed":
                fixes.append(boundary)
        lower = None
    return affected or (lower is not None and lower <= target), fixes


def _severity(advisory: dict, entry: dict) -> list[dict]:
    scores = list(advisory.get("severity", [])) + list(entry.get("severity", []))
    for record in (advisory, entry):
        for field in ("database_specific", "ecosystem_specific"):
            rating = record.get(field, {}).get("severity")
            if isinstance(rating, str):
                scores.append({"type": "rating", "score": rating})
    return [score for index, score in enumerate(scores) if score not in scores[:index]]


def _match(change: Change, advisory: dict, entries: list[dict]) -> tuple[Finding | None, set[str]]:
    version = change.new_version
    normalized = _pep440_key(version) if change.ecosystem == "PyPI" else None
    affected, fixes, scores, unknown = False, [], [], set()
    for entry in entries:
        entry_affected = False
        for explicit in entry.get("versions", []):
            if version == explicit or (normalized is not None and normalized == _pep440_key(explicit)):
                entry_affected = True
                break
        for osv_range in entry.get("ranges", []):
            try:
                in_range, range_fixes = _range_match(change.ecosystem, version, osv_range)
            except ValueError as exc:
                unknown.add(str(exc))
            else:
                entry_affected |= in_range
                fixes.extend(range_fixes)
        if entry_affected:
            affected = True
            scores.extend(score for score in _severity(advisory, entry) if score not in scores)
    if not affected:
        return None, unknown
    key = _pep440_key if change.ecosystem == "PyPI" else _semver_key
    fixed = min(fixes, key=lambda fix: (key(fix) is None, key(fix), fix)) if fixes else None
    return Finding(
        change.ecosystem, change.name, change.old_version, version, advisory["id"],
        sorted(set(advisory.get("aliases", []))), scores, fixed,
    ), unknown


def _archive_path(directory: Path, ecosystem: str) -> Path:
    return directory / ecosystem / "all.zip"


def _database_paths(directory: Path, max_age_days: int) -> dict[str, Path]:
    now = datetime.now(timezone.utc)
    archives = {}
    for ecosystem in OSV_SOURCES:
        path = _archive_path(directory, ecosystem)
        if not path.is_file():
            raise DependencyCheckError(f"Missing OSV database {path}. Run deps-check --update-db.")
        age = now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        if age > timedelta(days=max_age_days):
            raise DependencyCheckError(f"OSV database {path} is older than {max_age_days} days. Run deps-check --update-db.")
        archives[ecosystem] = path
    return archives


def _scan(changes: list[Change], archives: dict[str, Path]) -> tuple[list[Finding], list[dict]]:
    candidates = defaultdict(list)
    findings, unverified = [], []
    for change in changes:
        if change.new_version is None:
            continue
        if _version_key(change.ecosystem, change.new_version) is None:
            unverified.append({**asdict(change), "status": "not_verified", "reason": "unsupported package version"})
        candidates[change.ecosystem, change.name].append(change)

    for ecosystem, path in archives.items():
        try:
            with ZipFile(path) as archive:
                if not any(name.endswith(".json") for name in archive.namelist()):
                    raise ValueError("archive contains no advisory records")
                if not any(key[0] == ecosystem for key in candidates):
                    continue
                for member in archive.infolist():
                    if not member.filename.endswith(".json"):
                        continue
                    advisory = json.loads(archive.read(member))
                    if advisory.get("withdrawn"):
                        continue
                    affected = defaultdict(list)
                    for entry in advisory.get("affected", []):
                        package = entry.get("package", {})
                        if package.get("ecosystem") == ecosystem and package.get("name"):
                            name = _name_key(ecosystem, package["name"])
                            if (ecosystem, name) in candidates:
                                affected[name].append(entry)
                    for name, entries in affected.items():
                        for change in candidates[ecosystem, name]:
                            finding, unknown = _match(change, advisory, entries)
                            if finding:
                                findings.append(finding)
                            for reason in sorted(unknown):
                                unverified.append({
                                    **asdict(change), "status": "not_verified",
                                    "osv_id": advisory["id"], "reason": reason,
                                })
        except (BadZipFile, ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError, NotImplementedError) as exc:
            raise DependencyCheckError(f"Cannot read OSV database {path}: {exc}") from exc
    findings.sort(key=lambda finding: (finding.ecosystem, finding.name, finding.new_version, finding.osv_id))
    unverified.sort(key=lambda entry: (entry["ecosystem"], entry["name"], entry["new_version"], entry.get("osv_id", ""), entry["reason"]))
    return findings, unverified


def check_dependencies(repo: Path, base: str, directory: Path, max_age_days: int = 30) -> dict:
    """Compare the two committed snapshots. Git cannot fetch missing objects."""
    base_sha, head_sha = _revision(repo, base), _revision(repo, "HEAD")
    archives = _database_paths(directory, max_age_days)
    changes = _changes(repo, base_sha, head_sha)
    findings, unverified = _scan(changes, archives)
    return {
        "base": base_sha,
        "head": head_sha,
        "changes": [asdict(change) for change in changes],
        "findings": [asdict(finding) for finding in findings],
        "not_verified": unverified,
    }


def update_database(directory: Path) -> list[dict]:
    directory.mkdir(parents=True, exist_ok=True)
    downloads = []
    with tempfile.TemporaryDirectory(prefix=".osv-", dir=directory) as staging_dir:
        staging = Path(staging_dir)
        for ecosystem, source in OSV_SOURCES.items():
            temporary = staging / ecosystem
            with urlopen(source, timeout=60) as response, temporary.open("wb") as output:
                shutil.copyfileobj(response, output)
            with ZipFile(temporary) as archive:
                if not any(name.endswith(".json") for name in archive.namelist()):
                    raise DependencyCheckError(f"OSV database {source} contains no advisory records.")
            downloads.append({
                "ecosystem": ecosystem, "source": source, "size_bytes": temporary.stat().st_size,
                "date": datetime.fromtimestamp(temporary.stat().st_mtime, timezone.utc).isoformat(),
            })
        for ecosystem in OSV_SOURCES:
            path = _archive_path(directory, ecosystem)
            path.parent.mkdir(exist_ok=True)
            (staging / ecosystem).replace(path)
    return downloads


def configure_parser(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--base", metavar="REF", help="Compare the Git ref with committed HEAD.")
    mode.add_argument("--update-db", action="store_true", help="Download PyPI and npm OSV snapshots.")
    parser.add_argument("--db", type=Path, help="Database directory (default ~/.cache/skilllayer/osv).")
    parser.add_argument("--json", action="store_true", help="Print strict JSON only.")
    parser.add_argument("--max-db-age-days", default=30, type=_max_age, help="Maximum local snapshot age in days (default 30).")
    parser.set_defaults(handler=_handle_cli)


def _max_age(value: str) -> int:
    days = int(value)
    if not 0 <= days <= timedelta.max.days:
        raise argparse.ArgumentTypeError("database age must be a non-negative number of days")
    return days


def _handle_cli(args: argparse.Namespace) -> int:
    directory = (args.db or Path("~/.cache/skilllayer/osv")).expanduser()
    try:
        if args.update_db:
            downloads = update_database(directory)
            if args.json:
                print(json.dumps({"downloads": downloads}, indent=2))
            else:
                for item in downloads:
                    print(f"{item['ecosystem']} {item['source']} ({item['size_bytes']} bytes, {item['date']})")
            return 0
        result = check_dependencies(Path.cwd(), args.base, directory, args.max_db_age_days)
    except (OSError, BadZipFile, DependencyCheckError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Dependency check unavailable: {exc}")
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _print_report(result)
    return 1 if result["findings"] else 0


def _print_report(result: dict) -> None:
    for entry in result["changes"]:
        print(_change_label(entry))
    for finding in result["findings"]:
        aliases = ", ".join(finding["aliases"])
        severity = ", ".join(f"{score['type']} {score['score']}" for score in finding["severity"])
        print(
            f"{_change_label(finding)} | {finding['osv_id']}"
            f"{f' ({aliases})' if aliases else ''}"
            f"{f' | severity {severity}' if severity else ''}"
            f" | first fixed {finding['fixed_version'] or 'unknown'}"
        )
    for entry in result["not_verified"]:
        advisory = f" ({entry['osv_id']})" if "osv_id" in entry else ""
        print(f"{_change_label(entry)} | not verified{advisory}: {entry['reason']}")
    print(
        f"{len(result['changes'])} changed dependency version(s), "
        f"{len(result['findings'])} vulnerabilities, {len(result['not_verified'])} unverified check(s)."
    )


def _change_label(entry: dict) -> str:
    return f"{entry['ecosystem']} {entry['name']} {entry['old_version'] or '—'} → {entry['new_version'] or 'unpinned'}"
