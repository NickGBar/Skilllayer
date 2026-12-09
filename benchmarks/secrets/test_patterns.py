"""Detector regressions using generated values and no external scanner."""
from __future__ import annotations

import random
import string
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from skilllayer import gate
from skilllayer.runner.core import _SECRET_PATTERNS, _is_test_fixture_path, build_detect_secrets_artifacts

from corpus import SEED, cases, generate_token

PATTERNS = {entry["name"]: entry["pattern"] for entry in _SECRET_PATTERNS}


@pytest.mark.parametrize(("pattern", "form", "prefix_width"), [
    ("github_token", "github-fine", 11),
    ("aws_access_key", "aws-session", 4),
    ("stripe_secret", "stripe-live", 8),
    ("stripe_secret", "stripe-test", 8),
    ("stripe_secret", "stripe-restricted", 8),
    ("stripe_secret", "stripe-webhook", 6),
    ("slack_token", "slack-bot", 5),
    ("slack_token", "slack-user", 5),
    ("slack_token", "slack-app", 5),
    ("google_api_key", "google-key", 4),
    ("google_oauth_credential", "google-oauth", 5),
    ("google_oauth_credential", "google-client", 7),
    ("openai_api_key", "openai-project", 8),
    ("openai_api_key", "openai-service", 11),
    ("anthropic_api_key", "anthropic-key", 13),
    ("gitlab_token", "gitlab-pat", 6),
    ("gitlab_token", "gitlab-trigger", 6),
    ("gitlab_token", "gitlab-runner", 5),
    ("sendgrid_api_key", "sendgrid-key", 3),
    ("pypi_token", "pypi-token", 10),
    ("huggingface_token", "huggingface-token", 3),
    ("docker_hub_token", "docker-token", 9),
])
def test_provider_format_and_truncated_prefix(pattern, form, prefix_width):
    detector = PATTERNS[pattern]
    sample = generate_token(form, random.Random(SEED))
    assert detector.search(f'credential: "{sample}"')
    assert not detector.search(f'credential: "{sample[:prefix_width]}short"')
    assert not detector.search(f'credential: "zzz{sample}"')


def test_stripe_publishable_key_is_excluded():
    value = generate_token("stripe-live", random.Random(SEED))
    assert not PATTERNS["stripe_secret"].search("pk_" + value[3:])


@pytest.mark.parametrize("template", [
    '"AWS_SECRET_ACCESS_KEY": "{}"',
    "AWS_SECRET_ACCESS_KEY: '{}'",
    "ENV AWS_SECRET_ACCESS_KEY={}",
])
def test_aws_secret_assignments_require_the_full_value(template):
    secret = generate_token("aws-secret", random.Random(SEED))
    detector = PATTERNS["aws_secret_key"]
    assert detector.search(template.format(secret))
    assert not detector.search(template.format(secret + "X"))
    assert not detector.search(template.format(secret[:-1]))


@pytest.mark.parametrize(("pattern", "template"), [
    ("generic_api_key", '  "serviceApiKey": "{}"'),
    ("generic_api_key", 'client-api-secret: "{}"'),
    ("generic_api_key", "ENV INTERNAL_API_KEY={}"),
    ("generic_token", 'client-secret: "{}"'),
    ("generic_token", r'"internal_api_token = \"{}\""'),
    ("generic_token", 'password = "{}"'),
    ("generic_token", "ENV APP_PASSWORD={}"),
    ("generic_token", 'SECRET_KEY = "{}"'),
    ("generic_token", 'access_token_secret = "{}"'),
    ("generic_token", 'db_password_prod = "{}"'),
    ("generic_token", 'privateKeyValue = "{}"'),
    ("generic_token", 'authTOKENSuffix = "{}"'),
    ("generic_api_key", 'serviceAPIKeyValue = "{}"'),
])
def test_keyword_assignments_require_a_nonplaceholder_value(pattern, template):
    value = generate_token("generic-value", random.Random(SEED))
    detector = PATTERNS[pattern]
    assert detector.search(template.format(value))
    for placeholder in ("<YOUR_KEY>", "xxxx" * 6, "${DEPLOYMENT_API_TOKEN}", "EXAMPLE_API_TOKEN_HERE"):
        assert not detector.search(template.format(placeholder))


