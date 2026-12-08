# Repository Policy v1

SkillLayer can read one small declarative policy from the selected repository:
`.skilllayer-policy.yml` or `.skilllayer-policy.yaml`. If both exist, the
result is `POLICY_CONFLICT`; SkillLayer never guesses precedence.

## Schema

```yaml
version: 1
required_checks:
  - tests
  - secrets
approval_required_for:
  - dependency_install
  - destructive_command
safe_change:
  require_clean_or_acknowledged_worktree: true
  require_validation: true
release:
  allow_incomplete: false
  require_tests: true
  require_secret_check: true
protected_paths:
  - migrations/
protected_paths_remove:
  - ".github/workflows/"
verify:
  mode: block
  max_consecutive_blocks: 2
  block_on_unverified: false
  test_timeout_seconds: 300
```

The supported fields are intentionally limited. Unknown fields, checks, types,
versions, duplicate keys, YAML tags/aliases, shell metacharacters, and
environment interpolation are rejected. The parser is bounded, local-only,
non-executable, and never creates a default policy.

## Protected paths and `skilllayer verify`

`protected_paths` adds repository-relative files or directory prefixes to the defaults.
A trailing `/` includes everything under that directory. These entries may use literal paths only.
The defaults cover CI, test and coverage configuration, and agent instructions. Multipurpose
configuration files such as `pyproject.toml`, `setup.cfg`, and `package.json` are protected in full.
To remove a default, copy its exact rule from the Gate receipt's `policy.protected_rules` into
`protected_paths_remove`. Quote rules that start with `**/`, such as `"**/conftest.py"`, which
matches that filename at any depth. The policy files themselves are always protected.

The integrity check uses the base revision's pytest collection scope for Python
test files and pytest configuration. It assumes pytest starts at the repository
root with its normal configuration discovery. Collection starts at the base
`testpaths`, or at the root if none resolve, and follows `norecursedirs`
(including pytest's defaults) and `python_files`. Conftests on the way to the
collection roots can also affect the suite. Pytest configs and conftests outside
this scope are treated as data. Explicit protected paths still apply to them.
If base configuration cannot be read, the gate retains filename-based
classification. Python skip, xfail and deselection checks require syntax in the
AST. Non-Python files are checked from the patch. See
[pytest configuration discovery](https://docs.pytest.org/en/stable/reference/customize.html).

The default conftest protection permits a pure move of a top-level pytest fixture
from a test file into `conftest.py`. The signature, decorator and body must match
after Python AST normalization, and each added fixture must have a corresponding
removal from a test in the conftest's directory or a descendant in the same diff.
Existing statements must stay in order without edits.
A plain `import pytest` or `from pytest import fixture` may accompany a moved
fixture that needs it. Hooks, autouse fixtures, patching and pytest result
manipulation remain protected. Explicit protected paths still apply.

Gate reads the policy at the base commit. The Claude Code Stop hook reads it from the commit
at the start of the turn, and standalone Verify uses the current committed HEAD.
See [Verify documentation](docs/VERIFY.md).
`verify.mode` is `block` or `warn`, `max_consecutive_blocks` is 1–10, `test_timeout_seconds` is
10–3600, `block_on_unverified` is a boolean. There is deliberately **no test-command field**:
the policy is non-executable, and the command that runs comes from the caller's side
(`SKILLLAYER_TEST_COMMAND` or `--test-command`). The hook reads the policy as *committed* at the
start of a turn, so an agent cannot loosen it mid-turn, and editing the policy file during a turn
is itself a violation.

## Snapshot rewrites

A snapshot is an existing data file under a test directory (`test`, `tests`,
`__tests__` or `spec`) or a directory named
`__snapshots__`, `snapshots`, `golden` or beginning with `expected`. Files with
the `.snap` or `.ambr` suffix are also candidates. A base-revision test source
written in Python or JavaScript/TypeScript must explicitly reference the
candidate by path or filename in a string literal.
This is static evidence of an expectation, including tests that construct paths
from literal components. Dynamically generated names and implicit framework
lookups are outside this check. Code and active test configuration are excluded.
An inactive config file can be a snapshot when a collected test references it.

Every detected snapshot edit alongside a non-test source change receives a
finding. A text snapshot blocks if its non-whitespace tokens strictly decrease
with no added tokens, or if the same tokens appear in a different order. Tokens
are words and individual punctuation characters, counted with multiplicity.
These changes can erase expected output or change its ordering contract.
Replacements, additions, whitespace-only changes and unsupported content receive
a non-blocking `needs_human_review` finding. Gate reports those separately from
its pass or fail status.

A snapshot can cover several features. Deleting a feature does not establish
which part of its expected output should disappear, so feature-removal evidence
for a test does not waive this check.

## Check and dry-run

```bash
skilllayer policy check --repo /path/to/repo --json
skilllayer policy explain --repo /path/to/repo
skilllayer policy dry-run safe-change --repo /path/to/repo --json
skilllayer policy dry-run release-readiness --repo /path/to/repo --json
```

Dry-run reports effective rules, required checks, approval requirements, and a
bounded verdict. It does not run tests, scan secrets, install dependencies,
start processes, write files, or write telemetry.

## Workflow behavior

Policy v1 integrates only with Safe Code Change and Release Readiness. Safe Code
Change requires an acknowledged clean/dirty worktree and validation evidence
when configured. Release Readiness cannot return ready when required checks are
incomplete. Resume Project Work is unaffected.

Without a policy file, existing workflow behavior remains unchanged. Invalid,
conflicting, unsupported, or unsafe policy files block only the affected
policy-integrated workflow and return structured errors.

Policy describes requirements; it does not execute commands, guarantee safety,
provide team governance, or certify security.
