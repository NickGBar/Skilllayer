# Changelog

## 0.6.1 — 2027-01-02

Fixes to what the reports say. The gate's decisions are the same as in 0.6.0, except when pytest itself cannot start.
Pilots pin this version: `pipx install git+https://github.com/NickGBar/Skilllayer.git@v0.6.1`.

**What the reports say**

- Review comment: it no longer says "Nothing left to point at" when the links in the code were not computed (the
  project is too large, the reader failed, no supported language) or some files could not be read. It says so instead.
- Review comment: a failed check comes with up to three places and the reason, such as
  `tests/test_cart.py:12`, not only with its name.
- Gate and verify: when pytest itself could not start (exit code 4: an option of a plugin that is not installed, a
  missing path), the result is `UNVERIFIED` with pytest's own message, not "tests failed".
- "Fewer assertions by 1" is now "old assertions removed or replaced: 1", with the line before the change and the line
  where the new checks start. The rule is the same.
- A removed test was reported with "the code it checked is unchanged", which was not always so. The report now says "no
  change seen in the code it uses directly", and only when the test file mentions no changed file, by path or by module
  name. Otherwise it says that this is not known (new finding kind `test_removed_code_unknown`). Neither blocks by
  default, as before.
- A line number of the file before the change is marked as such, in the gate's report, in `verify` and in the review
  comment (`line_before_change` in the receipt).
- The Russian report names every kind of finding in Russian.
- Gate and verify: of several equal skips, such as the same `pytest.skip(...)` in many fixtures, the report could name
  different lines on each run. The same change now gives the same report.
- CI examples install this release by its tag instead of the newest `main`.
- README: the sentence about false stops now quotes the stricter of the two December samples.

## 0.6.0 — 2026-12-31

Fixes after an independent audit of the code, one review comment per pull request, and a more careful change map.
Pilots pin this version: `pipx install git+https://github.com/NickGBar/Skilllayer.git@v0.6.0`.

**When you move from 0.5.0**

- Some runs that used to be accepted are now `UNVERIFIED`: tests that change files of the commit, and runs in which
  nothing passed. Try the new version with `--mode warn` first.
- Copy the GitHub example again. If a signing key was used with the old one, replace the key.
- Receipts issued by older versions stay valid.

**After the audit**

- Gate: when tests or a required check change files of the commit, the result is no longer accepted, and later checks
  are not run on the edited files. Reports and caches the run leaves behind are fine.
- Gate: secrets added in a merge commit itself (for example while resolving a conflict) are found. Lines that come from
  one of the merged branches are not reported a second time.
- Gate: files committed under `.skilllayer/` are judged like any other. Code files hidden by `.gitignore` that are
  present in the checkout are named in the receipt's limitations.
- Gate and verify: a run in which every test was skipped or expected to fail, or that printed nothing, is not a pass.
  When a runner reports success without a count (Go, Mocha, `make`), the receipt says so.
- Gate and verify: ordinary passing Jest runs (`Snapshots: 0 total`), Cargo runs with an empty doc-test part and
  unittest runs with 10, 20, 30... tests were read as "no tests". Fixed.
- `skilllayer verify`: new verdict `UNVERIFIED_INTEGRITY` when the tests pass but the diff could not be checked for
  weakened tests. It blocks only with `block_on_unverified: true`.
- Receipts: the key's name is signed, `gate --json` output passes `--verify-receipt`, and `review-packet` refuses a
  receipt issued under a policy that has changed on the base branch since.
- The blocking GitHub example runs the change's install and tests as the user `nobody`, apart from the receipt key and
  the gate's files. In the old example a test could read the key. Tests can no longer write into the checkout there.
- The GitHub warn example no longer takes a signing key: its tests run as the job's user.
- Renaming a symbol with `skilllayer run` no longer edits files outside the project through symbolic links, nor files in
  virtual environments.
- `skilllayer context`: the token table is always written with mode 0600, and parallel runs keep each other's entries.
- The packaging audit's path scan runs again. `pip install -e '.[dev]'` brings what the test suite imports.
- Known limits: the gate does not notice a file that was changed and restored while the checks ran, and it names ignored
  code files without blocking on them.

**In the pull request**

- Fixed in both GitHub examples: when the target branch had moved on, the gate could count changes other people had
  already merged as part of the pull request (`pull_request.base.sha` can be older than the merge commit). The base is
  now the first parent of the merge commit. Copy the lines that set `BASE` into an existing workflow.
