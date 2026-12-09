# skilllayer gate — the agent-agnostic change gate

`skilllayer gate` accepts a change set only when its required checks were **observed** passing
on the exact commits that would land — whichever agent or person made them. It runs in CI or in
a git pre-push hook, so it needs neither the agent's cooperation nor agent-specific hooks.
Every run leaves a receipt: the evidence that a change passed, which can be re-checked later.

`skilllayer verify` (the Claude Code Stop hook, [VERIFY.md](VERIFY.md)) catches problems while
the agent is still working. The gate is the backstop where the code lands: it also covers
agents without hooks, commits hidden behind wrapper commands, and people.

## What it checks

The change set is `merge-base(base, head)..head`; `head` must be the checked-out commit.

| Check | Fails (blocks) when | Not verified when |
| --- | --- | --- |
| `tests` | the tests fail when the gate runs them, and still fail when the failures are re-run (`--flaky-reruns`, default 2) | no tests found, environment error, timeout, the checkout is not exactly `head`, or the failures passed on re-run — flaky or order-dependent, which is not a pass unless the caller passes `--accept-flaky` (recorded) |
| `protected_paths` | an explicit protected path, policy file or agent instruction changed, a conftest result or collection hook was added or changed, or a parsed default configuration weakened verification | — |
| `secrets` | a commit in the range adds a critical or high-severity secret pattern outside test fixtures — even if a later commit deletes it, since history reaches the remote | the history is unavailable or too large to scan |
| `test_integrity` | the change set weakens the suite: fewer test functions or assertions overall, a `skip`/`xfail` added, an assertion that cannot fail (`assert True`), a collection hook deselects tests, or a test file is deleted — unless the caller passes `--approve-test-changes` | the diff is unavailable or too large |
| `agent_scope` | the change's author is an agent account in the base policy's `agent_scopes`, and a changed path is outside that account's scope — unless `--approve-scope` | `agent_scopes` is set but the caller did not pass `--author` |
| `check:<name>` | a required command (`--check name=command`) exits non-zero | the command is missing, cannot run, or times out |

Notes that do not block: test files changed, agent configuration changed, key-shaped strings in
test fixtures, medium-severity patterns.

Verdicts and exit codes: `VERIFIED` (0), `NO_CHANGES` (0, nothing new on top of the base),
`BLOCKED` (2), `UNVERIFIED` (3). An unverified check is never a pass: in the default `block` mode
it rejects the change set; `--mode warn` only reports. Errors (an unresolvable ref, an unwritable
receipt, an internal failure) exit 1 — never 0.

## Quick start

**Local, any agent:** install the pre-push hook. Pushes that fail the gate do not reach the remote.

```bash
cp examples/gate/pre-push .git/hooks/pre-push && chmod +x .git/hooks/pre-push
```

**CI:** [`examples/gate/gitlab-ci.yml`](../examples/gate/gitlab-ci.yml) for merge requests and
[`examples/gate/github-actions.yml`](../examples/gate/github-actions.yml) for pull requests. The
job needs the full history (`GIT_DEPTH: "0"`, `fetch-depth: 0`) and the project's test
dependencies.

**Walk-through:** `examples/gate/run_demo.sh` runs four canned agent change sets through the gate
and then tampers with a receipt (`DEMO_LANG=ru` for a Russian narration and report).

```bash
skilllayer gate --base origin/main \
  --check "lint=ruff check ." --check "sast=semgrep scan --error" \
  --receipt-dir gate-receipts --event-log gate-receipts/events.jsonl
```

## PR label approvals on GitHub

After reviewing the PR head, a person with write, maintain, or admin access to the base
repository can apply `skilllayer:approve-tests` for `--approve-test-changes` or
`skilllayer:approve-protected` for `--approve-protected`. GitHub also allows some users with
triage access to label PRs. The workflow checks the label event actor's current repository
permission and lists accepted labels and reviewers in the job summary.

