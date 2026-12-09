"""Templates for single-target base/head cases. All credential bodies are generated."""
from __future__ import annotations

import base64
import hashlib
import json
import random
import string
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath

ALNUM = string.ascii_letters + string.digits
URLSAFE = ALNUM + "-_"
HEX = string.hexdigits[:16]
SEED = 12082026
# Credential-shaped literals below are split ("key = " "value", DASHES) so that secret scanners,
# including the SkillLayer version pinned in CI, do not read this source file as a leak.
# The generated case text is the same.
DASHES = "-----"

# Each format is a sequence of fixed fragments or (alphabet, length) segments.
FORMATS = {
    "github-classic": ("ghp_", (ALNUM, 36)),
    "github-oauth": ("gho_", (ALNUM, 36)),
    "github-app": ("ghs_", (ALNUM, 36)),
    "github-fine": ("github_pat_", (ALNUM, 22), "_", (ALNUM, 59)),
    "aws-id": ("AKIA", (string.ascii_uppercase + string.digits, 16)),
    "aws-session": ("ASIA", (string.ascii_uppercase + string.digits, 16)),
    "aws-secret": ((ALNUM + "/+", 40),),
    "stripe-live": ("sk_live_", (ALNUM, 24)),
    "stripe-test": ("sk_test_", (ALNUM, 24)),
    "stripe-restricted": ("rk_live_", (ALNUM, 99)),
    "stripe-webhook": ("whsec_", (ALNUM, 32)),
    "slack-bot": ("xoxb-", (string.digits, 12), "-", (string.digits, 12), "-", (ALNUM, 24)),
    "slack-user": ("xoxp-", (string.digits, 12), "-", (string.digits, 12),
                   "-", (string.digits, 12), "-", (HEX, 32)),
    "slack-app": ("xapp-", "1-A", (string.ascii_uppercase + string.digits, 10), "-", (string.digits, 13), "-", (HEX, 64)),
    "google-key": ("AIza", (URLSAFE, 35)),
    "google-oauth": ("ya29.", (URLSAFE, 80)),
    "google-client": ("GOCSPX-", (URLSAFE, 28)),
    "openai-legacy": ("sk-", (ALNUM, 48)),
    "openai-project": ("sk-proj-", (URLSAFE, 156)),
    "openai-service": ("sk-svcacct-", (URLSAFE, 156)),
    "anthropic-key": ("sk-ant-api03-", (URLSAFE, 93), "AA"),
    "gitlab-pat": ("glpat-", (URLSAFE, 20)),
    "gitlab-trigger": ("glptt-", (HEX, 40)),
    "gitlab-runner": ("glrt-", (URLSAFE, 20)),
    "sendgrid-key": ("SG.", (URLSAFE, 22), ".", (URLSAFE, 43)),
    "pypi-token": ("pypi-", "AgEIcHlwaS5vcmc", (URLSAFE, 72)),
    "huggingface-token": ("hf_", (ALNUM, 34)),
    "docker-token": ("dckr_pat_", (URLSAFE, 27)),
    "generic-value": ((ALNUM, 26),),
    "config-value": ((ALNUM, 32),),
    "dotenv-secret": ((ALNUM, 40),),
    "alnum-settings-secret": ((ALNUM, 50),),
    "settings-secret": ((string.ascii_lowercase + string.digits + "!@#$%^&*(-_=+)", 50),),
    "short-password": ((ALNUM, 12),),
    "sha": ((HEX, 40),),
    "random-hex": ((HEX, 32),),
}


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    path: str
    positive: bool
    base: str
    head: str
    target: int


def _wrapped(path: str, text: str) -> tuple[str, int]:
    if path.endswith(".ipynb"):
        cell = {"cell_type": "code", "execution_count": None, "metadata": {},
                "outputs": [], "source": [text]}
        doc = {"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": 4}
        rendered = json.dumps(doc, indent=2) + "\n"
        return rendered, rendered[:rendered.index(json.dumps(text))].count("\n") + 1
    if PurePosixPath(path).name == "Dockerfile":
        return "FROM scratch\n" + text + "\n", 2
    if path.endswith(".json"):
        return "{\n" + text + "\n}\n", 2
    return text + "\n", 1


def generate_token(form: str, rng: random.Random) -> str:
    return "".join(
        part if isinstance(part, str) else "".join(rng.choices(part[0], k=part[1]))
        for part in FORMATS[form]
    )