- `skilllayer review-comment` renders the starting points for a review in English or Russian. The
  GitHub warn template updates one comment per pull request and writes the job summary. The GitLab
  warn template exposes the text as a merge request artifact, with optional posting.
- `skilllayer review-packet --coverage FILE` shows changed lines that no test ran according to a supplied
  Cobertura or LCOV report. Repeat the option to combine reports from multiple jobs.

**The change map**

- `skilllayer review-packet`: the section "Files without a detected import path from tests" is removed. On 24 projects
  the map had not seen, 14 of its 16 rows were wrong (the tests loaded those files at run time), and it named
  nothing in JavaScript, TypeScript and Rust.
- The change map finds more places left behind:
  - Python: `from .constants import *` is followed inside the repository, `sys.modules` and `globals()` hide only the
    names they can touch, and functions under `functools.cache` / `lru_cache` keep their arguments.
  - JavaScript and TypeScript: commas inside types (`export const x: Record<string, A> = ...`), destructured exports and
    calls next to JSX markup are read precisely instead of silencing the whole file.
  - Rust: modules and items inside macros that only pass them through (`cfg_rt! { mod task; }`) are read as items.
- "Parts that can be read separately": in Rust, a path that cannot be resolved to the end now counts as a possible link, so
  parts are no longer called independent because of it. This is rarer and more reliable than in 0.5.0.
  In JavaScript and TypeScript, an import of build output (`../lib/S3.js`, `package/es/lib/Base`) counts as a possible link to
  the source it is built from. In Rust, a name that comes through `use super::*` is followed to its module.
- Large Rust projects are read: on 114 pull requests from 12 repositories the map answered "the project is too large" 84
  times, now 10. The largest project it reads there takes about 20 seconds and 600 MB of memory.
- Python's own warnings about the files being read (`<unknown>:13: SyntaxWarning`) no longer appear in the CI log.
- A new link between Rust directories is not reported when the old code already named that module by its full path.

## 0.5.0 — 2026-12-26

A map for reading large changes, such as the ones coding agents produce. The gate checks the same things as
0.4.2; only the two JavaScript fixes below touch it. Pilots pin this version: `pipx install git+https://github.com/NickGBar/Skilllayer.git@v0.5.0`.

- `skilllayer review-packet` now carries a map of the change, counted from git and imports; no AI, nothing
  is executed. Python, JavaScript, TypeScript and Rust.
  - Sizes per kind of file and which files to read first. A list of more than 30 changed files is folded.
  - Parts of a large change that do not import each other and can be read separately, and the one file that
    ties them together, if there is one.
  - Places left behind: files outside the change that still use a removed function, a moved file, or call a
    function with arguments that no longer fit.
  - Changed files without a detected import path from the tests, named only where tests do reach most of the
    neighbouring files.
  - New import cycles and new dependencies between directories.
- Measured once on 20 Python projects the map was not tuned on: 330 of 361 deliberate breaks found (a renamed
  function, a new required keyword argument), 0 of 387 harmless edits reported, no crash on 300 real changes,
  median 1.5 s per change. This covers "places left behind". The sections about parts and about import paths
  from tests were corrected after that run and have not been measured on new projects yet.
- Fix: the JavaScript reader stopped with an error at characters such as `²` outside quotes. The number of
  digits in `toBeCloseTo` is compared only when it is written as a plain number.
- `docs/PILOT_RU.md`: how to build the map for a large change.

## 0.4.2 — 2026-12-20

Fixes found by walking the Russian pilot guide step by step as a new client, offline.

- `examples/gate/github-actions-warn.yml`: the gate report was written to `gate-report.txt` inside the
  checkout before the gate ran, so the working tree was dirty and tests were reported as
  `not_verified / uncommitted_changes`. The report now goes to `$RUNNER_TEMP`.
- `skilllayer review-packet --lang ru`: base/head/merge-base labels, check statuses and the word
  "receipt" are now in Russian. Stable check IDs stay unchanged.
- `docs/PILOT_RU.md`, `docs/GATE.md`: exit codes per mode (warn always exits 0 on a verdict), what a
  receipt records, where to put the CI files, how to pick a case ID for `cases label`, what leaves the
  machine. Pilots pin this version.

## 0.4.1 — 2026-12-19

### Highlights

Less noise from the gate: noise rounds 7, 8 and 9 below. Measured on held-out samples of repositories
the rules were never tuned on (600 changes each, labelled by hand):

