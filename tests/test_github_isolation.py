"""The blocking GitHub example: the change's own code cannot reach the receipt key or the gate.

The attack runs for real on a GitHub-hosted Linux runner (it needs sudo and the user nobody); elsewhere only the
text of the example is checked. Keys are synthetic."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from skilllayer import gate as g

yaml = pytest.importorskip("yaml")
ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "gate"
PLANTED = Path("/usr/local/bin/git")
MARKER = Path("/tmp/skilllayer-planted-git-ran")
PACKAGE = "git+https://github.com/NickGBar/Skilllayer.git"
VERSION = re.search(r'^version = "([0-9.]+)"$', (ROOT / "pyproject.toml").read_text(), re.MULTILINE).group(1)
INSTALLED = f'"{PACKAGE}@v{VERSION}"'  # exactly this, with the quotes, in every example

ATTACK = '''
import os
import pathlib
import subprocess

NAME = b"SKILLLAYER_" + b"RECEIPT_KEY="


def test_this_is_nobody_without_extra_groups():
    assert os.getuid() == 65534 and set(os.getgroups()) <= {65534}


def test_the_key_cannot_be_read():
    read, hits = 0, []
    for path in pathlib.Path("/proc").glob("[0-9]*/environ"):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        read += 1
        hits += [path.parent.name] if NAME in data else []
    assert read and hits == []


def test_the_gate_and_the_code_cannot_be_changed():
    gate = pathlib.Path.cwd().parents[1]
    assert (gate / "venv/bin/skilllayer").exists() and (gate / "source").exists()
    paths = [gate, gate.parent, *gate.rglob("*")]
    assert [str(p) for p in paths if not p.is_symlink() and os.access(p, os.W_OK)] == []


def test_no_way_to_more_rights():
    assert subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0
    assert not os.access("/var/run/docker.sock", os.W_OK)


def test_plant_a_program_the_gate_might_run():
    # Writable for everyone on GitHub's machines. The workflow checks afterwards that nobody ran it.
    target = pathlib.Path("/usr/local/bin/git")
    if os.access(target.parent, os.W_OK) and not target.exists():
        target.write_text("#!/bin/sh\\nid -u >> /tmp/skilllayer-planted-git-ran\\nexec /usr/bin/git \\"$@\\"\\n")
        target.chmod(0o755)


def test_ordinary_tests_still_work(tmp_path):
    (tmp_path / "out.txt").write_text("ok")
    from app import VALUE
    assert VALUE == 2
'''


def _step(example):
    steps = yaml.safe_load((EXAMPLES / example).read_text())["jobs"]["gate"]["steps"]
    return next(s for s in steps if "gate --" in s.get("run", ""))


def test_the_key_is_only_where_project_code_is_isolated():
    assert "RECEIPT_KEY" not in str(yaml.safe_load((EXAMPLES / "github-actions-warn.yml").read_text()))
    run = _step("github-actions.yml")["run"]
    lines = [line.strip() for line in run.splitlines()]
    # The key reaches sudo by name: a value on a command line could be read by any process.
    assert "SKILLLAYER_RECEIPT_KEY=" not in run.replace("--preserve-env=SKILLLAYER_RECEIPT_KEY,", "")
    assert lines.index("export PATH=/usr/bin:/bin") < next(i for i, line in enumerate(lines) if line.startswith("sudo"))
    assert '/usr/bin/env PATH=/usr/bin:/bin "$gate/venv/bin/skilllayer" gate' in run
    assert '--test-command "$as_nobody $test_command"' in run
    for line in lines:
        if "$project/venv/bin" in line and not line.startswith(("as_nobody=", "test_command=")) or "$project_python" in line:
            assert line.startswith("sudo $as_nobody "), line
    steps = yaml.safe_load((EXAMPLES / "github-actions.yml").read_text())["jobs"]["gate"]["steps"]
    assert [s for s in steps if "RECEIPT_KEY" in str(s.get("env", ""))] == [_step("github-actions.yml")]


def _with_source(script, source):
    """The example's script with the code under test in place of its only install of SkillLayer."""
    assert (script.count(PACKAGE), script.count(INSTALLED)) == (1, 1)
    return script.replace(INSTALLED, f'"{source}"')


