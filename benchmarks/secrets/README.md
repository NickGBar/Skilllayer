# Changed-line secret detection benchmark

The corpus has 88 positive and 82 negative base/head pairs. The original 129 cases remain available with `--original-corpus`, and the 143 cases from the noise-reduction round are available with `--noise-corpus`. The templates cover Python, YAML, TOML, INI, properties, Docker Compose, JSON, Dockerfile, notebook, dotenv, and documentation. Credential bodies are seeded random data generated in a temporary directory.

Run from the repository root with Python 3.10+ and Git on macOS or Linux.

```sh
PYTHONPATH=src python scripts/secrets_compare.py --baseline --baseline-revision 5626cf5 --output .compare-bin/config-before.json
PYTHONPATH=src python scripts/secrets_compare.py --baseline-revision 5626cf5 --output .compare-bin/config-after.json
PYTHONPATH=src python scripts/secrets_compare.py --noise-corpus --output .compare-bin/noise-current.json
PYTHONPATH=src python scripts/secrets_compare.py --original-corpus --baseline --output .compare-bin/original-before.json
PYTHONPATH=src python scripts/secrets_compare.py --original-corpus --output .compare-bin/original-current.json
PYTHONPATH=src python -m pytest -q benchmarks/secrets/test_patterns.py tests/test_detect_secrets_semantics.py tests/test_detect_secrets_workflow.py tests/test_context_clean.py tests/test_gate.py tests/test_gate_cases.py tests/test_verify.py tests/test_verify_hook.py
```

The script verifies the [published SHA-256 checksums](https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_checksums.txt) for the pinned gitleaks 8.30.1 archive and caches the archive and binary in `.compare-bin/`. Later runs verify and reuse the cache offline. Use `--seed` to vary the generated values while keeping the templates and labels fixed.

## Scoring

The benchmark stages each base/head pair in a temporary Git index and computes a zero-context Git diff. It supplies the diff to the production Gate parser with a synthetic history header. With `--baseline`, the parser uses the pattern table and fixture classifier from `--baseline-revision`, which defaults to `b1aac620ed6604f76bf8c17143b8cc11fe715b3e`. The benchmark uses Git trees without creating commits.

Gitleaks runs in [directory mode](https://github.com/gitleaks/gitleaks/blob/v8.30.1/README.md#dir) with its default rules and a redacted report. The temporary scan directory retains each path and file name, with unchanged head lines blanked to preserve line numbers. Both tools receive only added text.

Each positive is scored once if a Gate blocking finding or a gitleaks finding covers the designated added line. For private keys, that line is the opening marker. Any blocking finding for a negative counts once as a false positive. Gate fixture notes are advisory and excluded from the blocking score. The JSON reports retain case IDs, labels, counts, and pattern or rule IDs. [Paired results](results/summary.md)

Credential keywords can appear as a delimited or camel-case part anywhere in an assignment name. The repository scan accepts bare generic values in configuration files. Gate sees one added line at a time and infers bare scalars from standalone assignments, including Docker Compose list items. Outside uppercase environment assignments, inferred bare values need stronger evidence such as hexadecimal text or mixed case with digits or frequent case changes. Dotted code references and values followed by expressions are filtered. TOML string credentials are quoted.

Credential URL matching checks the decoded password and filters example hosts in prose. It accepts strong passwords for local services in uppercase environment assignments and supports standalone or assigned Redis URLs with an empty username. Explicit `Example JWT:` lines emit an advisory finding for the labeled token. Unlabeled JWTs in documentation and ordinary test data can still block. Provider-key and private-key rules still apply, with the existing Gate fixture treatment.

The corpus measures the listed shapes and placements. Performance on real histories, opaque tokens outside the sampled formats, low-entropy passwords, and secrets split across diff hunks remains unmeasured.

## Format references

The templates use public provider documentation and examples. Where a provider documents a credential type without a fixed grammar, the lengths in the corpus represent sampled shapes.

- [GitHub credential types](https://docs.github.com/en/organizations/managing-programmatic-access-to-your-organization/github-credential-types) and [AWS IAM identifiers](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_identifiers.html)
- [Stripe API keys](https://docs.stripe.com/keys), [Stripe webhook signatures](https://docs.stripe.com/webhooks/signature) and [Slack tokens](https://docs.slack.dev/authentication/tokens)
- [Google Cloud API keys](https://cloud.google.com/docs/authentication/api-keys) and [Google OAuth 2.0](https://developers.google.com/identity/protocols/oauth2/web-server)
- [OpenAI project and service-account keys](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform) and [Anthropic API authentication](https://platform.claude.com/docs/en/api/overview)
- [GitLab token types](https://docs.gitlab.com/security/tokens/), [SendGrid API keys](https://www.twilio.com/docs/sendgrid/ui/account-and-settings/api-keys) and [PyPI publishing tokens](https://docs.pypi.org/publishing/publishing-to-pypi/)
- [Hugging Face access tokens](https://huggingface.co/docs/hub/security-tokens) and [Docker Hub access tokens](https://docs.docker.com/security/access-tokens/)
- [JWT structure](https://datatracker.ietf.org/doc/html/rfc7519), [URI user information](https://datatracker.ietf.org/doc/html/rfc3986#section-3.2.1) and [PEM labels](https://datatracker.ietf.org/doc/html/rfc7468)
