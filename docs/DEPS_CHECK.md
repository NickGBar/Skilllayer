# Offline dependency vulnerability checks

`skilllayer deps-check` compares committed dependency pins at a Git ref and at
`HEAD`. It reports package versions present only in the head snapshot, including
new transitive pins in supported lockfiles. It deduplicates packages across files
by ecosystem, name, and version. When the previous version can be determined
unambiguously, the report shows it alongside the new version.

```sh
skilllayer deps-check --update-db
skilllayer deps-check --base origin/main
skilllayer deps-check --base origin/main --db ./osv-snapshot --json
```

Only `--update-db` contacts the network. It downloads the published PyPI and npm
snapshots and prints each source URL, byte count, and download timestamp.
The default directory is `~/.cache/skilllayer/osv/`. For an air-gapped check,
copy both `PyPI/all.zip` and `npm/all.zip` into the database directory and
preserve their modification times. The check uses those times to enforce a
maximum snapshot age of 30 days. Override it with `--max-db-age-days`.

Supported inputs are `requirements*.txt`, `poetry.lock`, `uv.lock`,
`Pipfile.lock`, and npm `package-lock.json` v2/v3. The check reads tracked
manifests throughout both commits. Requirements are evaluated as exact
`==` pins with optional `!=` exclusions. Named requirements without an exact
pin appear as `unpinned`. The check reads pins for every environment represented
in the manifests regardless of environment markers. It uses the pins already
present in supported files and skips local workspace links.

A finding includes the OSV ID, aliases, available severity, and the first
`fixed` boundary for the matched affected interval when provided. Related
OSV records can share aliases and each retains its own ID. The matcher uses
PEP 440 ordering for PyPI ecosystem ranges, SemVer ordering for npm and
`SEMVER` ranges, and explicitly affected versions. Withdrawn records are
ignored. Unsupported ranges, including `GIT`, appear as `not_verified`.

- Exit **0** means zero confirmed findings. Check the `not_verified` entries
  and `unpinned` changes for gaps.
- Exit **1** means at least one confirmed finding.
- Exit **2** means the command could not run, for example because the database
  is missing, stale, or unreadable.

Vulnerability data is provided by the [Open Source Vulnerabilities database
(OSV)](https://osv.dev/) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

## Published snapshot check

The refresh ran on 2026-12-08 (Asia/Novosibirsk) with a temporary `--db`
directory. The three offline scans reused that directory and used synthetic
Git commits containing only dependency manifests.

| Snapshot | Downloaded (UTC) | Bytes |
| --- | --- | ---: |
| [PyPI all.zip](https://storage.googleapis.com/osv-vulnerabilities/PyPI/all.zip) | 2026-12-07 21:03:31 | 38,553,574 |
| [npm all.zip](https://storage.googleapis.com/osv-vulnerabilities/npm/all.zip) | 2026-12-07 21:05:13 | 223,828,991 |

| Synthetic diff | Exit | Findings | Unverified |
| --- | ---: | --- | ---: |
| Add `Jinja2==3.1.5` in `requirements.txt` | 1 | `GHSA-cpwx-vrp4-4pq7` and `PYSEC-2026-1471`, both alias `CVE-2025-27516` and are fixed in 3.1.6 | 2 |
| Upgrade Jinja2 from 3.1.5 to 3.1.6 | 0 | None | 2 |
| Add `minimist@1.2.5` in npm lockfile v3 | 1 | `GHSA-xvch-5gv4-984h` (`CVE-2021-44906`), fixed in 1.2.6 | 0 |

The two unverified records in each Jinja2 scan, `PYSEC-2014-82` and
`PYSEC-2019-220`, contain unsupported `GIT` ranges.