def test_generic_match_skips_safe_assignment_then_finds_second_value():
    value = generate_token("generic-value", random.Random(SEED))
    line = 'password = ' f'"just-a-placeholder-value"; clientToken = "{value}"'
    match = PATTERNS["generic_token"].search(line)
    assert match and match["quoted"] == value


def test_generic_match_requires_a_keyword_boundary():
    value = generate_token("generic-value", random.Random(SEED))
    assert not PATTERNS["generic_token"].search(f'tokenizerPasswordless = "{value}"')
    assert not PATTERNS["generic_token"].search(f'monkeysecret = "{value}"')
    assert not PATTERNS["generic_token"].search(f'notsecret_key = "{value}"')
    assert not PATTERNS["generic_api_key"].search(f'api_keyring = "{value}"')


@pytest.mark.parametrize("template", [
    "secret_key : {}",
    "secret_key = {} # provisioned",
    "  - secret_key={}",
])
def test_bare_secret_assignment_requires_a_complete_scalar(template):
    detector = PATTERNS["generic_token"]
    value = generate_token("config-value", random.Random(SEED))
    assert detector.search(template.format(value))
    assert detector.search(template.format(generate_token("random-hex", random.Random(SEED))))
    letters_only = "".join(random.Random(SEED).choices(string.ascii_letters, k=32))
    assert detector.search(template.format(letters_only))
    for expression in (f"obj.x{value}", f"x{value}()", f"x{value} + suffix", f"x{value}; run()"):
        assert not detector.search(template.format(expression))


def test_bare_secret_assignment_keeps_repo_scan_path_policy(tmp_path):
    value = generate_token("config-value", random.Random(SEED))
    for name in ("settings.py", "settings.properties"):
        (tmp_path / name).write_text(f"SECRET_KEY = {value}\n", encoding="utf-8")
    (tmp_path / "settings.yaml").write_text(f"auth: {{token: {value}}}\n", encoding="utf-8")
    result = build_detect_secrets_artifacts(tmp_path)
    assert {(item["file"], item["pattern_name"]) for item in result["findings"]} == {
        ("settings.properties", "generic_token"),
        ("settings.yaml", "generic_token"),
    }


def test_file_scan_distinguishes_bare_config_values_from_source(tmp_path):
    value = generate_token("generic-value", random.Random(SEED))
    for file in ("config.py", "config.yaml", ".env.local"):
        (tmp_path / file).write_text(f"token = {value}\n", encoding="utf-8")
    result = build_detect_secrets_artifacts(tmp_path)
    assert {item["file"] for item in result["findings"]} == {"config.yaml", ".env.local"}


def test_jwt_requires_three_segments():
    jwt = PATTERNS["jwt"]
    stub = ".".join(("eyJ" + "a" * 10, "eyJ" + "b" * 12))
    signature = generate_token("generic-value", random.Random(SEED))
    assert jwt.search(f'credential = "{stub}.{signature}"')
    assert not jwt.search(f'credential = "{stub}."')


@pytest.mark.parametrize("scheme", ["https", "postgresql", "redis", "amqps"])
def test_credential_url_requires_a_password(scheme):
    detector = PATTERNS["credential_url"]
    url = f"{scheme}://service:"
    host = "@api.cedar-lantern.net/path"
    assert detector.search(url + generate_token("short-password", random.Random(SEED)) + host)
    for value in ("", "<YOUR_PASSWORD>", "${APP_DB_PASSWORD}", "change-me-please"):
        assert not detector.search(url + value + host)


@pytest.mark.parametrize("host", ["localhost", "cache", "example.com", "api.example.net", "shop.test",
                                 "edge.invalid", "[::1]", "127.0.0.1"])
def test_url_example_hosts_are_ignored_in_prose(host):
    password = generate_token("short-password", random.Random(SEED))
    url = f"https://service:{password}@{host}:8443/path"
    assert not PATTERNS["credential_url"].search(f"Connect to {url}")
    assert PATTERNS["credential_url"].search(f"SERVICE_URL={url}")


@pytest.mark.parametrize("password", ["p", "pass", "password", "shortword", "%70assword"])
def test_url_trivial_passwords_do_not_match_on_real_hosts(password):
    assert not PATTERNS["credential_url"].search(f"https://user:{password}@api.cedar-lantern.net/v1")


def test_url_can_match_after_a_placeholder():
    password = generate_token("short-password", random.Random(SEED))
    url = f"https://service:{password}@api.cedar-lantern.net:8443/v1"
    match = PATTERNS["credential_url"].search(f"https://u:p@localhost or {url}")
    assert match and match["password"] == password


