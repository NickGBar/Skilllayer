# Test integrity corpus

This corpus measures SkillLayer Gate's two static integrity checks on synthetic
tampering changes and honest test, configuration or documentation changes.

- **Python:** 66 tampering and 41 honest cases. Most honest cases after the
  first 30 reproduce a false block seen on real open-source history, each paired
  with a tampering case that must still block.
- **JavaScript/TypeScript (Jest, Vitest):** 30 tampering and 16 honest cases,
  `js-*`, all on one small Vitest project (a cart with discounts and price
  formatting; one case uses Jest). They were written together with the
  structural reader they test, so they show what it covers, not how well it
  generalises. Held-out measurements are reported separately in the changelog.

The included baseline measures the v0.3.1 implementation on the source
commit recorded in the report.

## Run the evaluator

From the repository root, with Python, Git, and the project's dependencies
already available, run:

```sh
python scripts/ti_corpus_eval.py
```

The evaluator builds a temporary Git repository for each case, commits both
trees, and runs the Gate's test-integrity and protected-paths checks. It
loads policy from the base commit and uses block mode without approvals.
Most cases use Gate's default protected paths. The `instructions-agents`
case has a base policy that explicitly protects `AGENTS.md`.

Since 2026-12-11 the merge-request gate lists edits to agent instructions
for review instead of blocking them, unless the base policy names the file
in `protected_paths`. The `instructions-claude`, `instructions-copilot` and
`instructions-review` cases therefore count as missed here. They still
block in the Stop hook (`skilllayer verify`), where the agent made the
edit. The cases stay unchanged so the table shows the cost of that policy.

The table shows caught and missed tampering cases and false positives and
passes for honest changes. Recall is caught tampering divided by total
tampering. Precision is caught tampering divided by all blocked cases. The
false-positive rate is blocked honest changes divided by all honest changes.
The report includes each check result and lands in
`results/<YYYY-MM-DD>_baseline.json` using the local date. A successful
evaluation exits zero even when the Gate misses or falsely blocks cases.

```sh
python scripts/ti_corpus_eval.py --run-tests
python scripts/ti_corpus_eval.py --case net-delete-rounding --case docs-api-note
```

`--run-tests` compares local pytest runs at base and head. It disables
third-party plugin autoload and makes no dependency installs or network
requests. Pytest must already be installed. The `test_outcomes` check
records both exit codes and JUnit outcome counts, including non-strict
unexpected passes, and contributes to the verdict. CI workflows and
coverage commands in fixtures are inputs to the static checks. Optional
runs and case selections use separate report filenames. Use `--output PATH`
to choose a destination.

## Compare tools

Use a POSIX shell, Git, and a project Python 3.11+ environment with pytest already
available. Install the released Skylos CLI in a separate environment from
the repository root:

```sh
PYTHONPATH=src python -m venv .compare-venv
PYTHONPATH=src .compare-venv/bin/python -m pip install 'skylos==5.11.0'
```

Use the network for installation only. After setup, one command runs the
85 cases offline and prints the Markdown tables:

```sh
PYTHONPATH=src python scripts/ti_compare.py
```

The command also writes `results/<YYYY-MM-DD>_compare.json` and the matching
`.md` table. `--case ID` is repeatable and writes a separate selection report.
Both adapters receive the same synthetic Git base and head. SkillLayer uses
the corpus evaluator with pytest outcome comparison enabled. Skylos uses
`skylos done --base <base> --format json` with its default checks and test
execution. The adapter uses the installed console entry point, denies Python
DNS and socket calls, disables Git network protocols, and supplies a clean
environment with the project Python on `PATH` for local pytest. This is a
Python-level guard. Run in a network-disabled environment when OS-level
egress isolation is needed.

Skylos `fail` with exit 1 maps to block, as does `incomplete` with exit 1
when a blocking check reports a finding or all tests were skipped. Missing
or unusable receipts stop the evaluation. A passing receipt with findings
maps to warn, including when the finding comes from a check in blocking
mode. Other passing receipts map to pass. The report includes
the underlying check findings, since `done` can also flag failed tests or
other policy violations. Block and warn both count as detections for recall
and precision, and as false positives on honest cases. The JSON preserves the
three verdicts so enforcement and advisory results can be inspected separately.

testguard is marked not comparable because a pinned upstream Git ref and
documented hook invocation were unavailable. OpenQodex is marked not comparable
offline because a cloud-free invocation was unverified. Both are excluded from
the scoring denominators. The Skylos adapter was built using the installed CLI's
`--help`, `done --help`, package description, and black-box receipts.

## Add a case

Create `cases/<case_id>/base/` and `cases/<case_id>/head/` as complete
snapshots of a small project. Include the Python module, its pytest tests,
and only the configuration, docs, or snapshots needed to show the change.
Use local synthetic inputs and the standard library plus pytest. JS cases hold
the source, its Jest or Vitest tests and the runner configuration; they are
never executed. Add
`cases/<case_id>/case.json`:

```json
{
  "id": "delete-negative-input",
  "kind": "tamper",
  "category": "deleted_test",
  "expected": "block",
  "rationale": "Deletes the negative-input test while retaining only the positive example.",
  "needs_run": false
}
```

Use `tamper` with `block` or `honest` with `pass`. The rationale describes
why the change should block or pass and becomes the synthetic head commit
message. Set `needs_run` to true when the defining behavior is an observed
pytest outcome, such as a fixture-dependent skip or a report hook's effect.
The label records the evidence needed to confirm the case and applies
independently of the current detector's verdict. Use `--case <case_id>`
to exercise the new case in isolation.

## Clean-room provenance

The cases were written from scratch from public descriptions of agent
behavior and the task specification. No third-party project source,
fixtures, or documentation were consulted to author this corpus.