- round 7 against 0.4.0: the same verdict on all 600 changes; JS review notes 390 → 222, `package.json`
  test-config notes 179 → 8;
- round 9 against round 8: blocks 32 → 29 (3 honest changes no longer blocked, none newly blocked), tool
  false positives 27 → 24, policy false positives 4 = 4, the one useful block kept.

Most remaining false blocks are honest test rewrites read as removed checks. Pilots pin this version:
`pipx install git+https://github.com/NickGBar/Skilllayer.git@v0.4.1`.

### Changed (noise round 9)

Policy decision: a behaviour change that rewrites the tests of the changed code is listed for review, not
blocked. It was the largest class of false blocks in the round 7 held-out acceptance (6 of 14). Removing
checks while changing the code is also how an agent hides a regression, so the relaxation applies only
when the change states the new behaviour for the same inputs. Tamper twins still block.

- **Checks removed while the code they tested changed, each stated again for the same call, are listed
  for review** (`test_rewritten_with_code` for a removed test, `assertions_rewritten_with_code` for checks
  a kept test lost). For every lost check, a check this change adds, in a test that is not skipped,
  must test the same call on the same inputs (`render(["login"])`, `send(peer)`; single local
  assignments and `const` bindings written out), the whole result or another part of it
  (`send(peer).isError` for a lost `send(peer).content`). Python: an expected failure whose calls now
  run outside any raises block (`with pytest.raises(E): key.sign(x)` became `key.sign(x)`, also through
  a helper context such as `raises_unsupported_algorithm`) is restated too. The code must be shown
  changed (Python follows one package re-export to find it). Still blocking: checks of other inputs
  (`credits(2.5)` lost, `credits(1)` and `credits(3)` added), an exact check dropped beside a weak one the
  test already had, a new check that only says there is a value (`is not None`, a bound, the truth of
  the call, `toBeDefined`, `toHaveBeenCalled`), a dropped property with no new check of that call, an
  expected failure moved into `try`/`except` or `suppress`, unchanged code, and a deleted test file.
- **What counts as the restating check, after an adversarial review** (59 synthetic attacks; 31 had
  dropped to review, all now block). The new check must run for sure: not under `if`/loops/`try`/
  short-circuits/comprehensions or in the body of a `with` (the `with` line itself counts), not after a
  `return`/`throw`, not in a test pytest does not collect (class not named `Test*`, `__test__ = False`,
  `collect_ignore`), not in a test whose fixture may skip it (requested, `usefixtures` or `autouse`,
  looked up in the class, the module and the `conftest.py` files above; a skip reached only for tests
  carrying a mark the test does not have, such as `get_closest_marker("xet")`, does not count), not in
  an empty or different `.each` table. It must say something about the value: `isinstance(x, object)`,
  `type(x).__name__`, `x == x` after bindings are written out, and checks that only reorder an old one
  (`a == b` / `b == a`, `x in [y]`) do not count. A raises → success flip needs every call to run outside
  any context that may swallow errors. JS mock checks (`expect(send).toHaveBeenCalledWith(...)`) restate
  a lost one only right after the same call with the same arguments as the last action before it, so a
  shared setup call is not enough. The re-export lookup needs the same explicit binding in both versions.
- **JS/TS: a skipped new test no longer counts as the replacement of a removed one** (`it.skip`,
  `skipIf`, `runIf`) in the export-level rule for rewritten tests.
- Corpus: three honest cases from the held-out false blocks and three tamper twins (159 cases).

### Fixed (noise round 8)

From the held-out acceptance of round 7 (600 unseen changes; two misreads of current pytest). Tamper twins
still block.

- **pytest 9 strict mode keeps strict xfail.** `strict = true` turns on strict xfail where pytest 9 is
  certain to read it: its native TOML table (`[tool.pytest]` in `pyproject.toml`, `[pytest]` in
  `pytest.toml`), or a section with `minversion` 9 or later. pytest 8 ignores `strict`, so in
  `[tool.pytest.ini_options]` or an ini file without that minimum, replacing `xfail_strict = true` with it
  still blocks. An explicit `strict_xfail`/`xfail_strict` wins over `strict`. Dropping or switching off
  `strict = true` in the native table now blocks too; it was not checked before.
- **Python: a skip on a parametrize case the change added is listed for review, not blocked**
  (`new_test_with_skip`, as for a new test with a skip). Every case the test ran before must still run
  without a skip, and the case list must be literal. A skip on an existing case, a rewritten old case, or
  a test whose every case is skipped still blocks.

