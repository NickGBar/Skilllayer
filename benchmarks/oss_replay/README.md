# OSS test-integrity replay

The [plan](PLAN.md) defines the frozen first-parent sample and how findings are
scored. The [sample manifest](results/2026-12-08_sample.json) records the exact
default-branch tips and 500 parent/commit pairs. The
[summary](results/2026-12-08_summary.md) describes the paired results and
proposed detector changes.
The [ti-noise-001 replay](results/2026-12-08_ti-noise-001.md) compares the
configuration and static integrity changes against both published baselines.

The replay runs only the protected-path and test-integrity checks. It never
checks out or executes a target project's code and never runs its test suite.
The baseline reads the defaults from origin/main v0.3.1. The snapshot reads
the defaults from the snapshot branch. Each version reads project policy, if
present, from the first parent. The JSON keeps paths and line numbers for
findings. A null line is a path-level finding or a detector finding without a
line. The old gate does not identify the protection group. Human labels and
rationales are attached to blocked changes in the dated result JSON.

## Reproduce the run

Use the same Python dependencies as the gate checkout. From the SkillLayer
worktree root, prepare the ignored cache. Filtered clones record the advertised
default heads. Separate full single-branch clones supply the historical blobs
so the replay and review stay offline. These are the only network operations.

```sh
mkdir -p .replay-cache/filtered .replay-cache/repos .replay-cache/origin-main
for repo in psf/requests pallets/flask pallets/click python-attrs/attrs \
  encode/httpx Textualize/rich psf/black pytest-dev/pytest pypa/packaging \
  more-itertools/more-itertools
do
  name=${repo#*/}
  git clone --filter=blob:none --single-branch --no-checkout "https://github.com/$repo.git" ".replay-cache/filtered/$name"
  git clone --single-branch --no-checkout "https://github.com/$repo.git" ".replay-cache/repos/$name"
done
git archive 58d5d1c8f383d9b33e0b1f0d2cb0dc6b8504c993 src | tar -x -C .replay-cache/origin-main
```

For the dated sample, use the checked-in manifest as the input. A fresh
`sample` invocation records the new tips and could select different SHAs.

```sh
sample=benchmarks/oss_replay/results/2026-12-08_sample.json
PYTHONPATH=src python scripts/ti_oss_replay.py run --sample "$sample" \
  --repos .replay-cache/repos --gate-src .replay-cache/origin-main/src \
  --gate-version v0.3.1 --gate-sha 58d5d1c8f383d9b33e0b1f0d2cb0dc6b8504c993 \
  --output .replay-cache/v0.3.1.json
PYTHONPATH=src python scripts/ti_oss_replay.py run --sample "$sample" \
  --repos .replay-cache/repos --gate-src src \
  --gate-version snapshot --gate-sha f969c5573422012cbafc0ce21c5e88904d0bfcd2 \
  --output .replay-cache/snapshot.json
```

For another version, pass its `src` directory, label and SHA with the same
manifest. The worker uses that directory as `PYTHONPATH`. Each invocation
writes raw outcomes to a new file. For a new sample, use
`sample --filtered .replay-cache/filtered --repos .replay-cache/repos --date YYYY-MM-DD --output FILE`.

For `ti-noise-001`, use `--gate-src src --gate-version ti-noise-001` and
`--gate-sha "$(git rev-parse HEAD)"` from the working tree containing the
changes. The result records the base commit and identifies the working-tree
Python source by digest.

The rates reflect these ten recent histories and two static checks. A merged
change can still weaken tests. Independent review agreement is pending.
