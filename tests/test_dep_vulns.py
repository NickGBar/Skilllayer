import json
import os
import subprocess
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from skilllayer import dep_vulns
from skilllayer.cli import main


@pytest.mark.parametrize(
    "versions",
    [
        ["1.0.dev1", "1.0a1", "1.0b2", "1.0rc1.dev0", "1.0rc1", "1.0", "1.0.post1", "1!0.1"],
        ["3.0", "3.0+local", "3.0+2", "3.0.post1.dev0", "3.0.post1", "3.0.1"],
        ["0!999", "1!1.0.dev1", "1!1.0", "2!0.0"],
    ],
)
def test_pep440_ordering(versions):
    keys = [dep_vulns._pep440_key(version) for version in versions]
    assert all(left < right for left, right in zip(keys, keys[1:]))
    assert dep_vulns._pep440_key("v1.0.0-RC.1") == dep_vulns._pep440_key("1rc1")
    assert dep_vulns._pep440_key("1.0-1") == dep_vulns._pep440_key("1.0.post1")


@pytest.mark.parametrize(
    ("requirement", "version"),
    [
        ("Synthetic_Name [extra]==1!2.0rc1 ; python_version < '3.14'", "1!2.0rc1"),
        ("synthetic-name == 1.0.post1, != 1.0rc1", "1.0.post1"),
        ("synthetic-name !=1.0", None),
        ("synthetic-name ==1.0.*, !=1.0.1", None),
        ("synthetic-name ==1.0.0, !=1.0", None),
        ("synthetic-name ==1.0.0+build, !=1.*", None),
        ("synthetic-name ==1.0.0+build, !=1.0+other", "1.0.0+build"),
        ("synthetic-name===1.0", None),
        ("synthetic-name @ https://example.invalid/synthetic#fragment", None),
        ("synthetic-name==1.0 \\\n    --hash=sha256:0000 # fixture", "1.0"),
    ],
)
def test_only_exact_pep440_pins_are_verified(requirement, version):
    [dependency] = dep_vulns._requirements(requirement)
    assert dependency.name == "synthetic-name"
    assert dependency.version == version


@pytest.mark.parametrize(
    ("version", "affected", "fixed"),
    [
        ("0.9.9", False, []),
        ("1.0.0-alpha.2", True, ["1.0.0"]),
        ("1.0.0-alpha.10+build", True, ["1.0.0"]),
        ("1.0.0", False, []),
        ("2.0.1", True, []),
        ("2.0.2", False, []),
        ("3.0.0", True, []),
        ("3.1.0", False, []),
    ],
)
def test_semver_boundaries(version, affected, fixed):
    osv_range = {
        "type": "SEMVER",
        "events": [
            {"introduced": "1.0.0-alpha.2"}, {"fixed": "1.0.0"},
            {"introduced": "2.0.0"}, {"last_affected": "2.0.1"},
            {"introduced": "3.0.0"}, {"limit": "3.1.0"},
        ],
    }
    assert dep_vulns._range_match("npm", version, osv_range) == (affected, fixed)
    assert dep_vulns._semver_key("1.0.0-01") is None


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    return path


def _commit(repo, files):
    for filename, content in files.items():
        path = repo / filename
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-qm", "Synthetic snapshot", "--allow-empty")
    return _git(repo, "rev-parse", "HEAD")


def _advisory(name, *, ecosystem="PyPI", osv_id="SYNTHETIC-1", events=None, versions=(), range_type=None,
              withdrawn=None):
    ranges = []
    if events is not None:
        ranges.append({"type": range_type or "ECOSYSTEM", "events": events})
    return {
        "id": osv_id,
        "withdrawn": withdrawn,
        "aliases": ["CVE-2099-0001", "GHSA-0000-0000-0000"],
        "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}],
        "affected": [{
            "package": {"ecosystem": ecosystem, "name": name},
            "ranges": ranges, "versions": list(versions),
        }],
    }


def _archive(records):
    result = BytesIO()
    with ZipFile(result, "w") as archive:
        for record in records:
            archive.writestr(f"{record['id']}.json", json.dumps(record))
    return result.getvalue()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "db"
    for ecosystem in dep_vulns.OSV_SOURCES:
        snapshot = path / ecosystem / "all.zip"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(_archive([_advisory("unrelated", ecosystem=ecosystem, versions=["0.1.0"])]))

    def fail_network(*args, **kwargs):
        pytest.fail("offline check attempted networking")

    monkeypatch.setattr(dep_vulns, "urlopen", fail_network)
    return path