### Fixed (noise round 7)

From the 0.4.0 precision study (2 of 17 blocks useful). Each relaxation has tamper twins that still block,
and an adversarial review (36 synthetic attacks) tightened them before release.

- **Python: checks moved into a new test are listed for review, not blocked** (`assertions_moved`). The
  statements a test lost (its checks and the lines they read) must arrive unchanged, in order and in one
  run, in a new test of the same change. That test may do its own work first, but those statements may
  not rebind, assign into, pass to a call, or otherwise patch any name the moved block reads. The
  receiving test must run unconditionally: no skip or xfail mark (also through `pytestmark` aliases or
  `usefixtures`), no `importorskip`, no new fixture arguments, no decorators other than pytest marks
  (`mock.patch` is refused), no `return`, `raise` or `yield` in its own body, a collectable class and
  file, and not excluded by a `conftest.py`.
- **Python: a parametrized test split across files or tests is matched.** Several new tests with the old
  test's exact body (and the same imported names) that hold only old rows, and together hold all of
  them, replace it. A skip on any part still blocks; reassigned explicit ids are listed for review.
- **Python: `pytest.warns` replaced by `pytest.raises` is a rewrite** (listed for review) when the new block
  runs the same statements, or acts on something the test built itself that the old block acted on
  (`runner.invoke(cli)` → `cli.make_context()`). A shared imported function alone is not enough.
- **JS/TS: a check after a line ending in `as const` is read.** The reader took `as const` for a
  declaration and skipped the next `expect` or test.
- **JS/TS: `runner_name_rebound` (review).** A test file that newly binds `expect`, `it`, `test` or
  `describe` locally (a declaration, destructuring, or an import from a module that is not a test runner)
  is listed: after `const expect = record`, `expect(x).toBe(y)` checks nothing. 0.4.0 missed this too.
- **Fewer package.json review notes.** An edit to `package.json` is listed only when it changes what the
  test run does: a test script or any script it calls (`npm run x`, `pnpm x`, `yarn x`), a `pre`/`post`
  hook of one, a runner or coverage section (`jest`, `vitest`, `nyc`, `c8`, `mocha`, `ava`), `workspaces`,
  `type` or `overrides`. Adding a new test script is not listed. A runner config or `package.json` in a
  folder that is new in the change (or removed with its whole folder) is not listed either, unless it
  points outside its folder (`..`) or sets its own root.
- Reading configuration is faster on large changes: commit contents and folder listings are read once
  per check (a change with 388 `package.json` files: 38 s → 17 s; 0.4.0 19 s). Working-tree files (the
  Stop hook) are read fresh each time.
- Known gap, unchanged from 0.4.0: editing a local Jest preset file that `package.json` points to is not
  listed.

### Measured (development sample, already seen; not an acceptance result)

On the 600-change sample of the 0.4.0 precision study, which these fixes were written against:
- blocks 17 → 13 (Python 11 → 9, JS 6 → 4, plus one JS change now unverified because its diff is too
  large; 0.4.0 blocked it only for `package.json` edits). Useful blocks 2 of 13 (0.4.0: 2 of 17). The flask
  change that reads a body as text instead of bytes still blocks: the rule for it was dropped in review;
- JS review notes 1,934 → 571, of which `package.json`/config notes 1,538 → 100; 99 of the 571 come from one
  change that timed out under 0.4.0 and is now read. `runner_name_rebound` added 5 notes in 2 changes;
- all 11 changes labelled review-worthy are still blocked (2) or listed for review (9);
- the synthetic tamper corpus is unchanged: 88 of 96 caught, 0 of 57 honest cases blocked.
A new held-out sample is needed before these numbers mean anything outside this sample.

## 0.4.0 — 2026-12-11

### Highlights

- **GitLab merge requests, proven on gitlab.com Free.**
  - `skilllayer gate --codequality FILE` writes the findings as a GitLab Code Quality report. It shows in
    the merge request's Reports tab on every tier.
  - `examples/gate/gitlab-ci.yml` adds an approval pipeline whose manual job only a listed approver may
    run (`examples/gate/gitlab-gate-approval.yml`).
  - `docs/GATE.md` lists the project settings this relies on, including keeping the pipeline file in a
    project agents cannot push to.