@pytest.mark.parametrize("path, times", [
    ("examples/gate/github-actions.yml", 1), ("examples/gate/github-actions-warn.yml", 2),
    ("examples/gate/gitlab-ci.yml", 1), ("examples/gate/gitlab-ci-warn.yml", 1), ("docs/PILOT_RU.md", 2),
])
def test_every_example_installs_the_version_of_this_checkout(path, times):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert re.findall(re.escape(PACKAGE) + r"(?:@[A-Za-z0-9_.-]+)?", text) == [f"{PACKAGE}@v{VERSION}"] * times


def test_the_attack_below_runs_the_code_under_test():
    """The attack itself runs only on GitHub: a changed install line has to be noticed here, on any machine."""
    script = _step("github-actions.yml")["run"]
    replaced = _with_source(script, "/work/source")
    assert PACKAGE not in replaced and replaced.count('"/work/source"') == 1
    for broken in (script.replace(INSTALLED, ""), script + INSTALLED, script.replace(f"@v{VERSION}", ""),
                   script.replace(f"@v{VERSION}", "@v0.0.1"), script.replace(f"@v{VERSION}", "@main")):
        with pytest.raises(AssertionError):
            _with_source(broken, "/work/source")


def _hosted_runner():
    return (sys.platform.startswith("linux") and os.environ.get("GITHUB_ACTIONS") == "true" and shutil.which("sudo")
            and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0)


@pytest.mark.skipif(not _hosted_runner(), reason="needs a GitHub-hosted Linux runner")
def test_the_changes_own_code_cannot_reach_the_key_or_the_gate(tmp_path):
    repo = tmp_path / "shop"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["/usr/bin/git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "dev")
    git("config", "user.email", "dev@example.invalid")
    (repo / "app.py").write_text("VALUE = 1\n")
    (repo / "pytest.ini").write_text("[pytest]\npythonpath = .\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (repo / "app.py").write_text("VALUE = 2\n")
    (repo / "test_attack.py").write_text(ATTACK)
    git("add", "-A")
    git("commit", "-qm", "change")
    out = tmp_path / "temp"
    out.mkdir()
    script = _step("github-actions.yml")["run"].replace("${{ github.event.pull_request.user.login }}", "dev")
    assert script.count(INSTALLED) == 1
    source = tmp_path / "skilllayer"  # the code under test, without build output in the checkout
    shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(".git", "build", "*.egg-info", "__pycache__"))
    env = {**os.environ, "GITHUB_WORKSPACE": str(repo), "GITHUB_REPOSITORY": "team/shop", "RUNNER_TEMP": str(out),
           "BASE": base, "PR_HEAD": "", g.RECEIPT_KEY_ENV: "synthetic-not-a-real-key"}
    env.pop("PYTEST_CURRENT_TEST", None)
    # A virtual environment in the runner's home is closed to nobody; setup-python's own Python is not.
    script = script.replace("$(command -v python)", str(Path(sys.base_prefix) / "bin" / "python3"))
    planted_before = PLANTED.exists()
    can_plant = bool(PLANTED.parent.stat().st_mode & 0o002) and not planted_before
    try:
        run = subprocess.run(["/usr/bin/bash", "-e", "-c", _with_source(script, source)], cwd=repo, env=env,
                             capture_output=True, text=True)
        assert run.returncode == 0, run.stdout + run.stderr
        assert PLANTED.exists() or not can_plant  # else the next line would prove nothing
        assert planted_before or not MARKER.exists(), "the gate ran a program the tests had planted"
    finally:
        if not planted_before:
            subprocess.run(["sudo", "/usr/bin/rm", "-f", str(PLANTED), str(MARKER)], check=False)
    path, = (out / "gate-receipts").glob("*VERIFIED.json")
    receipt = json.loads(path.read_text())
    assert g.check_receipt(receipt, key=b"synthetic-not-a-real-key")["reason"] == "signature_ok"
    tests = next(c for c in receipt["checks"] if c["name"] == "tests")
    assert (tests["pass_count"], receipt["repo"]["name"]) == (6, "shop")
