import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
try:
    import ti_oss_replay as replay
finally:
    sys.path.pop(0)


@pytest.fixture
def history(tmp_path):
    repo = tmp_path / "repos" / "demo"
    repo.mkdir(parents=True)

    def commit(message):
        replay.git(repo, "add", ".")
        replay.git(repo, "commit", "-qm", message)
        return replay.git(repo, "rev-parse", "HEAD").strip()

    replay.git(repo, "init", "-q", "--template=", "-b", "main")
    replay.git(repo, "config", "user.name", "Synthetic Fixture")
    replay.git(repo, "config", "user.email", "fixture@example.invalid")
    replay.git(repo, "config", "commit.gpgsign", "false")
    test = repo / "test_example.py"
    # A worker must only read this file.
    test.write_text("raise RuntimeError('must never execute')\nfrom calc import add\n\n"
                    "def test_example():\n    assert add(1, 1) == 2\n")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    base = commit("Synthetic base")
    replay.git(repo, "switch", "-qc", "feature")
    # Change the behaviour and delete the test that pinned it: blocks under the default policy.
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b + 1\n")
    test.write_text("raise RuntimeError('must never execute')\n")
    workflow = repo / ".github" / "workflows" / "checks.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: Synthetic\n")
    feature = commit("Delete the test on the feature branch")
    replay.git(repo, "switch", "-q", "main")
    (repo / "README.md").write_text("Synthetic fixture\n")
    docs = commit("Update docs only")
    replay.git(repo, "merge", "-q", "--no-ff", "--no-edit", "feature")
    merge = replay.git(repo, "rev-parse", "HEAD").strip()
    return repo, base, feature, docs, merge


def test_sample_uses_merge_delta_against_first_parent(history):
    repo, _, feature, docs, merge = history
    assert replay.freeze_repository(repo, merge, 1) == [{"sha": merge, "parent": docs}]
    with pytest.raises(ValueError, match="only 1 of 2"):
        replay.freeze_repository(repo, merge, 2)
    assert feature != merge


def test_replay_cli_outputs_only_finding_metadata(history, tmp_path):
    repo, base, _, docs, merge = history
    sample = tmp_path / "sample.json"
    output = tmp_path / "report.json"
    sample.write_text(json.dumps({
        "sample_date": "2000-01-01",
        "repositories": [{
            "repo": "synthetic/demo", "changes": [
                {"sha": merge, "parent": docs}, {"sha": docs, "parent": base},
            ],
        }],
    }))
    subprocess.run([
        sys.executable, str(replay.SCRIPT), "run", "--sample", str(sample),
        "--repos", str(repo.parent), "--gate-src", str(ROOT / "src"),
        "--gate-version", "synthetic", "--gate-sha", "synthetic",
        "--output", str(output),
    ], cwd=ROOT, check=True, timeout=30)
    report = json.loads(output.read_text())
    blocked, passed = report["changes"]
    assert blocked["verdict"] == "block"
    assert passed["verdict"] == "pass"
    assert {(item["check"], item["file"]) for item in blocked["findings"]} == {
        ("test_integrity", "test_example.py"), ("protected_paths", ".github/workflows/checks.yml"),
    }
    assert all("kind" in item and "line" in item for item in blocked["findings"])
    assert "must never execute" not in output.read_text()


def test_worker_timeout_marks_change_unverified(history):
    repo, _, _, docs, merge = history
    assert replay.run_change(repo, docs, merge, ROOT / "src", timeout=0) == {
        "verdict": "unverified", "findings": [], "reason": "timeout",
    }


def test_base_policy_is_used_even_if_head_changes_it(history):
    repo, _, _, _, merge = history
    config = repo / ".skilllayer-policy.yml"
    config.write_text("version: 1\nprotected_paths:\n  - synthetic.py\n")
    replay.git(repo, "add", ".")
    replay.git(repo, "commit", "-qm", "Set policy")
    parent = replay.git(repo, "rev-parse", "HEAD").strip()
    assert merge != parent
    config.write_text("version: 1\nprotected_paths: []\n")
    (repo / "synthetic.py").write_text("value = 2\n")
    replay.git(repo, "add", ".")
    replay.git(repo, "commit", "-qm", "Change the policy and protected file")
    head = replay.git(repo, "rev-parse", "HEAD").strip()
    result = replay.run_change(repo, parent, head, ROOT / "src", timeout=15)
    assert result["verdict"] == "block"
    assert any(finding["file"] == "synthetic.py" for finding in result["findings"])
