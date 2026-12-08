# OSS replay plan

Freeze the default-branch tip returned by the clone for each of psf/requests,
pallets/flask, pallets/click, python-attrs/attrs, encode/httpx, Textualize/rich,
psf/black, pytest-dev/pytest, pypa/packaging, and more-itertools/more-itertools.
Walking each tip in first-parent order, take the first 50 commits with a
changed path ending in `.py` on either side of the first-parent diff. Exclude
root commits because they have no first parent. Record tips, selected SHAs
and parent SHAs before evaluating either version. Do not substitute commits.

Run the corpus evaluator's static protected-path and test-integrity checks at
each pair, using each gate version's defaults and any project policy at the
parent. Use no approvals or project test execution. Apply a 60-second cap
per change. Count a completed change with a blocking check as block, other
completed changes as pass, and timeout or evaluation error as unverified.

Report block counts and rates over all sampled changes by repo and overall,
with pass and unverified counts alongside. Count each blocking finding kind
once per change and version. Keep informational findings in the raw output.

Review every blocked change using its first-parent diff and commit message.
Assign one category per version and change. Use weakening for a clear loss of
test protection, review_worthy when the change merits approval, fp_policy
when a correctly identified change should pass routine review, and fp_tool
when the detector misreads the diff. When several findings exist, classify by
the most consequential valid reason for the block. Include a brief rationale.
Quote the commit message only for weakening. Count patterns by affected
change and estimate fixes by how many blocks they could fully remove.

Compare paired results at the same SHAs. Pass to fp_tool or fp_policy block
is a false-positive regression. A prior weakening block becoming pass is a
coverage regression. A new review_worthy or weakening block is a separate
review or detection outcome. Also report block-to-pass changes and any
transition involving unverified separately. A second reviewer will assess
agreement on a blind sample later.
