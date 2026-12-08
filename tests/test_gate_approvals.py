"""Synthetic GitHub API responses for CI gate approvals."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.gate_approvals import load_approvals, main, select_approvals, timestamp
from scripts.gate_job_summary import render


TESTS = "skilllayer:approve-tests"
PROTECTED = "skilllayer:approve-protected"
REVIEWER = {"id": 7, "login": "synthetic-reviewer", "type": "User"}
REPO = "example/base"
FORK = "contributor/fork"
HEAD = "a" * 40
BEFORE = "2026-01-01T00:00:00Z"
PUSHED = "2026-01-01T00:00:01Z"
AFTER = "2026-01-01T00:00:02Z"
APPROVAL = {"label": TESTS, "actor": REVIEWER["login"]}


def label_event(date=AFTER, *, label=TESTS, action="labeled", event_id=1, actor=REVIEWER):
    return {
        "event": action, "id": event_id, "actor": actor,
        "label": {"name": label}, "created_at": date,
    }


@pytest.mark.parametrize(
    ("events", "active_labels", "can_approve", "expected"),
    [
        ([label_event(BEFORE)], {TESTS}, True, []),
        ([label_event(PUSHED)], {TESTS}, True, []),
        ([label_event()], {TESTS}, False, []),
        ([label_event(label="skilllayer:approve-scope")], {"skilllayer:approve-scope"}, True, []),
        ([label_event()], set(), True, []),
        ([label_event(actor={**REVIEWER, "type": "Bot"})], {TESTS}, True, []),
        ([label_event()], {TESTS}, True, [APPROVAL]),
        ([label_event(label=PROTECTED)], {PROTECTED}, True, [{**APPROVAL, "label": PROTECTED}]),
        ([label_event(), label_event(action="unlabeled", event_id=2)], {TESTS}, True, []),
        (
            [label_event(event_id=3), label_event(action="unlabeled", event_id=2), label_event(BEFORE)],
            {TESTS}, True, [APPROVAL],
        ),
    ],
)
def test_select_approvals(events, active_labels, can_approve, expected):
    assert select_approvals(
        events, active_labels, timestamp(PUSHED), lambda _: can_approve,
    ) == expected


@pytest.mark.parametrize(
    ("head_repo", "permission", "pushed_at", "activity_head", "current_head", "expected"),
    [
        (REPO, "write", PUSHED, HEAD, HEAD, [APPROVAL]),
        (FORK, "maintain", PUSHED, HEAD, HEAD, [APPROVAL]),
        (REPO, "admin", PUSHED, HEAD, HEAD, [APPROVAL]),
        (REPO, "triage", PUSHED, HEAD, HEAD, []),
        (REPO, "read", PUSHED, HEAD, HEAD, []),
        (REPO, "write", "2026-01-01T00:00:03Z", HEAD, HEAD, []),
        (REPO, "write", PUSHED, "b" * 40, HEAD, []),
        (REPO, "write", PUSHED, HEAD, "b" * 40, []),
        (FORK, "write", PUSHED, None, HEAD, []),
    ],
)
def test_load_approvals(head_repo, permission, pushed_at, activity_head, current_head, expected):
    def get(url, token):
        target = urlsplit(url)
        if target.path == f"/repos/{head_repo}/activity":
            assert token == ("synthetic-token" if head_repo == REPO else None)
            assert parse_qs(target.query) == {
                "direction": ["desc"], "per_page": ["1"], "ref": ["refs/heads/topic/branch"],
            }
            if activity_head is None:
                return []
            return [{"ref": "refs/heads/topic/branch", "after": activity_head, "timestamp": pushed_at,
                     "activity_type": "force_push"}]
        assert token == "synthetic-token"
        if target.path == f"/repos/{REPO}/pulls/12":
            return {
                "head": {"sha": current_head, "ref": "topic/branch", "repo": {"full_name": head_repo}},
                "labels": [{"name": TESTS}],
            }
        if target.path == f"/repos/{REPO}/issues/12/events":
            if parse_qs(target.query)["page"] == ["1"]:
                return [{"event": "commented"}] * 100
            return [label_event()]
        assert target.path == f"/repos/{REPO}/collaborators/{REVIEWER['login']}/permission"
        return {"permission": permission, "user": {"id": REVIEWER["id"]}}

    assert load_approvals(get, REPO, {"number": 12, "head": {"sha": HEAD}}, "synthetic-token") == expected


def test_main_prints_flags_and_summary_uses_metadata(monkeypatch, tmp_path, capsys):
    approvals = [APPROVAL, {**APPROVAL, "label": PROTECTED}]
    monkeypatch.setattr("scripts.gate_approvals.load_approvals", lambda *args: approvals)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 12, "head": {"sha": HEAD}}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    details = tmp_path / "approvals.json"

    main(details)

    output = capsys.readouterr()
    assert output.out.strip() == "--approve-test-changes --approve-protected"
    assert output.err == ""
    summary = render({"verdict": "VERIFIED"}, 0, json.loads(details.read_text(encoding="utf-8")))
    assert f"`{REVIEWER['login']}` · `{TESTS}`" in summary
    assert f"`{REVIEWER['login']}` · `{PROTECTED}`" in summary


def test_main_withholds_flags_on_api_failure(monkeypatch, tmp_path, capsys):
    def fail(*args):
        raise OSError("synthetic-token")

    monkeypatch.setattr("scripts.gate_approvals.load_approvals", fail)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    event = tmp_path / "event.json"
    event.write_text('{"pull_request": {}}', encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    details = tmp_path / "approvals.json"

    main(details)

    output = capsys.readouterr()
    assert output.out.strip() == ""
    assert "could not verify" in output.err
    assert "synthetic-token" not in output.err
    assert json.loads(details.read_text(encoding="utf-8")) == []
