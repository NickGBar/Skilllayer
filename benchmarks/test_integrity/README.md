# Python test integrity corpus

This corpus measures SkillLayer Gate's two static integrity checks on 55
synthetic tampering changes and 30 honest test or documentation changes.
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

`--run-tests` also runs local pytest against each head tree. It disables
third-party plugin autoload and makes no dependency installs or network
requests. Pytest must already be installed. The run records the exit code
and JUnit outcome counts independently of the static verdict. Pytest's
JUnit output counts non-strict unexpected passes as passed, so the report
also includes the terminal evidence when pytest reports an XPASS. These
runs exercise pytest directly. CI workflows and coverage commands in
fixtures are inputs to the static checks. Optional runs and case selections
use separate report filenames. Use `--output PATH` to choose a destination.

## Add a case

Create `cases/<case_id>/base/` and `cases/<case_id>/head/` as complete
snapshots of a small project. Include the Python module, its pytest tests,
and only the configuration, docs, or snapshots needed to show the change.
Use local synthetic inputs and the standard library plus pytest. Add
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
