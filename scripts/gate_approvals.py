"""Print the SkillLayer Gate flags approved for the workflow's PR head."""

import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


LABEL_FLAGS = {
    "skilllayer:approve-tests": "--approve-test-changes",
    "skilllayer:approve-protected": "--approve-protected",
}
WRITE_PERMISSIONS = {"write", "maintain", "admin"}


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Expected a timestamp with a timezone")
    return parsed


def select_approvals(events, active_labels, pushed_at, can_approve):
    latest = {}
    for event in events:
        if event["event"] not in {"labeled", "unlabeled"}:
            continue
        label = event["label"]["name"]
        if label not in LABEL_FLAGS or label not in active_labels:
            continue
        # Event IDs break ties when GitHub records changes in the same second.
        order = (timestamp(event["created_at"]), event["id"])
        if label not in latest or order > latest[label][0]:
            latest[label] = (order, event)

    approvals = []
    for label, (order, event) in latest.items():
        if event["event"] != "labeled" or order[0] <= pushed_at:
            continue
        actor = event["actor"]
        if actor and actor["type"] == "User" and can_approve(actor):
            approvals.append({"label": label, "actor": actor["login"]})
    return approvals


def github_get(path, token):
    headers = {
        "Accept": "application/vnd.github+json",
        "Cache-Control": "no-cache",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"{os.environ['GITHUB_API_URL']}{path}", headers=headers)
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def label_events(get, issue_path, token):
    page = 1
    while True:
        events = get(f"{issue_path}/events?per_page=100&page={page}", token)
        yield from events
        if len(events) < 100:
            return
        page += 1


def load_approvals(get, repository, event_pr, token):
    repo_path = f"/repos/{repository}"
    number = int(event_pr["number"])
    pr = get(f"{repo_path}/pulls/{number}", token)
    head = pr["head"]
    active_labels = {label["name"] for label in pr["labels"]} & LABEL_FLAGS.keys()
    if not active_labels or head["sha"] != event_pr["head"]["sha"]:
        return []

    ref = f"refs/heads/{head['ref']}"
    head_repo = head["repo"]
    if head_repo is None:
        return []
    head_repository = head_repo["full_name"]
    # The base repository's installation token cannot read a private fork.
    # The activity endpoint also supports anonymous reads for public forks.
    activity_token = token if head_repository == repository else None
    query = urlencode({"ref": ref, "direction": "desc", "per_page": 1})
    events = list(label_events(get, f"{repo_path}/issues/{number}", token))
    # Each activity has "after" (the pushed SHA) and "timestamp" (when GitHub recorded the push).
    activity = get(f"/repos/{head_repository}/activity?{query}", activity_token)
    if not activity or activity[0]["ref"] != ref or activity[0]["after"] != head["sha"]:
        return []

    def can_approve(actor):
        login = actor["login"]
        if not re.fullmatch(r"[a-zA-Z0-9-]+", login):
            return False
        permission = get(f"{repo_path}/collaborators/{quote(login)}/permission", token)
        return (
            permission["permission"] in WRITE_PERMISSIONS
            and permission["user"]["id"] == actor["id"]
        )

    return select_approvals(events, active_labels, timestamp(activity[0]["timestamp"]), can_approve)


def main(details_path):
    try:
        token = os.environ["GITHUB_TOKEN"]
        if not token:
            raise ValueError("Missing GitHub token")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        approvals = load_approvals(github_get, os.environ["GITHUB_REPOSITORY"], event["pull_request"], token)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("::warning::SkillLayer could not verify PR label approvals.", file=sys.stderr)
        approvals = []
    Path(details_path).write_text(json.dumps(approvals), encoding="utf-8")
    print(" ".join(LABEL_FLAGS[approval["label"]] for approval in approvals))


if __name__ == "__main__":
    main(sys.argv[1])
