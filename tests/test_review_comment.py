import json
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

import pytest
import yaml

from skilllayer import _change_parts, _forge_comment as forge, diff_coverage, review_comment, review_map, review_packet
from skilllayer.cli import main
from skilllayer.gate import seal_receipt

BASE, HEAD, PR_HEAD = "a" * 40, "b" * 40, "c" * 40


def file(path, added=1, removed=0, kind="code"):
    return review_map.Changed(path, path, added, removed, "M", kind)


def inputs(*files):
    change = review_map.ReviewMap(list(files))
    change.order = [(f, 0, [], 0) for f in files if f.kind == "code"]
    return review_packet.PacketInputs(BASE, HEAD, BASE, change, None, None, "no_receipt", False)


def receipt(head, base, *checks, key=None):
    return seal_receipt({"kind": "skilllayer.gate", "base": {"sha": base}, "head": {"sha": head}, "merge_base": base,
                         "checks": [{"name": name, "status": status} for name, status in checks]}, key=key)


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    path = tmp_path / "items.py"
    path.write_text("ITEM = 0\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    path.write_text("ITEM = 1\n")
    git("commit", "-qam", "head")
    return tmp_path, base, git("rev-parse", "HEAD")


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_offline_shows_localized_short_comment_and_pr_sha(repo, lang, tmp_path, capsys):
    path, base, head = repo
    src = tmp_path / "gate.json"
    src.write_text(json.dumps(receipt(head, base, ("tests", "passed"), ("lint", "failed"), ("types", "not_run"))))
    report = tmp_path / "cov.lcov"
    report.write_text("SF:items.py\nDA:1,0\nend_of_record\n")
    out = tmp_path / "comment.md"
    assert main(["review-comment", "--repo", str(path), "--base", base, "--head", head, "--pr-head", PR_HEAD,
                 "--gate-receipt", str(src), "--lang", lang, "--coverage", str(report), "--output", str(out)]) == 0
    read = capsys.readouterr()
    assert read.out == out.read_text()
    assert read.err.count("\n") == 1
    lines = read.out.splitlines()
    assert lines[0] == forge.MARKER and PR_HEAD[:8] in lines[1] and head[:8] not in lines[1]
    assert "1" in lines[3] and "`lint`" in read.out and "`types`" in read.out and "`tests`" not in read.out
    assert "- `items.py`: 1 " in read.out
    words = (("пройдено 1", "Строки", "С чего начать", "подпись не подтверждены", "человек.")
             if lang == "ru" else ("passed 1", "Lines no test ran", "Where to start", "signature are not confirmed", "merging."))
    assert all(word in read.out for word in words)
    assert lines[-1].endswith(words[-1])
    assert "<details>" not in read.out


@pytest.mark.parametrize("case", ["signed", "unsigned", "required_signature", "wrong_key", "other_head",
                                  "other_base", "tampered", "missing", "broken"])
def test_receipt_validation(repo, case):
    path, base, head = repo
    source = path / "gate.json"
    key = b"synthetic" if case in ("signed", "required_signature", "wrong_key") else None
    rec = receipt(base if case == "other_head" else head, head if case == "other_base" else base,
                  ("probe", "failed"), key=key if case == "signed" else b"other" if case == "wrong_key" else None)
    if case == "tampered":
        rec["checks"][0]["name"] = "forged"
    source.write_text("{" if case == "broken" else json.dumps(rec))
    data = review_packet.load_inputs(path, base, head, None if case == "missing" else source, key=key)
    result = review_comment.render(data, "en")
    accepted = case in ("signed", "unsigned")
    assert result.interesting == accepted
    assert ("`probe`" in result.body) == accepted
    assert ("Checks are not confirmed." in result.body) != accepted
    assert ("Signature confirmed." in result.body) == (case == "signed")
    assert ("signature are not confirmed" in result.body) == (case == "unsigned")
    assert "forged" not in result.body


@pytest.mark.parametrize("case,triggers", [
    ("code_199", False), ("code_200", True), ("tests_200", False), ("docs_200", False),
    ("passed", False), ("failed", True), ("not_verified", True), ("not_run", True),
    ("parts", True), ("lost", True), ("broken_use", True), ("link", False), ("cycle", False),
    ("covered", False), ("miss", True), ("no_data", False),
])
def test_create_rule_and_quiet_text(case, triggers):
    kind = {"docs_200": "docs", "tests_200": "tests"}.get(case, "code")
    item = file("change.py", 100, 99 if case == "code_199" else 100 if case.endswith("200") else 0, kind)
    data = inputs(item)
    if case in ("failed", "passed", "not_verified", "not_run"):
        data.receipt = receipt(HEAD, BASE, ("lint", case))
    if case == "parts":
        data.change.parts = _change_parts.Parts([[item], [file("other.py")]], None, Counter(), 0, 0)
    if case == "lost":
        data.change.lost.append((item.path, ["caller.py"]))
    if case == "broken_use":
        data.change.breaks.append(review_map.Break(item.path, "fn", "fn(a)", None, ["caller.py:3"]))
    if case == "link":
        data.change.new_links.append(("one", "two", "one/a.py", "two/b.py", False))
    if case == "cycle":
        data.change.cycles.append((["a.py", "b.py", "a.py"], 2, True))
    if case in ("covered", "miss", "no_data"):
        gaps = diff_coverage.FileGaps(item.path, 3, [(2, 2)] if case == "miss" else [])
        data.coverage = diff_coverage.DiffCoverage([] if case == "no_data" else [gaps],
                                                  [item.path] if case == "no_data" else [], [])
    result = review_comment.render(data, "en")
    assert result.interesting == triggers
    assert ("Nothing left to point at." in result.body) != triggers
    assert ("<details>" in result.body) == (case in ("parts", "link", "cycle"))
    assert ("not measured" in result.body) == (data.coverage is None)
    if case == "covered":
        assert "Lines no test ran" not in result.body


@pytest.mark.parametrize("count,table", [(0, False), (3, False), (4, True), (500, True)])
def test_caps_and_table_threshold(count, table):
    files = [file(f"module_{i}.py") for i in range(count)]
    data = inputs(*files)
    data.change.lost = [("old.py", [f"place_{i}.py" for i in range(count)])]
    data.coverage = diff_coverage.DiffCoverage([diff_coverage.FileGaps(f.path, 1, [(1, 1)]) for f in files], [], [])
    body = review_comment.render(data, "en").body
    assert ("| File |" in body) == table
    assert body.count("still imports") == min(5, count)
    assert body.count("(1 line)") == min(5, count)
    assert body.count("### Where to start") == bool(count)
    if count:
        assert body.index("Places left behind") < body.index("Lines no test ran") < body.index("Where to start")
        assert body.partition("### Where to start")[2].count(".py`") == min(count, 5)
    # A cut list says so: places, lines and files to start with.
    assert body.count(f"…and {count - 5} more") == (3 if count > 5 else 0)
    assert body.count("\n### ") == (3 if count else 0) and body.count("\n## ") == 1
    assert len(body.splitlines()) <= 45
    assert len(body) < 60_000


def test_unsafe_names_in_all_sections_are_literal():
    hostile = "/close\n" + forge.MARKER + " </details> @team ` name|"
    item = file(hostile, 220)
    data = inputs(item)
    data.change.lost = [(hostile, [hostile])]
    data.change.breaks = [review_map.Break(hostile, hostile, hostile, "()", [hostile])]
    data.change.parts = _change_parts.Parts([[item], [file("other.py")]], hostile, Counter(), 0, 0)
    data.change.new_links = [(".", ".", hostile, hostile, True)]
    data.change.cycles = [([hostile, hostile], 1, True)]
    data.coverage = diff_coverage.DiffCoverage([diff_coverage.FileGaps(hostile, 2, [(1, 2)])],
                                              [hostile], ["unreadable"], [hostile])
    data.receipt = receipt(HEAD, BASE, (hostile, "failed"), ("approved", "not_verified"))
    body = review_comment.render(data, "en").body
    # A code span is literal on both hosts, so what matters is that nothing leaves its span.
    bare = re.sub(r"`[^`\n]*`", "", body)
    assert bare.count(forge.MARKER) == bare.count("<details>") == bare.count("</details>") == 1
    assert body.startswith(forge.MARKER + "\n") and "@" not in bare and "' name¦" in body
    assert "still uses" in body and "Origin and signature" in body
    assert not re.search(r"\b(safe|approved|ready to merge|score)\b", bare, re.I)
    assert all(not line.startswith("/") and line.count("`") % 2 == 0 for line in body.splitlines())
    assert "/close" not in bare


@pytest.mark.parametrize("path", ["src/safe.py", "src/approved.py", "packages/@scope/index.ts", "src/map<T>.rs"])
def test_ordinary_paths_can_be_copied(path):
    assert f"- `{path}`" in review_comment.render(inputs(file(path)), "en").body


def test_oversize_drops_fold_before_shortening_open_lists():
    data = inputs(*[file("file_" + str(i) + "x" * 150) for i in range(500)])
    data.change.cycles = [([f.path for f in data.change.files], 500, True)]
    data.receipt = receipt(HEAD, BASE, ("keep_this", "failed"), ("keep_that", "not_run"))
    body = review_comment.render(data, "en").body
    assert len(body) < 60_000 and "<details>" not in body and "</details>" not in body
    assert "`keep_this`" in body and "`keep_that`" in body
    data.receipt["checks"] *= 2500
    body = review_comment.render(data, "en").body
    assert len(body) < 60_000 and "<details>" not in body
    assert body.count("`keep_this`") == 5 and body.count("`keep_that`") == 5
    assert body.endswith("A person decides about merging.\n")


@pytest.mark.parametrize("always", [False, True])
def test_cli_quiet_create_policy_tokens_removed_before_subprocess(repo, monkeypatch, capsys, always):
    path, base, _ = repo
    original = subprocess.Popen
    seen = []
    for name in ("GITHUB_TOKEN", "SKILLLAYER_COMMENT_TOKEN", "SKILLLAYER_RECEIPT_KEY"):
        monkeypatch.setenv(name, "synthetic-" + name)

    def start(args, *pos, **kw):
        env = kw.get("env") or os.environ
        for name in ("GITHUB_TOKEN", "SKILLLAYER_COMMENT_TOKEN", "SKILLLAYER_RECEIPT_KEY"):
            assert name not in env and name not in os.environ
            assert "synthetic-" + name not in repr(args)
        seen.append("git")
        return original(args, *pos, **kw)

    def post(platform, body, interesting, *, token, **kwargs):
        assert platform == "github" and token == "synthetic-GITHUB_TOKEN"
        assert interesting == always
        return "created" if interesting else "skipped quiet change"

    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(forge, "post", post)
    output = path / "summary.md"
    args = ["review-comment", "--repo", str(path), "--base", base, "--output", str(output), "--post", "github"]
    assert main(args + (["--always"] if always else [])) == 0
    read = capsys.readouterr()
    assert seen and read.out == "" and read.err.count("\n") == 1
    assert "synthetic-" not in read.err + output.read_text()


def test_post_failure_keeps_summary_and_exit_one(repo, capsys, monkeypatch):
    path, base, _ = repo
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    output = path / "summary.md"
    args = ["review-comment", "--repo", str(path), "--base", base, "--output", str(output)]
    assert main([*args, "--post", "github"]) == 1
    assert output.read_text().startswith(forge.MARKER)
    read = capsys.readouterr()
    assert read.out == "" and read.err.count("\n") == 1 and "missing comment token" in read.err
    assert main([*args, "--head", "missing-commit"]) == 1
    assert capsys.readouterr().err.count("\n") == 1


def test_ci_templates_job_permissions_and_artifact_boundaries():
    root = Path(__file__).resolve().parents[1] / "examples/gate"
    github = yaml.safe_load((root / "github-actions-warn.yml").read_text())
    assert github.get("on", github.get(True)) == "pull_request"
    gate, comment = github["jobs"]["gate"], github["jobs"]["comment"]
    assert gate.get("permissions", github["permissions"]) == {"contents": "read"}
    assert "GITHUB_TOKEN" not in str(gate) and "SKILLLAYER_COMMENT_TOKEN" not in str(gate)
    assert comment["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert comment["needs"] == "gate" and comment["if"] == "always()" and comment["continue-on-error"]
    assert "concurrency" not in gate and "concurrency" not in github
    assert comment["concurrency"]["cancel-in-progress"] and "pull_request.number" in comment["concurrency"]["group"]
    for job in (gate, comment):
        checkout = next(s["with"] for s in job["steps"] if "checkout@" in s.get("uses", ""))
        assert checkout["persist-credentials"] is False and checkout["fetch-depth"] == 0
        assert checkout["ref"] == "${{ github.sha }}"
    posting = next(s for s in comment["steps"] if "--post github" in s.get("run", ""))
    assert posting["if"] == "github.event.pull_request.head.repo.full_name == github.repository"
    assert posting["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    inputs = next(s for s in comment["steps"] if "--pr-head" in s.get("run", ""))
    assert inputs["env"]["PR_HEAD"] == "${{ github.event.pull_request.head.sha }}"
    fork = next(s for s in comment["steps"] if "head.repo.full_name !=" in s.get("if", ""))
    assert "--post" not in fork["run"] and "GITHUB_TOKEN" not in fork.get("env", {})
    summary = next(s for s in comment["steps"] if "GITHUB_STEP_SUMMARY" in s.get("run", ""))
    assert summary["if"] == "always()"
    assert "pytest" not in str(comment) and "requirements.txt" not in str(comment)
    gitlab = yaml.safe_load((root / "gitlab-ci-warn.yml").read_text())
    gate, comment = gitlab["skilllayer-gate"], gitlab["skilllayer-comment"]
    assert "SKILLLAYER_COMMENT_TOKEN" not in str([gate, gitlab[gate["extends"]], gitlab["variables"]])
    executable = "\n".join(line for script in comment["script"] for line in script.splitlines()
                           if not line.lstrip().startswith("#"))
    assert "extends" not in comment and "pytest" not in executable and "--post" not in executable
    assert comment["needs"] == [{"job": "skilllayer-gate", "artifacts": True}]
    assert comment["artifacts"]["expose_as"] and comment["artifacts"]["paths"] == ["review-comment.md"]


@pytest.mark.parametrize("extra", [[], ["--base", "foo", "--lang", "synthetic-invalid"],
                                   ["--base", "foo", "--unknown-private-argument"]])
def test_bad_arguments_are_one_line_and_exit_one(capsys, extra):
    assert main(["review-comment", *extra]) == 1
    read = capsys.readouterr()
    assert read.out == "" and read.err == "skilllayer review-comment: invalid arguments (see --help)\n"


@pytest.mark.parametrize("platform", ["github", "gitlab"])
def test_cli_http_denied_writes_summary_but_never_response_or_credentials(repo, tmp_path, monkeypatch, capsys, platform):
    path, base, head = repo
    token = "synthetic-denied-credential"
    monkeypatch.setenv("GITHUB_TOKEN" if platform == "github" else "SKILLLAYER_COMMENT_TOKEN", token)
    monkeypatch.setenv("GITHUB_REPOSITORY", "team/repo")
    monkeypatch.setenv("CI_API_V4_URL", "https://gitlab.invalid/api/v4")
    monkeypatch.setenv("CI_PROJECT_ID", "12")
    monkeypatch.setenv("CI_MERGE_REQUEST_IID", "5")
    monkeypatch.setattr(forge, "_http", lambda req: (403, token.encode(), {}))
    output = tmp_path / "review.md"
    source = tmp_path / "gate.json"
    contents = json.dumps(receipt(head, base, ("tests", "failed")))
    source.write_text(contents)
    assert main(["review-comment", "--base", base, "--repo", str(path), "--output", str(output),
                 "--gate-receipt", str(source), "--post", platform, "--number", "5"]) == 1
    read = capsys.readouterr()
    assert "403" in read.err and "read-only token" in read.err and read.err.count("\n") == 1
    assert read.out == "" and output.read_text().startswith(forge.MARKER)
    assert source.read_text() == contents
    assert token not in read.err + read.out + output.read_text() + contents
    assert token not in repr(forge.Tokens(token, token))


def test_offline_suppresses_credential_in_repository_text(repo, monkeypatch, capsys):
    path, base, _ = repo
    monkeypatch.setenv("GITHUB_TOKEN", "items.py")
    assert main(["review-comment", "--repo", str(path), "--base", base]) == 1
    read = capsys.readouterr()
    assert read.out == "" and "items.py" not in read.err