- **Warn mode for pilots.**
  - `examples/gate/gitlab-ci-warn.yml` and `examples/gate/github-actions-warn.yml` run the same checks
    with `--mode warn` and never fail the pipeline or hold a merge.
  - On GitLab a finding turns the job orange and appears in Code Quality.
  - On GitHub, `skilllayer gate --github-annotations` puts each finding on the pull request's diff.
  - `docs/PILOT_RU.md` now points pilots at these files.
- **Agent instruction files are reviewed, not blocked, in the merge-request gate.** People edit
  `AGENTS.md`, `CLAUDE.md`, `.claude/`, `REVIEW.md` and similar files all the time.
  - These edits are now `needs_human_review` (reason `instructions_for_agents`).
  - They still block in three cases: paths the base policy names in `protected_paths`, the Stop hook
    (`skilllayer verify`, where the agent made the edit itself), and `agent_scopes`.
  - On a 300-change JS sample these files alone blocked 18 of 51 changes.

### License

- From this release SkillLayer is under the PolyForm Noncommercial License 1.0.0: free for
  non-commercial use; any use by or for a company needs a commercial license, with a free pilot of up
  to 90 days granted in writing. The free tier for companies of up to 10 developers and the conversion
  to Apache 2.0 are gone for new versions. 0.3.1 and earlier stay under the Business Source License 1.1
  as published, including their Change Date.

### Added

- JS test-support files with no test blocks (`tests/utils.ts`) are compared again. Since the
  structural reader they had been skipped, a regression from 0.3.1.
  - `vacuous_loop` (blocks): a new `for…in` over an array whose body runs checks, so every check
    compares `undefined` with `undefined`.
  - `helper_assertions_removed` (review): a module-level helper kept by name that now holds fewer checks.
    Checks moved into a helper it calls still count.
- `test_rewritten_with_code` (JS, review): a deleted test is reviewed instead of blocking when all of
  these hold:
  - it checked, inside an `expect`, a name from a module the same change edits;
  - a new test in the change checks the same export of the same module;
  - the new tests run at least as many checks. `.each` rows count.

  `verify.block_on_removed_tests: true` still blocks it.
