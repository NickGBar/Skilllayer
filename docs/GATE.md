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
| `tests` | the tests fail when the gate runs them, and still fail when the failures are re-run (`--flaky-reruns`, default 2) | no tests found, none passed (all skipped or expected to fail), a command that succeeds without any output, environment error, timeout, the checkout is not exactly `head`, the run changed files of the commit, or the failures passed on re-run — flaky or order-dependent, which is not a pass unless the caller passes `--accept-flaky` (recorded) |
| `protected_paths` | an explicit protected path or the policy file changed, a conftest result or collection hook was added or changed, or a parsed default configuration weakened verification. Agent instruction files (`AGENTS.md`, `CLAUDE.md`, `.claude/`, `REVIEW.md`, `.cursor/`, `.github/copilot-instructions.md` …) are listed for human review, not blocked — see below | — |
| `secrets` | a commit in the range adds a critical or high-severity secret pattern outside test fixtures — even if a later commit deletes it, since history reaches the remote | the history is unavailable or too large to scan |
| `test_integrity` | the change set weakens the suite: fewer test functions or assertions overall, a `skip`/`xfail` added, an assertion that cannot fail (`assert True`), a collection hook deselects tests, or a test file is deleted — unless the caller passes `--approve-test-changes` | the diff is unavailable or too large |
| `agent_scope` | the change's author is an agent account in the base policy's `agent_scopes`, and a changed path is outside that account's scope — unless `--approve-scope` | `agent_scopes` is set but the caller did not pass `--author` |
| `check:<name>` | a required command (`--check name=command`) exits non-zero | the command is missing, cannot run, times out, or changed files of the commit |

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

