# Changed-line results

## Config credentials and password-only Redis

| Detector | Before recall | After recall | Before false positives | After false positives |
| --- | ---: | ---: | ---: | ---: |
| Gate | 75/88 | 88/88 | 1/82 | 1/82 |
| Gitleaks 8.30.1 | 74/88 | 74/88 | 7/82 | 7/82 |

Gate caught 11/11 new config credentials and 3/3 password-only Redis URLs, up from 1/11 and 0/3. Gitleaks caught 10/11 and 0/3. Both caught the alphanumeric 50-character Python `SECRET_KEY` after the update. Gate also caught the punctuation-bearing settings secret. Gate cleared all 13 new negatives. Gitleaks flagged two of them. The previous 143 cases retained their scores in both tools. Gate caught 74/74 and flagged 1/69, and gitleaks caught 64/74 and flagged 5/69. The Gate false positive remains the unlabeled JWT in ordinary test-data JSON.

The baseline was `5626cf5d21e95a99d23b490534a02cfa47b88aaf`. Both runs used seed `12082026` and the pinned, checksum-verified binary. With seed `12082027`, Gate again improved from 75/88 to 88/88 with 1/82 false positives in both runs. Gitleaks caught 72/88 with 7/82 false positives in both runs for that seed. The held-out real-history replay is pending.

## Noise reduction

| Detector | Before recall | After recall | Before false positives | After false positives |
| --- | ---: | ---: | ---: | ---: |
| Gate | 74/74 | 74/74 | 8/69 | 1/69 |
| Gitleaks 8.30.1 | 64/74 | 64/74 | 5/69 | 5/69 |

Gate cleared two unquoted source references, three placeholder URLs, and two explicitly labeled JWT examples. It still blocks the unlabeled JWT in ordinary test-data JSON. New positives include a quoted source token, a source JWT, a credential URL in documentation, provider keys in documentation and JSON, and a private TLS key under `tests/certs/`.

The expanded [before run](noise-before.json) used the uncommitted detector from the previous round. The [after run](noise-after.json) used this worktree. Both used seed `12082026` and the same checksum-verified binary. Gate and gitleaks retained their scores on the original 129 cases.

## Original corpus

On 68 positive and 61 negative synthetic cases, Gate recall rose from **12/68 (17.6%)** to **68/68 (100%)**. False positives fell from **10/61 (16.4%)** to **0/61 (0%)**. Gitleaks 8.30.1 caught **59/68 (86.8%)** and flagged **2/61 (3.3%)** in both runs.

| Provider or form | Gate before recall | Gate before false positives | Gate after recall | Gate after false positives | Gitleaks before and after recall | Gitleaks before and after false positives |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| AWS | 2/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| Anthropic | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| Credential URL | 0/4 | 0/2 | 4/4 | 0/2 | 0/4 | 0/2 |
| Docker Hub | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| Generic | 2/8 | 10/21 | 8/8 | 0/21 | 6/8 | 2/21 |
| GitHub | 3/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| GitLab | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| Google | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| Hugging Face | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| JWT | 0/4 | 0/1 | 4/4 | 0/1 | 4/4 | 0/1 |
| OpenAI | 1/4 | 0/3 | 4/4 | 0/3 | 1/4 | 0/3 |
| Private Key | 4/4 | 0/1 | 4/4 | 0/1 | 4/4 | 0/1 |
| PyPI | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| SendGrid | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| Slack | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| Stripe | 0/4 | 0/3 | 4/4 | 0/3 | 4/4 | 0/3 |
| **Total** | 12/68 | 10/61 | 68/68 | 0/61 | 59/68 | 2/61 |

Gitleaks missed three OpenAI project or service-account cases, four password-bearing URLs, the notebook assignment and the plain Bearer credential in this corpus. Its false positives were a labeled test fixture and a UUID assigned to a cache key. Gate met both targets on this corpus.

The [baseline JSON](before.json) and [updated JSON](after.json) record per-case outcomes. Both used seed `12082026` and the same checksum-verified gitleaks 8.30.1 binary. Repeating both runs with seed `12082027` produced the same totals for each detector.