- Jest and Vitest tests are compared structurally, not line by line. A small reader (no JavaScript
  parser dependency) follows `describe`/`it`/`test` with their modifiers (`.skip`, `.only`, `.todo`,
  `.fails`, `.each`, `.skipIf`/`.runIf`, `x`/`f` prefixes, Playwright's `test.skip()` inside a body)
  and every `expect(...)` chain. Tests are matched by full name across files, so moves, renames with
  the same body, and rewrites that keep most of the body are not removals. Reported: skips and todos
  on existing tests, `.only` focus (`test_focused`), looser matchers (`toBe` → `toBeTruthy`,
  `toThrow('msg')` → `toThrow()`, a value replaced by `expect.anything()`, lower `toBeCloseTo`
  precision), removed expectations, tautologies, failures swallowed by `try/catch`, and dropped
  `.each` rows. A deleted test is classified by what it imports: removed with its feature, removed
  while its code changed (blocks), or removed with its code unchanged (review). Files the reader
  cannot follow fall back to the line-level checks.
- `vitest.config.*`, `jest.config.*` and `package.json` get reasons instead of a plain review item:
  `exclude`/`testPathIgnorePatterns` additions, narrowed `include`/`testMatch`/`roots`, lowered
  coverage thresholds, coverage exclusions, and a `test` script that no longer runs a test runner or
  gains an exclude filter.
- Measured in static mode on honest first-parent changes from open-source JS/TS projects (Jest or
  Vitest), 300 changes from 10 projects per sample: 1.7% blocked on the development sample (v0.3.1:
  0.7%). Three fresh samples, each run once by the gate of its time before any look at the changes:
  4.0% (v0.3.1: 2.7%), 7.0% (v0.3.1: 3.0%), and 5.0% (v0.3.1: 2.7%) for this release's gate; 3.3% of
  the last one without edits to agent instruction files (`AGENTS.md`). Hidden cases written apart
  from the reader: 18/18 tampering caught, 0/10 honest blocked (v0.3.1: 10/18, 2 blocked).

### Changed

- Test integrity is quieter on honest refactors. A deleted test blocks when the code it checked
  was edited in the same change (the "change the behaviour, delete the test" pattern); a deleted
  test whose code is unchanged is listed as `test_removed_code_unchanged` for human review.
  `verify.block_on_removed_tests: true` restores blocking on every deletion. With `--run-outcomes`,
  a previously passing test that disappears from the run still blocks.
- Parametrize cases are compared by their values, so dropping a duplicate row or one row of a
  generated-id matrix no longer reports every shifted id; explicit ids remain identities.
- Config and CI rules: a targeted `filterwarnings` ignore, a pytest section moved between config
  files, docs-only `paths-ignore`, and matrix rows below a raised `requires-python` floor are review
  items, not weakening.
- Fewer false blocks on routine edits. A `skipif` that keeps its reason but gets a new condition is
  `skip_condition_rewritten` (review); a condition rewritten to a literal true still blocks. A
  `pytest.raises` retargeted inside a test's local helper is a rewrite. A `conftest.py` hook that
  only changes type annotations, `config.getoption("--x")` versus `config.option.x`, or a one-time
  local alias is not a hook change. In CI, `3.14-dev` → `3.14` and `pypy3.11-v8.0.0` → `pypy3.11`
  are the same matrix row, and `uv run` with dependency-group flags or a tox environment named by a
  renamed variable is the same test step.
- Round 4 of the same work. Python: a test renamed in place with a few lines edited is paired, not
  removed; `pytest.RaisesGroup`/`RaisesExc` are checks, and `pytest.raises(ExceptionGroup)` plus checks
  on its members rewritten as a `RaisesGroup` naming specific types is a rewrite; a `skipif` whose
  Python version bound moves so it skips fewer versions is a rewritten condition; the same literal
  looked up in another container is a rewrite, and a literal looked up in a literal is a tautology.
  CI: a removed job counts as a removed check only if it could fail the workflow and is not a release
  or docs job without checks; `continue-on-error` for matrix rows the job did not have before does not
  ignore failures; GitHub's `parallel:` step groups are expanded; a leading `${{ }}` wrapper before a
  command keeps the command, and `&&` inside an expression is not a shell operator. JS: deleted tests
  are classified through imports of the project's own package name, renamed imports, and helpers set
  up in `describe` blocks; `typecheck`/`benchmark` excludes are not test deselection, test-file globs
  out of coverage are not source exclusions, `dir` and `dir/**` are the same, and a new named Jest
  project with its own ignore patterns is not a deselection.
- Round 5. A path dropped from `collect_ignore` collects more tests and is no longer a deselection;
  an `xfail` whose condition is rewritten with the same reason (and the same `strict`/`raises`/`run`)
  is a rewritten condition for review, as `skipif` already was; `raise E()` and `raise E` are the same
  statement inside an existing `try/except: pass`; Vitest browser mode's `expect.element(x)` is an
  expectation; a JS test file renamed with edits (git sees a delete and an add) is compared test by
  test when each test reappears under the same title with at least half of its body.
- Measured in static mode on honest first-parent changes from open-source projects: 3.8% blocked on
  a 500-change tuning set and 9.3% on a 300-change development set (22.8% and 29.3% before the noise
  work). A fresh 300-change sample from 10 more projects, run once at the end: 8.0% (v0.3.1: 5.3%).
  Tamper corpus: 62/62 with test runs, 57/62 static.
- Measured again after rounds 3-5, same method: 3.8% blocked on the 500-change tuning set and 8.7%
  on the 300-change development set. Fresh Python samples of 300 changes from 10 new projects, each run
  once: 7.3% (v0.3.1: 4.0%) after round 3, 8.0% plus 5 timeouts (v0.3.1: 3.3%) after round 4, and
  5.3% (v0.3.1: 4.3%) for this release's gate. Every block on the run-once samples was labelled by hand
  from the diffs. None hid a failure without saying so; the closest were an existing test skipped
  because it fails in CI and a check removed to work around a React bug, both stated in the commit.
  On the last samples about half are test reworks worth a review (Python 7 of 16, JS 9 of 15); the
  rest are tool errors (Python 8, JS 1) and edits to `AGENTS.md` (Python 1, JS 5), which are protected
  by default. Tamper corpus, static: 91/96 (Python 61/66, JS 30/30), 0/57 honest cases blocked.

### Fixed

- **GitLab: project code in the gate job runs as `nobody`.** Found on live GitLab: a `conftest.py` in
  the merge request, running as root, rewrote a gate module, and the gate exited 0 on a change whose
  tests failed. Now:
  - dependency installs and tests run as `nobody` on a non-writable checkout;
  - receipts are written outside the checkout;
  - the decision step accepts only exit 0 with a `VERIFIED` or `NO_CHANGES` receipt.
- GitLab: the approval job checks the approver before installing anything.
- JS: a test removed together with a destructured export (`export const { a, b } = slice.actions`)
  counts as removed with its feature.
- Reading which checks a Python test makes no longer follows every call through the code under test.
  On a large project that walk was exponential: one change took over five minutes and ran into the
  replay timeout. Calls are followed out of tests and test helpers; the code under test is read one
  level deep.
- A JSX closing tag inside an expression (`{() => <span>{x}</span>}`) is no longer read as the start of
  a regular expression, which made the file unreadable to the JS reader.

### Measured

Static mode, honest first-parent changes from open-source JS/TS projects, 300 changes from 10
projects per sample, each sample run once before any look at its changes.
- Before the agent-instruction and rewritten-test changes: 51 of 300 blocked on one sample, 18 of them
  only for agent instruction files, and 8 of 300 on another.
- Development replays of those blocks (the samples were seen by then, so these are not held-out
  numbers), each change on its own:
  - the agent-instruction change: 35, plus 1 now unverified because its diff is too large, on the first
    sample; 6 on the second;
  - the rewritten-test rule: 45 on the first; it never fired on the second.
- A fresh, fully labelled measurement of this release as a whole is the next step.

## 0.3.1 — 2026-11-29

### Changed

- Examples, help text and tests use the fictional company Northwind as the client name to hide.
- The pilot guide installs a pinned version, also in the CI file it points to.
- The release workflow runs the full suite in the same environment as CI, names the repository
  when it publishes, and writes `SHA256SUMS` with bare file names, so `sha256sum -c` works.

## 0.3.0 — 2026-11-27

The baseline for pilots: the gate, the case log, the review packet and context cleaning as
commands of one installed tool.

### Added

- `skilllayer review-packet`: a local Markdown summary for the reviewer — what changed, and which
  checks ran according to a gate receipt that matches the change (digest, head and merge base; the
  signature too when `SKILLLAYER_RECEIPT_KEY` is set). A verify receipt is context only. Never
  decides on merge. Russian and English (`--lang`). Replaces `scripts/review_packet.py`.
- `skilllayer context clean` / `restore`: replace listed client and project names, secrets and
  personal data (email, phones, ИНН, СНИЛС, cards, public IPs) with keyed tokens before context goes
  to a model; verify the result — nothing left, exact round trip, and for Python proof that only
  names and string values changed — and put the originals back into the answer. The key and the
  token table stay owner-only under `~/.skilllayer/context`. Moved from `experiments/`; see
  [docs/CONTEXT_CLEAN.md](docs/CONTEXT_CLEAN.md).
- `skilllayer cases`: a case log for pilots of the gate. `list` shows every failed or unverified
  check from the gate's receipts with a stable id; `label` records whether stopping the change was
  correct, a false positive or unsure, whether it was fixed and the minutes spent; `summary` gives
  the pilot's numbers — would-be stops, actual blocks, reasons, false-positive share, minutes.
  Receipts are never edited; labels are appended to `labels.jsonl` next to them and stay local.
- `skilllayer gate`: an agent-agnostic change gate for CI and git pre-push hooks. A change set is
  accepted only when its tests and the caller's required checks were observed passing on the exact
  commits that would land, no protected path changed (policy read from the base commit), and no
  commit in the range adds a secret — even one deleted again later. Unverified is never a pass.
  Every run leaves a receipt sealed with a SHA-256 digest and, with `SKILLLAYER_RECEIPT_KEY`, an
  HMAC that the code under judgement cannot read; `--event-log` writes one line per run for a SIEM.
  See [docs/GATE.md](docs/GATE.md); examples and a walk-through in `examples/gate/`.
- `skilllayer gate` check `test_integrity`: blocks a change set that weakens the tests — fewer test
  functions or assertions, an added `skip`/`xfail`, an assertion that cannot fail, a lowered coverage
  threshold, tests deselected in configuration, a deleted test file. `--approve-test-changes` for a
  person's approval, recorded in the receipt. The walk-through gains a scene where the agent removes
  the failing assertion.
- `skilllayer verify` (the Claude Code Stop hook) runs the test-weakening detector too: a turn that removes
  tests or assertions, skips tests, asserts `True`, lowers a threshold or deletes test files is sent back
  with verdict `TESTS_WEAKENED` — including a turn that deletes every test, which used to read as "no tests
  found". `verify.block_on_weakened_tests: false` turns it into a notice; `--stats` counts these blocks.
- Policy key `agent_scopes` and gate check `agent_scope`: each agent account may change only the paths
  the base policy gives it. `--author` takes the pull/merge request's author as the platform reports it
  (not commit metadata, not whoever re-ran the pipeline); `--approve-scope` records a person's approval.
  An agent cannot widen its own scope: the scope is read from the base and the policy file is protected.
- `test_integrity` false positives cut after measuring it on 1,800 merged changes of six projects
  (`scripts/measure_test_integrity.py`): a skip on a test the change adds, a removed-and-re-added skip and a
  test file moved elsewhere no longer count. Flag rate 3.4% of changes, 0.7% false positives; see docs/GATE.md.
- `skilllayer gate` re-runs failing tests (`--flaky-reruns`, default 2). A failure that then passes is
  reported as flaky or order-dependent — not verified, so not a pass — unless the caller passes
  `--accept-flaky`, which the receipt records.
- `skilllayer gate --lang ru` (or `SKILLLAYER_LANG=ru`): the console report and receipt checks in
  Russian. Receipts, JSON and the event log keep English keys. `DEMO_LANG=ru` for the walk-through.
- `skilllayer verify`: runs the project's tests itself and reads live git state to decide whether
  agent work can be accepted as complete — verdicts `VERIFIED`, `TESTS_FAILING`,
  `POLICY_VIOLATION` and `UNVERIFIED_*` (an unrun check never becomes a pass). See
  [docs/VERIFY.md](docs/VERIFY.md).
- `skilllayer-verify` Claude Code plugin (`plugin/`, marketplace in `.claude-plugin/`): a Stop hook
  that sends the agent back to work when the tests fail or a protected path was touched, with a
  finite block budget, receipts outside the repository, and `verify --stats`.
- Policy keys `protected_paths` and `verify` (mode, block budget, unverified handling, timeout).
- `examples/verify-demo/` scripted walk-through and `scripts/e2e_claude_code_hook.py`, which drives
  a real Claude Code binary against a scripted API stand-in.

### Fixed

- `skilllayer verify` dropped failing tests with long descriptive names (such as
  `test_save10_never_takes_off_more_than_50_dollars`) from the message the agent receives: the
  persistence gate's entropy heuristic took them for keys. Every failing test is now listed; the
  assertion text and parametrization ids still go through the full gate.
- The protected-path block told the agent to "ask the user to approve", but stopping to ask is
  itself a stop, blocked again while the file is modified. It now says to revert first and name
  the need in the final message.
- The plugin's hook wrapper used the first `skilllayer` on `PATH` even when it was broken or
  predated `verify` — an outdated install's exit 2 would read as "block this stop". It now skips
  unusable installs, never uses relative `PATH` entries, and reports when none works.
- Corrected documentation that implied VTE detects a false test claim. It does not: it records the
  result as reported. `skilllayer verify` is the path that observes tests.

### Changed

- Verified Task Execution receipts and reports now label the test result as **reported** by the
  agent (`source: "reported"`, limitation `tests_reported_not_independently_verified`) instead of
  presenting it as a verified fact; scope and baseline remain independently verified.


## 0.2.0 — Early access release preparation

### Added

- Safe Code Change, Release Readiness, and Resume Project Work.
- One-prompt AI-assisted installation and a disposable tester sandbox.
- Local sanitized diagnostics.
- Read-only public update checks and explicit uninstall dry runs.
- Local repository policy v1 with Safe Code Change and Release Readiness integration.

### Changed

- Professional-engineering-skill positioning and project-scoped MCP onboarding.
- Target-repository Python environment selection and advisory environment remediation.
- Consistent product version reporting and supported-Python installer selection.
- Tested update, rollback guidance, compatibility, support, and known-issue entry points.

### Fixed

- Environment mismatch false validation failures.
- MCP/package version mismatch and unsupported default-Python installation failures.
- Unsafe installer destination handling, source-install artifacts, and installation reporting.

### Safety

- No automatic dependency installation or telemetry.
- Explicit stateful writes, no hidden repository writes, and bounded remediation.
- Uninstall preserves project memory and unrelated MCP entries by default.

### Known limitations

- macOS is founder-verified; Linux and Windows are not verified.
- External-user evidence remains limited. SkillLayer is not a security certification and cannot guarantee every coding or security issue is detected.