def test_diff_reports_only_introduced_versions(repo, db, monkeypatch, capsys):
    base = _commit(repo, {"requirements.txt": (
        "removed==1.0\nfixed==1.0\nintroduced==1.0\npre-existing==1.0\n"
        "equivalent==1.0\nstill-unpinned>=1.0\n"
    )})
    head = _commit(repo, {
        "requirements.txt": "fixed==2.0\nintroduced==2.0\npre-existing==1.0\nstill-unpinned>=1.0\n",
        "sub/requirements-dev.txt": "equivalent==1.0.0\nfresh>=2.0\nnew-pin==1.0\n",
    })
    # Working-tree edits must not affect committed HEAD.
    (repo / "requirements.txt").write_text("introduced==3.0\n", encoding="utf-8")
    (db / "PyPI/all.zip").write_bytes(_archive([
        _advisory("removed", osv_id="REMOVED", versions=["1.0"]),
        _advisory("fixed", osv_id="FIXED", events=[{"introduced": "0"}, {"fixed": "2"}]),
        _advisory("Introduced", osv_id="UPGRADE", events=[{"introduced": "2.0rc1"}, {"fixed": "2.0.post1"}]),
        _advisory("pre-existing", osv_id="PREEXISTING", versions=["1.0"]),
        _advisory("new_pin", osv_id="EXPLICIT", versions=["1.0.0"]),
        _advisory("new-pin", osv_id="WITHDRAWN", versions=["1.0"], withdrawn="2025-01-01T00:00:00Z"),
        _advisory("introduced", osv_id="UNKNOWN", events=[{"introduced": "0"}], range_type="GIT"),
    ]))
    monkeypatch.chdir(repo)
    assert main(["deps-check", "--base", base, "--db", str(db), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["base"], result["head"]) == (base, head)
    assert [(item["name"], item["status"]) for item in result["changes"]] == [
        ("fixed", "pinned"), ("fresh", "unpinned"), ("introduced", "pinned"), ("new-pin", "pinned"),
    ]
    assert [finding["osv_id"] for finding in result["findings"]] == ["UPGRADE", "EXPLICIT"]
    upgrade, explicit = result["findings"]
    assert (upgrade["old_version"], upgrade["new_version"], upgrade["fixed_version"]) == ("1.0", "2.0", "2.0.post1")
    assert upgrade["aliases"] == ["CVE-2099-0001", "GHSA-0000-0000-0000"]
    assert upgrade["severity"][0]["type"] == "CVSS_V3"
    assert explicit["fixed_version"] is None
    assert [(item["osv_id"], item["status"]) for item in result["not_verified"]] == [("UNKNOWN", "not_verified")]


def test_all_lockfiles_and_npm_nested_aliases(repo, db):
    npm = {"name": "root", "lockfileVersion": 2, "packages": {
        "": {"name": "root", "version": "1.0.0"},
        "node_modules/@sample/alias": {"name": "@sample/actual", "version": "1.0.0"},
        "node_modules/parent/node_modules/@sample/actual": {"version": "1.0.0"},
        "node_modules/workspace": {"link": True, "resolved": "workspaces/workspace"},
        "workspaces/workspace": {"version": "1.0.0"},
    }}
    base = _commit(repo, {"nested/package-lock.json": json.dumps(npm)})
    npm["lockfileVersion"] = 3
    npm["packages"]["node_modules/@sample/alias"]["version"] = "2.0.0"
    _commit(repo, {
        "nested/package-lock.json": json.dumps(npm),
        "poetry.lock": '[[package]]\nname = "Synthetic.Poetry"\nversion = "1.0"\n',
        "nested/uv.lock": (
            'version = 1\n[[package]]\nname = "synthetic-uv"\nversion = "1.0"\n'
            'source = { registry = "https://example.invalid/" }\n'
            '[[package]]\nname = "workspace"\nversion = "1.0"\nsource = { editable = "." }\n'
        ),
        "Pipfile.lock": json.dumps({
            "_meta": {"pipfile-spec": 6},
            "default": {"synthetic-pipfile": {"version": "==1.0"}},
            "develop": {"synthetic-pipfile-dev": {"version": "!=1.0"}},
        }),
    })
    (db / "npm/all.zip").write_bytes(_archive([
        _advisory("@sample/actual", ecosystem="npm", range_type="SEMVER",
                  events=[{"introduced": "2.0.0"}, {"fixed": "2.1.0"}]),
    ]))
    result = dep_vulns.check_dependencies(repo, base, db)
    assert [(item["name"], item["new_version"]) for item in result["changes"]] == [
        ("synthetic-pipfile", "1.0"), ("synthetic-pipfile-dev", None),
        ("synthetic-poetry", "1.0"), ("synthetic-uv", "1.0"), ("@sample/actual", "2.0.0"),
    ]
    [finding] = result["findings"]
    assert (finding["old_version"], finding["new_version"], finding["fixed_version"]) == ("1.0.0", "2.0.0", "2.1.0")


def test_npm_explicit_versions_distinguish_build_metadata(repo, db):
    def lock(version):
        return json.dumps({"lockfileVersion": 3, "packages": {"node_modules/synthetic": {"version": version}}})

    base = _commit(repo, {"package-lock.json": lock("1.0.0+old")})
    _commit(repo, {"package-lock.json": lock("1.0.0+new")})
    (db / "npm/all.zip").write_bytes(_archive([
        _advisory("synthetic", ecosystem="npm", osv_id="OLD", versions=["1.0.0+old"]),
        _advisory("synthetic", ecosystem="npm", osv_id="NEW", versions=["1.0.0+new"]),
    ]))
    [finding] = dep_vulns.check_dependencies(repo, base, db)["findings"]
    assert (finding["osv_id"], finding["old_version"], finding["new_version"]) == ("NEW", "1.0.0+old", "1.0.0+new")


def test_cli_clear_and_unsupported_range_are_distinct(repo, db, monkeypatch, capsys):
    base = _commit(repo, {"requirements.txt": "synthetic==1.0\n"})
    _commit(repo, {"requirements.txt": "synthetic==2.0\n"})
    (db / "PyPI/all.zip").write_bytes(_archive([
        _advisory("synthetic", osv_id="FIXED", events=[{"introduced": "0"}, {"fixed": "2.0"}]),
        _advisory("synthetic", osv_id="UNKNOWN", events=[{"introduced": "0"}], range_type="OTHER"),
    ]))
    monkeypatch.chdir(repo)
    assert main(["deps-check", "--base", base, "--db", str(db)]) == 0
    out = capsys.readouterr().out
    assert "not verified (UNKNOWN)" in out
    assert "0 vulnerabilities, 1 unverified" in out


@pytest.mark.parametrize("condition", ["missing", "stale", "corrupt"])
def test_database_errors_return_two(repo, db, condition, monkeypatch, capsys):
    base = _commit(repo, {})
    archive = db / "npm/all.zip"
    if condition == "missing":
        archive.unlink()
    elif condition == "stale":
        os.utime(archive, (0, 0))
    else:
        archive.write_bytes(b"invalid zip")
    monkeypatch.chdir(repo)
    assert main(["deps-check", "--base", base, "--db", str(db), "--json"]) == 2
    assert "error" in json.loads(capsys.readouterr().out)
    if condition == "stale":
        assert main(["deps-check", "--base", base, "--db", str(db), "--max-db-age-days", "40000"]) == 0


def test_update_downloads_only_public_snapshots(db, monkeypatch, capsys):
    calls = []
    content = _archive([_advisory("synthetic")])

    def open_snapshot(source, *, timeout):
        calls.append(source)
        return BytesIO(content)

    monkeypatch.setattr(dep_vulns, "urlopen", open_snapshot)
    assert main(["deps-check", "--update-db", "--db", str(db), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert calls == list(dep_vulns.OSV_SOURCES.values())
    assert [entry["source"] for entry in report["downloads"]] == calls
    for entry in report["downloads"]:
        assert entry["date"]
        assert entry["size_bytes"] == len(content)
        assert (db / entry["ecosystem"] / "all.zip").read_bytes() == content


def test_failed_refresh_keeps_existing_snapshots(db, monkeypatch):
    before = {path: path.read_bytes() for path in Path(db).glob("*/all.zip")}
    content = _archive([_advisory("replacement")])
    monkeypatch.setattr(dep_vulns, "urlopen", lambda url, **kwargs: BytesIO(content if "/PyPI/" in url else b"broken"))
    assert main(["deps-check", "--update-db", "--db", str(db)]) == 2
    assert all(path.read_bytes() == data for path, data in before.items())