@pytest.mark.parametrize("scheme", ["redis", "rediss"])
def test_password_only_redis_assignments_keep_url_filters(scheme):
    detector = PATTERNS["credential_url"]
    password = generate_token("short-password", random.Random(SEED))
    url = f"{scheme}://:{password}@cache:6379/0"
    match = detector.search(f'CACHE_URL = "{url}"')
    assert match and match["password"] == password
    assert detector.search(f"cache_url: {url}")
    assert detector.search(url)
    assert not detector.search(f"Connect to {url}")
    for value in ("", "password", "%70assword", "${CACHE_PASSWORD}"):
        assert not detector.search(f"CACHE_URL={scheme}://:{value}@cache:6379")
    assert not detector.search(f"CACHE_URL=https://:{password}@cache:6379")


@pytest.mark.parametrize("case_id", [
    "source-dotted-reference", "source-name-reference", "source-quoted-token", "docs-placeholder-url",
    "docs-reserved-host", "docs-credential-url", "docs-example-jwt", "changelog-example-jwt", "source-jwt",
    "docs-provider-key", "test-data-placeholder-url", "test-data-jwt", "test-data-provider-key", "test-tls-key",
    *(case.id for case in cases() if case.group in {"Config credentials", "Password-only Redis"}),
])
def test_gate_noise_cases(case_id, tmp_path):
    case = next(case for case in cases() if case.id == case_id)
    line = case.head.splitlines()[case.target - 1]
    diff = "\n".join((
        "\x1fcommit " + "0" * 40,
        f"diff --git a/{case.path} b/{case.path}",
        f"--- a/{case.path}",
        f"+++ b/{case.path}",
        f"@@ -0,0 +{case.target} @@",
        f"+{line}",
    ))
    with patch.object(gate, "_git", return_value=subprocess.CompletedProcess([], 0, diff, "")):
        result = gate.check_added_secrets(tmp_path, "base", "head")
    # The unlabeled JSON token is ambiguous. Test-data paths do not exempt it.
    assert result["status"] == (gate.FAILED if case.positive or case_id == "test-data-jwt" else gate.PASSED)
    if case_id in {"docs-example-jwt", "changelog-example-jwt"}:
        assert [item["pattern"] for item in result["notes"]] == ["example_jwt"]


def test_jwt_example_keeps_other_matches_blocking():
    jwt = next(case.head.split()[-1] for case in cases() if case.id == "docs-example-jwt")
    provider = generate_token("github-classic", random.Random(SEED))
    line = f"Example JWT: `{jwt}` {provider}"
    assert PATTERNS["example_jwt"].search(line)
    assert PATTERNS["github_token"].search(line)
    assert not PATTERNS["jwt"].search(line)
    assert PATTERNS["jwt"].search(f"{line} {jwt}")


@pytest.mark.parametrize(("path", "expected"), [
    ("tests/unit/test_auth.py", True),
    (r"pkg\tests\integration\fixtures\settings.env", True),
    ("proj/testdata/sample.env", True),
    ("app/test_auth.py", False),
    ("app/fixtures/settings.env", False),
    ("app/contestdata/sample.env", False),
])
def test_fixture_scoping(path, expected):
    assert _is_test_fixture_path(path) is expected


@pytest.mark.parametrize("is_fixture", [False, True])
def test_gate_only_blocks_added_credentials_outside_fixtures(is_fixture, tmp_path: Path):
    path = "tests/nested/fixtures/config.env" if is_fixture else "app/config.env"
    removed = generate_token("github-fine", random.Random(SEED))
    added = generate_token("sendgrid-key", random.Random(SEED))
    diff = "\n".join((
        "\x1fcommit " + "0" * 40,
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
        "@@ -2 +2 @@",
        f"-credential={removed}",
        f"+credential={added}",
    ))
    with patch.object(gate, "_git", return_value=subprocess.CompletedProcess([], 0, diff, "")):
        result = gate.check_added_secrets(tmp_path, "base", "head")
    assert result["added_lines_scanned"] == 1
    key = "notes" if is_fixture else "findings"
    assert [(item["pattern"], item["line"]) for item in result[key]] == [("sendgrid_api_key", 2)]
    assert result["status"] == (gate.PASSED if is_fixture else gate.FAILED)
    assert all(value not in str(result) for value in (removed, added))