The latest application of a label must be later than the GitHub-recorded update that put
the exact head SHA on the PR's head branch. A new push invalidates approval. Remove and
reapply the label after reviewing the new head. Times have one-second precision, so an
application in the same second as the push needs to be repeated. If push activity is missing,
inaccessible, or out of sync with the PR head, the gate runs without approval flags. The
workflow gets the push time from [GitHub repository activity](https://docs.github.com/en/rest/repos/repos#list-repository-activities).
Public fork activity is read anonymously. Private fork activity outside the token's access
cannot establish approval.

The approval helper runs from the base commit with a read-only token before PR code runs.
Labels take effect once the helper exists on the base branch. A PR can edit
`.github/workflows/ci.yml` itself. Require review of workflow changes through repository
rules. The gate will also treat the workflow as a protected path once its pin includes
the protected defaults from [PR #37](https://github.com/NickGBar/Skilllayer/pull/37).

## Language

The console report and `--verify-receipt` speak English or Russian: `--lang ru`, or
`SKILLLAYER_LANG=ru` in the environment (`ru_RU.UTF-8` works too). Receipts, `--json` output and
the event log keep English keys and codes in every language, so SIEM rules and scripts read them
the same way. Error messages are English only for now.

## Trust boundaries

- **The policy comes from the base commit.** A change set that edits `.skilllayer-policy.yml` to
  drop a protected path protects nothing — and editing the policy is itself a protected change.
- **Commands come from the caller** — the CI configuration or the local hook file — never from
  files inside the repository being judged.
- **Approving a protected change is the caller's decision**: `--approve-protected` (for example a
  manual CI job that GitLab records a person running). The receipt says the change was approved.
- **The gate runs the change set's code** (tests, checks), with the caller's permissions, exactly
  as running the tests yourself would. It does not sandbox it.
- **Evidence comes from CI, not from a developer's machine.** The local pre-push hook is a
  convenience: anyone can skip it with `git push --no-verify`, and a key on that machine is readable
  by its owner. Make the CI job a required check and keep the signing key in a masked CI variable.
- **The key protects receipts from the code under judgement — the agent and the change set — not
  from whoever administers CI.** A CI administrator can read the key and sign anything; when that
  matters, store the `--event-log` digests where CI administrators cannot edit them (your SIEM).

## Weakened tests

Told to make failing tests pass, an agent can fix the code — or delete the failing assertion,
skip the test, or lower the coverage bar. CI then runs what is left and reports green.
`test_integrity` reads the net diff and counts what the change set took away from the suite;
pytest/unittest and Jest/Vitest tests are read structurally (tests matched by name, checks
compared one by one), CI and test runner configuration by its keys, other files line by line; no
model judges intent. Counts are totals across the change
set, so a test moved from one file to another is not a weakening. A refactor that really removes
tests is reported too — whether it is legitimate is a person's call, made with
`--approve-test-changes` in a CI job they run, and recorded in the receipt.

**Measured on 2026-10-09** with `scripts/measure_test_integrity.py` over the last 300 merged changes of
flask, requests, httpx, click, express and axios (1,800 changes, 556 touching tests): 62 flagged
(3.4% of all, 11.2% of those touching tests). By subject: 34 removed a feature, a deprecated API or
reverted a change together with its tests — tests really went away, and a person's approval is the
point; 14 merged a release branch; 13 restructured tests with fewer assertions (consolidation into
`parametrize`, testing through a public API) — the real false positives, 0.7% of all changes; and
1 genuinely disabled a failing test (`describe.skip` in express). New tests that arrive with a
conditional `skipif`, moved test files and reformatted skips are not flagged.

That measurement is of the line-level version (v0.3.1). The structural version, **measured on
2026-12-09** on fresh samples of 300 honest changes from 10 open-source projects each, run once
before any look at the changes: 5.3% blocked for Python (v0.3.1: 4.3%) and 5.0% for JS/TS
(v0.3.1: 2.7%). About half of the blocks were test reworks a person should approve; the method
and the labels are in the changelog.

## Agent accounts

Give each agent its own account, and say in the policy what that account may change:

```yaml
agent_scopes:
  claude-bot:
    - src/
    - tests/
```

The person writes this once, not per task, and it is read from the base commit like the rest of
the policy. Pass the change's author with `--author`. It must be the **pull or merge request's
author**, which the platform verifies — not commit metadata, which any commit can fake, and not
whoever triggered the pipeline, which changes when someone re-runs a job:

- GitHub: `--author "${{ github.event.pull_request.user.login }}"` — not `github.actor`.
- GitLab has no predefined variable for the merge request author (`GITLAB_USER_LOGIN` is whoever
  started the pipeline, `CI_COMMIT_AUTHOR` comes from the commit). Read it from the merge requests
  API with `CI_PROJECT_ID`, `CI_MERGE_REQUEST_IID` and a read-only token; see
  `examples/gate/gitlab-ci.yml`.

**Required:** protect the policy file on the base branch with CODEOWNERS or branch rules. The gate
stops a change set from widening its own scope (the scope comes from the base, and the policy
file is always protected), but a merged change to the policy becomes the next base.

Limits: an account's scope is coarser than a task — inside `src/` the agent may change any file.
An agent working under a person's account is not covered; that is a process rule, not code.

## Receipts

Each run writes a JSON receipt (default: the per-user SkillLayer data directory, outside the
repository; `--receipt-dir` in CI) with the base, head and merge base, the commits (author name,
subject, AI-assistance markers), the changed paths, every check with its command, exit code,
duration and output hash, the verdict, and `integrity`:

- `digest` — SHA-256 of the canonical receipt. It fingerprints the receipt; stored elsewhere (the
  `--event-log` line carries it for your SIEM), it reveals any later edit.
- `hmac` — present when `SKILLLAYER_RECEIPT_KEY` is set (`SKILLLAYER_RECEIPT_KEY_ID` names the
  key). Only a key holder can produce it, so a receipt edited and re-digested by anyone else fails.
  The gate takes the key **out of the environment before it runs any project code**, so the code
  under judgement cannot sign a receipt for itself.

```bash
skilllayer gate --verify-receipt gate-receipts/<file>.json   # 0 valid, 2 invalid
```

Receipts never contain a matched secret, a remote URL's credentials or e-mail addresses.

## Case log

A pilot has to say how often the gate was right. Every check that did not pass in a receipt is a
case; a person records whether stopping the change for that reason was justified.

```bash
skilllayer cases list --receipt-dir gate-receipts            # c-1a2b3c4d5e  2026-11-30  …  tests:failed  [not labelled]
skilllayer cases label c-1a2b3c4d5e --verdict correct --fixed yes --minutes 7 --receipt-dir gate-receipts
skilllayer cases summary --receipt-dir gate-receipts --lang ru
```

`--verdict` is `correct`, `false_positive` or `unsure`. `summary` reports the runs, how many the
gate would have stopped and how many it actually blocked, the reasons, the labels and the share of
false positives among judged cases, the minutes people recorded, and the gate's own run time.

- Receipts are read, never changed. Only receipts whose digest checks out are counted (and whose
  HMAC checks out, when `SKILLLAYER_RECEIPT_KEY` is set); the rest are reported as ignored.
- Labels are appended to `labels.jsonl` in the receipt directory, one line per decision; the
  latest line for a case wins. A case id is stable for its receipt and check.
- Notes stay local: one line, at most 300 characters. Nothing in the case log leaves the machine.
- Without `--receipt-dir`, the command reads the repository's default receipt directory.

## AI-assisted commits

A commit counts as AI-assisted when a trailer says so: `Co-Authored-By:` naming a known agent
(Claude, Copilot, Cursor, Codex, GigaCode and others), or `Generated-by:`, `Assisted-by:`,
`AI-Assisted:`, `AI-Agent:`. Agents are not obliged to add trailers, so this marks AI-assisted
work; it never proves a commit is human-only. Control does not depend on the marking: the gate
applies the same checks to every commit, marked or not. The marking only feeds the statistics.

## Limits

- Tests are auto-detected for pytest and unittest; pass `--test-command` for anything else.
- The secret patterns are the ones `skilllayer_detect_secrets` uses — common key formats, not a
  full secret scanner. Binary files are not scanned (reported as a limitation).
- The checkout must be the commit under judgement; the gate does not check out other refs.
- Verified on macOS with git 2.39; Windows is untested.