def cases(seed: int = SEED, *, include_noise_cases: bool = True,
          include_config_cases: bool = True) -> list[Case]:
    rng = random.Random(seed)
    result = []

    def token(form: str) -> str:
        return generate_token(form, rng)

    def add(case_id: str, group: str, path: str, text: str, *, positive: bool = True,
            change: str = "replace", target_offset: int = 0) -> None:
        safe = {"base": "version=1", "head": "version=2"}
        if path.endswith(".json"):
            safe = {"base": '  "version": 1', "head": '  "version": 2'}
        elif path.endswith((".yaml", ".yml")):
            safe = {"base": "version: 1", "head": "version: 2"}
        elif PurePosixPath(path).name == "Dockerfile":
            safe = {"base": "ENV VERSION=1", "head": "ENV VERSION=2"}
        base, _ = _wrapped(path, safe["base"])
        head, target = _wrapped(path, text)
        target += target_offset
        if change == "unchanged":
            base, _ = _wrapped(path, text + "  # retained")
            base += safe["base"] + "\n"
            head = base.replace(safe["base"] + "\n", safe["head"] + "\n")
            target = len(head.splitlines())
        elif change == "removed":
            base, head = head, base
        result.append(Case(case_id, group, path, positive, base, head, target))

    providers = {
        "GitHub": ("github-classic", "github-oauth", "github-app", "github-fine"),
        "AWS": ("aws-id", "aws-session", "aws-secret", "aws-secret"),
        "Stripe": ("stripe-live", "stripe-test", "stripe-restricted", "stripe-webhook"),
        "Slack": ("slack-bot", "slack-user", "slack-app", "slack-bot"),
        "Google": ("google-key", "google-oauth", "google-client", "google-key"),
        "OpenAI": ("openai-legacy", "openai-project", "openai-service", "openai-project"),
        "Anthropic": ("anthropic-key",) * 4,
        "GitLab": ("gitlab-pat", "gitlab-trigger", "gitlab-runner", "gitlab-pat"),
        "SendGrid": ("sendgrid-key",) * 4,
        "PyPI": ("pypi-token",) * 4,
        "Hugging Face": ("huggingface-token",) * 4,
        "Docker Hub": ("docker-token",) * 4,
    }
    placements = (
        ("app/config.py", '{key} = "{value}"'),
        ("deployment/settings.yaml", '{key}: "{value}"'),
        ("deployment/config.json", '  "{key}": "{value}"'),
        ("Dockerfile", 'ENV {key}={value}'),
    )
    for group, forms in providers.items():
        for index, (form, (path, template)) in enumerate(zip(forms, placements), 1):
            key = "AWS_SECRET_ACCESS_KEY" if form == "aws-secret" else "credential"
            add(f"{group.lower().replace(' ', '-')}-{index}", group, path,
                template.format(key=key, value=token(form)))
        for index, kind in enumerate(("truncated", "unchanged", "removed"), 1):
            value = token(forms[0])
            if kind == "truncated":
                value = value[:10]
            add(f"{group.lower().replace(' ', '-')}-negative-{index}", group,
                "app/config.py", f'credential = "{value}"', positive=False,
                change="replace" if kind == "truncated" else kind)

    def encode(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")

    for index, scheme in enumerate(("https", "postgresql", "redis", "amqps"), 1):
        value = token("short-password")
        add(f"url-{index}", "Credential URL", "settings.env",
            f'SERVICE_URL={scheme}://service:{value}@db.example.invalid/queue')
    for index, key_type in enumerate(("", "RSA ", "EC ", "OPENSSH "), 1):
        add(f"pem-{index}", "Private Key", "certs/key.pem",
            f"{DASHES}BEGIN {key_type}PRIVATE KEY{DASHES}\n{encode(rng.randbytes(96))}\n"
            f"{DASHES}END {key_type}PRIVATE KEY{DASHES}")
    for index, (path, template) in enumerate(placements, 1):
        header = encode(b'{"alg":"HS256","typ":"JWT"}')
        payload = encode(json.dumps({"sub": token("generic-value")}).encode())
        signature = encode(rng.randbytes(32))
        add(f"jwt-{index}", "JWT", path,
            template.format(key="credential", value=f"{header}.{payload}.{signature}"))
    generic = (
        (".env", "INTERNAL_API_TOKEN={}"),
        ("app/config.py", 'password = "{}"'),
        ("deploy/settings.yaml", 'client-secret: "{}"'),
        ("deploy/config.json", '  "serviceApiKey": "{}"'),
        ("Dockerfile", 'ENV APP_PASSWORD={}'),
        ("notebooks/demo.ipynb", 'internal_api_token = "{}"'),
        ("app/http.py", 'header = "Bearer {}"'),
        ("app/auth.py", 'clientSecret = "{}"'),
    )
    for index, (path, template) in enumerate(generic, 1):
        add(f"generic-{index}", "Generic", path, template.format(token("generic-value")))

    negatives = (
        ("Credential URL", "app/config.py", 'url = "https://service@example.invalid/"'),
        ("Credential URL", ".env.example", 'URL=https://service:<YOUR_PASSWORD>@example.invalid/'),
        ("Private Key", "certs/cert.pem", "-----BEGIN CERTIFICATE-----"),
        ("JWT", "app/config.py", 'auth = "eyJhbGciOiJIUzI1NiJ9.payload."'),
        ("Generic", ".env.example", 'API_KEY=' '"<YOUR_API_KEY_HERE>"'),
        ("Generic", ".env.example", "API_TOKEN=${ENVIRONMENT_API_TOKEN}"),
        ("Generic", ".env.example", "API_KEY=" "xxxxxxxxxxxxxxxxxxxxxxxx"),
        ("Generic", "example/config.yaml", 'password: "change-me-please-before-deploy"'),
        ("Generic", "tests/test_auth.py", f'api_key = "{token("generic-value")}"'),
        ("Generic", "tests/fixtures/sample.env", "API_TOKEN=not-a-real-token-for-tests"),
        ("Generic", "tests/unit/test_app.py", "password = " "'fake-password-for-testing'"),
        ("Generic", "testdata/config.json", '  "password": "dummy-password-for-fixtures"'),
        ("Generic", "app/config.py", 'password = os.getenv("LONG_SERVICE_PASSWORD")'),
        ("Generic", "app/config.py", f'commit = "{token("sha")}"'),
        ("Generic", "app/config.py", f'cache_key = "{uuid.UUID(int=rng.getrandbits(128), version=4)}"'),
        ("Generic", "app/config.py", f'checksum = "{hashlib.sha256(rng.randbytes(16)).hexdigest()}"'),
        ("Generic", "package-lock.json", '  "integrity": "sha512-'
         + base64.b64encode(rng.randbytes(64)).decode() + '"'),
        ("Generic", "public/logo.css", "body{background:url(data:image/png;base64,"
         + base64.b64encode(rng.randbytes(64)).decode() + ")}"),
        ("Generic", "public/app.min.js", '(()=>{const secret=' '"getElementByIdForRendering";return secret})()'),
        ("Generic", "app/config.py", 'token = ' '"00000000000000000000000000000000"'),
        ("Generic", ".env.example", 'password=' '"just-a-placeholder-value"'),
        ("Generic", "app/config.py", 'token = "sha256-' + token("random-hex") + '"'),
        ("Generic", "app/config.py", 'api_key = ' '"EXAMPLE_API_KEY_GOES_HERE"'),
        ("Generic", ".env", "API_KEY=" "https://example.invalid/credentials"),
        ("Generic", "app/config.py", 'password = ' '"$APP_DEPLOYMENT_PASSWORD"'),
    )
    for index, (group, path, text) in enumerate(negatives, 1):
        add(f"negative-{index:02}", group, path, text, positive=False)

    if not include_noise_cases:
        return result

    value = token("generic-value")
    credential_url = f"https://service:{value}@api.cedar-lantern.net/v1"
    jwt = ".".join((header, encode(json.dumps({"sub": token("generic-value")}).encode()),
                    encode(rng.randbytes(32))))
    add("source-dotted-reference", "Generic", "app/config.py",
        "password = " "self.settings.auth_value", positive=False)
    add("source-name-reference", "Generic", "app/config.py",
        "token = " "current_service_credential", positive=False)
    add("source-quoted-token", "Generic", "app/config.py", f'token = "{value}"')
    add("docs-placeholder-url", "Credential URL", "docs/usage.md",
        "Connect to https://username:password@api.cedar-lantern.net/v1", positive=False)
    add("docs-reserved-host", "Credential URL", "CHANGELOG.rst",
        f"Connect to https://service:{value}@api.example.net/v1", positive=False)
    add("docs-credential-url", "Credential URL", "docs/usage.md", f"Connect to {credential_url}")
    add("docs-example-jwt", "JWT", "docs/auth.rst", f"Example JWT: {jwt}", positive=False)
    add("changelog-example-jwt", "JWT", "CHANGELOG.md", f"Example JWT: {jwt}", positive=False)
    add("test-data-jwt", "JWT", "tests/unit/data/auth.json", f'  "credential": "{jwt}"', positive=False)
    add("test-data-placeholder-url", "Credential URL", "tests/unit/data/urls.json",
        '  "url": "https://u:p@localhost:8443/v1"', positive=False)
    add("source-jwt", "JWT", "app/auth.py", f'credential = "{jwt}"')
    add("docs-provider-key", "GitHub", "docs/auth.rst", f'Example key: {token("github-classic")}')
    add("test-data-provider-key", "GitHub", "tests/unit/data/auth.json",
        f'  "credential": "{token("github-classic")}"')
    add("test-tls-key", "Private Key", "tests/certs/server.key",
        f"{DASHES}BEGIN PRIVATE KEY{DASHES}\n{encode(rng.randbytes(96))}\n{DASHES}END PRIVATE KEY{DASHES}")

    if not include_config_cases:
        return result

    assignments = (
        ("settings-secret-key", "app/settings.py", 'SECRET_KEY = "{}"', "settings-secret"),
        ("settings-token-secret", "app/settings.py", 'access_token_secret = "{}"', "config-value"),
        ("dotenv-secret-key", ".env", "SECRET_KEY={}", "dotenv-secret"),
        ("yaml-bare-api-key", "deploy/config.yaml", "api_key: {}", "config-value"),
        ("yaml-password-suffix", "deploy/config.yml", "db_password_prod: {} # production", "config-value"),
        ("toml-private-key", "deploy/config.toml", 'privateKeyValue = "{}"', "config-value"),
        ("compose-auth-token", "docker-compose.yml",
         "services:\n  worker:\n    environment:\n      - auth_token={}", "config-value"),
        ("json-client-secret-id", "deploy/config.json", '  "client_secret_id": "{}"', "config-value"),
        ("ini-bare-token", "deploy/app.ini", "[auth]\naccess_token = {}", "config-value"),
        ("properties-bare-key", "deploy/app.properties", "api-key-value={}", "config-value"),
    )
    for case_id, path, template, form in assignments:
        add(case_id, "Config credentials", path, template.format(token(form)),
            target_offset=template.count("\n"))

    add("redis-password-only-env", "Password-only Redis", ".env",
        f'REDIS_URL=redis://:{token("short-password")}@cache:6379/0')
    add("rediss-password-only-yaml", "Password-only Redis", "deploy/config.yaml",
        f'cache_url: rediss://:{token("short-password")}@api.cedar-lantern.net/1')
    add("redis-password-only-settings", "Password-only Redis", "app/settings.py",
        f'CACHE_URL = "redis://:{token("short-password")}@cache/0"')

    config_negatives = (
        ("settings-env-lookup", "app/settings.py", 'SECRET_KEY = os.environ["SECRET_KEY"]'),
        ("settings-key-factory", "app/settings.py", "SECRET_KEY = get_random_secret_key()"),
        ("settings-dotted-token", "app/settings.py", "token = " "obj.application_access_token"),
        ("settings-dotted-password", "app/settings.py", "password = self.raw_value"),
        ("settings-long-reference", "app/settings.py", "SECRET_KEY = DEFAULT_PROJECT_SECRET_KEY"),
        ("settings-bare-expression", "app/settings.py",
         f'SECRET_KEY = x{token("config-value")} + SECRET_KEY_SUFFIX'),
        ("yaml-interpolated-key", "deploy/config.yaml", "api_key: ${API_KEY}"),
        ("yaml-placeholder-key", "deploy/config.yaml", "secret_key: changeme"),
        ("yaml-token-type", "deploy/config.yaml", "token_type: bearer"),
        ("yaml-password-field", "deploy/config.yaml", "password_field: password1"),
        ("json-keyword-substring", "deploy/config.json",
         f'  "tokenizer_model": "{token("config-value")}"'),
    )
    for case_id, path, text in config_negatives:
        add(case_id, "Config credentials", path, text, positive=False)

    add("redis-password-only-placeholder", "Password-only Redis", ".env",
        "REDIS_URL=redis://:${CACHE_PASSWORD}@cache:6379", positive=False)
    add("redis-password-only-example", "Password-only Redis", "docs/config.md",
        f'Connect to redis://:{token("short-password")}@cache:6379', positive=False)
    add("settings-alnum-secret-key", "Config credentials", "app/settings.py",
        f'SECRET_KEY = "{token("alnum-settings-secret")}"')
    return result