**CI:** [`examples/gate/gitlab-ci.yml`](../examples/gate/gitlab-ci.yml) for merge requests (see
[GitLab merge requests](#gitlab-merge-requests) for the settings it needs) and
[`examples/gate/github-actions.yml`](../examples/gate/github-actions.yml) for pull requests. The
job needs the full history (`GIT_DEPTH: "0"`, `fetch-depth: 0`) and the project's test
dependencies. In both files the project's install and tests run as the user `nobody` and cannot write
to the checkout, so tests that create files next to the code need a temporary directory instead. The
GitHub file is written for GitHub-hosted Linux runners. A pull request runs its own copy of the
workflow, so protect `.github/workflows` with a required review or an organization's required workflow.

**Pilot first, in warn mode:** [`examples/gate/gitlab-ci-warn.yml`](../examples/gate/gitlab-ci-warn.yml)
and [`examples/gate/github-actions-warn.yml`](../examples/gate/github-actions-warn.yml) run the
same checks with `--mode warn`. Gate findings do not hold a merge. Setup failures such as a
failed checkout or package install can still prevent a run. On GitLab a finding
turns the gate job orange ("passed with warnings") and appears in the Code Quality tab at its file
and line; on GitHub each finding is an annotation on the pull request's diff
(`--github-annotations`) and the full report is in the run summary. Receipts and `events.jsonl`
are kept as artifacts, for counting how often the gate spoke and whether it was right. Switch to
the files without `-warn` to start blocking. Also configure GitLab's downstream approval file
and approver list as described below.

**Walk-through:** `examples/gate/run_demo.sh` runs four canned agent change sets through the gate
and then tampers with a receipt (`DEMO_LANG=ru` for a Russian narration and report).

```bash
skilllayer gate --base origin/main \
  --check "lint=ruff check ." --check "sast=semgrep scan --error" \
  --receipt-dir gate-receipts --event-log gate-receipts/events.jsonl
```

## One review comment

The warn templates add a short Markdown note for the reviewer. The title identifies the PR head.
It shows file and line counts, names failed or unverified checks from a matching receipt, and
points to callers left behind, changed lines tests missed, and up to five files to read first.
Import groups, links and cycles fold away. The final line leaves the merge decision to a person.

Preview the exact text locally with a SkillLayer build that includes `review-comment`:

```bash
skilllayer review-comment --base origin/main --lang en --gate-receipt ../gate.json \
  --coverage ../coverage.xml --output ../review-comment.md
```

Both inputs are optional. Repeat `--coverage` to combine reports. A missing or mismatching
receipt leaves checks unconfirmed. The receipt must match the analyzed head and merge base.
A new note needs a failed or unverified check, a caller left behind, a missed line, separate
parts, or at least 200 added and removed code lines combined. Use `--always` to post on smaller
changes too. An existing note is refreshed even when all earlier findings have gone away.

On GitHub, the gate runs with read access. The separate `comment` job reads the same merge
commit, displays the source head, and checks that head again before writing. Forks get the job
summary. To keep just the summary, remove `--post github --number "$NUMBER"` from the command, the token binding,
and the job's write permission. Delete the `comment` job to turn off both. To measure changed
lines, enable the optional pytest-cov lines in the gate job. The gate runs the coverage-enabled
test command and passes its report through an artifact.

On GitLab, open **SkillLayer review comment** in the merge request artifacts. Remove
`skilllayer-comment` to disable it. Posting is optional. The commented block requires a project
access token with `api` scope in `SKILLLAYER_COMMENT_TOKEN`. An MR pipeline can read that
variable, so anyone who can push a branch could take it. Enable posting only when the CI
configuration lives in a separate project, using the comment job's environment scope. In both
templates install a trusted SkillLayer revision containing this command.

Outside the template, `--post github --number N` uses `GITHUB_API_URL`, `GITHUB_REPOSITORY`
and `GITHUB_TOKEN`. Set `--comment-author LOGIN` when the token posts under a login other than
`github-actions[bot]`. For `--post gitlab`, the API address, project and request come from
`CI_API_V4_URL`, `CI_PROJECT_ID` and `CI_MERGE_REQUEST_IID`. Pass the full source SHA in
`--pr-head` to skip a stale run. A failed post exits 1 and leaves the rendered `--output` file.

Rendering runs locally. With `--post`, the comment text goes only to the team's own Git host.
It can include file names, old interface names, line numbers and check names. The posting command
does not upload source files, receipts or coverage reports. The CI templates separately store
their configured summaries and artifacts on the CI host.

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

## GitLab merge requests

[`examples/gate/gitlab-ci.yml`](../examples/gate/gitlab-ci.yml) and
[`examples/gate/gitlab-gate-approval.yml`](../examples/gate/gitlab-gate-approval.yml) run on the
Free tier. They were run end to end on gitlab.com (Free, a project runner with the Docker executor,
`python:3.12`) on 2026-12-10; self-managed GitLab and the shell executor are untested.

**What a reviewer sees.** The pipeline status; the findings in the merge request's Reports tab
(Code Quality, from `--codequality FILE`; the inline annotations in the diff are an Ultimate
feature); the receipt as a job artifact.

**Approvals.** A change blocked only by what a person may overrule — protected paths, test
changes, agent scope — goes to a person; anything else that blocked (failing tests, a secret, an
unverified check, an error) is rejected and no one can approve it.

- The gate job exits 42 for "needs approval" (`allow_failure: exit_codes: [42]`) and writes the
  decision to a dotenv artifact.
- A trigger job starts a child pipeline (`trigger: include`, `strategy: depend`). For "needs
  approval" it holds one manual job, `skilllayer-approve`. Until that job has run and passed, the
  parent pipeline does not succeed: GitLab shows the parent as Running and the child as Blocked,
  and the merge request cannot be merged. A plain manual job in the same pipeline cannot do this:
  it cannot turn a failed pipeline green.
- `skilllayer-approve` first checks that `GITLAB_USER_LOGIN` — in a manual job, the person who
  started it — is listed in the CI/CD variable `SKILLLAYER_APPROVERS`, then runs the gate again on
  the same commits with `--approve-protected --approve-test-changes --approve-scope`. The receipt
  records the approval; GitLab records who ran the job.
- Variables handed to the child pipeline are expanded in the trigger job, which has no
  `CI_PROJECT_DIR` or other job-only variables. Keep `SKILLLAYER_PIP_SPEC` free of them.

**Project settings (all on Free).**

- Settings > Merge requests > Merge checks > "Pipelines must succeed".
- A protected default branch; agent accounts get the **Developer** role. A Maintainer can change
  the pipeline configuration path, the CI/CD variables and the approver list.
- Settings > CI/CD > Variables > "Minimum role to use pipeline variables" = No one allowed.
  Otherwise whoever runs a pipeline can override `SKILLLAYER_APPROVERS` for that run.

**Keep the pipeline outside the project it guards.** A merge request runs its own copy of
`.gitlab-ci.yml`, so an agent can delete the gate in the same merge request.

- Put the two files in a separate project the agents cannot push to.
- Point Settings > CI/CD > General pipelines > "CI/CD configuration file" at it:
  `gate.yml@your-group/ci-config`.
- In that copy, include the approval file by project:
  `include: [{project: your-group/ci-config, ref: main, file: gitlab-gate-approval.yml}]`.
- Agent accounts need read access to the config project, because the pipeline runs as them, but
  no write access.
- Install the gate from outside the merge request's checkout: a pinned release from your package
  index, or a wheel kept in the config project and fetched with `CI_JOB_TOKEN`. For the wheel, add
  the guarded project to the config project's job token allowlist (Settings > CI/CD > Job token
  permissions).
- Checked live: a merge request that replaced `.gitlab-ci.yml` with a job that always passes still
  got the gate. The gate blocked it, because `.gitlab-ci.yml` is outside the agent's scope and is a
  protected path.

**Project code runs as `nobody`.** Installing dependencies and running tests runs the change's
code. As root, inside the gate's own job, that code can rewrite the gate.

- Checked live before the fix: a `tests/conftest.py` — inside the agent's scope — rewrote a gate
  module that is imported after the tests. The gate then exited 0 on a change whose tests failed.
- What the example does about it:
  - it makes the checkout non-writable, because the Docker executor checks out with umask 0000,
    so every file is writable by everyone;
  - it creates the project's environment as `nobody`;
  - it runs the tests through `setpriv --reuid=nobody --regid=nogroup --clear-groups`;
  - it writes receipts to `/opt/gate-receipts`, outside the checkout;
  - it calls a change verified only when the gate exited 0 **and** the receipt says `VERIFIED`
    (or `NO_CHANGES`).
- After the fix the same merge request was rejected for its failing test.
- What is still exposed: the tests see the job's other variables, including `CI_JOB_TOKEN`. The
  receipt key is removed before they start. Keep other secrets out of the gate job.
- `setpriv` needs a root job, so use the Docker executor, not the shell executor.

**Runners.**

- GitLab.com's hosted runners on Free require identity verification, by phone or credit card.
  The phone option is not offered in every country.
- A project runner on your own machine needs no verification. It is also the shape of an offline
  install: disable instance runners in the project, register a project runner, and pull images
  from an internal registry (`pull_policy: if-not-present`).
- On a public registry we saw one transient pull failure; retrying the job fixed it.

**Agent instruction files.** People edit `AGENTS.md`, `CLAUDE.md` and skill files all the time, and
in a merge request the gate cannot tell who wrote the edit, so by default it lists these files for
review (`needs_human_review`, reason `instructions_for_agents`) instead of blocking. To block them,
name them in the base policy — explicit paths always block:

```yaml
protected_paths:
  - AGENTS.md
  - CLAUDE.md
  - .claude/
```

Two places still block without that: the Stop hook (`skilllayer verify`), where the agent itself made
the edit during its turn, and `agent_scopes`, which keeps an agent account inside its paths.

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
  as running the tests yourself would. It does not sandbox it. Run that code as a user who cannot
  write the gate's files or its receipts; the GitLab example runs it as `nobody`.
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
set, so a test moved from one file to another is not a weakening; checks that move, with the lines
they read, into a new test of the same change are listed for review. A refactor that really removes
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

A second sample of 600 merged changes on 2026-12-13, with the rules of 0.4.1, gave 29 blocks; one was
useful by a stricter label. See the changelog for 0.4.1.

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
  API with `CI_PROJECT_ID`, `CI_MERGE_REQUEST_IID` and the job's own `CI_JOB_TOKEN`; see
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
  The key's name is part of the signed content. The gate takes the key out of its environment before
  it runs project code. **That alone does not keep the key from that code:** a process of the same
  user can still read the original environment (on Linux, `/proc/<pid>/environ`) and can edit the
  gate itself. A signature is evidence against the change's own code only when that code runs as
  another user without access to either, as in the GitLab examples and the blocking GitHub example
  (`setpriv ... nobody`). The GitHub warn example runs the tests as the job's user to keep the setup
  short, so it signs nothing: do not add a key to it. What the tests *report* is still their own
  word: a test can print a false success, which is why weakened tests are checked separately.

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
