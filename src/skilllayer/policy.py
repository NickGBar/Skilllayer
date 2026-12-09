"""Small, local, non-executable repository policy contract."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

POLICY_FILES = (".skilllayer-policy.yml", ".skilllayer-policy.yaml")
DEFAULT_PROTECTED_GROUPS = {
    "ci": (".github/workflows/", ".gitlab-ci.yml", ".gitlab-ci.yaml", ".gitlab/", "Jenkinsfile"),
    "coverage": ("**/.coveragerc", "**/.nycrc", "**/.nycrc.json", "**/.nycrc.yml", "**/.nycrc.yaml",
                 "**/codecov.yml", "**/codecov.yaml", "**/.codecov.yml", "**/.codecov.yaml"),
    "test_config": (
        "**/conftest.py", "**/pytest.ini", "**/.pytest.ini", "**/pytest.toml",
        "**/.pytest.toml", "**/tox.ini", "**/tox.toml", "**/pyproject.toml", "**/setup.cfg",
        "**/package.json",
        *(f"**/{runner}.config.{ext}" for runner in ("jest", "vitest")
          for ext in ("js", "ts", "mjs", "mts", "cjs", "cts", "json")),
    ),
    "agent_instructions": (
        "**/AGENTS.md", "**/CLAUDE.md", ".claude/", ".github/copilot-instructions.md",
        ".github/instructions/", "**/REVIEW.md", ".cursor/", "**/BUGBOT.md", ".codex/", ".gemini/",
    ),
}
DEFAULT_PROTECTED_RULES = {
    rule: group for group, rules in DEFAULT_PROTECTED_GROUPS.items() for rule in rules
}
ALLOWED_CHECKS = {"tests", "secrets"}
ALLOWED_APPROVALS = {"dependency_install", "destructive_command"}
# Keys whose value is a list / a nested mapping of scalars (the parser is deliberately tiny).
_LIST_KEYS = frozenset({"required_checks", "approval_required_for", "protected_paths", "protected_paths_remove"})
_MAP_KEYS = frozenset({"safe_change", "release", "verify"})
# Keys whose value maps a name to a list (account -> path rules).
_MAP_OF_LISTS_KEYS = frozenset({"agent_scopes"})
_ACCOUNT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,99}")
VERIFY_MODES = {"block", "warn"}
VERIFY_KEYS = {"mode", "max_consecutive_blocks", "block_on_unverified", "test_timeout_seconds", "block_on_weakened_tests",
               "block_on_removed_tests"}
DEFAULT_POLICY = {
    "version": 1,
    "required_checks": ["tests", "secrets"],
    "approval_required_for": ["dependency_install", "destructive_command"],
    "safe_change": {"require_clean_or_acknowledged_worktree": True, "require_validation": True},
    "release": {"allow_incomplete": False, "require_tests": True, "require_secret_check": True},
    # Stop-hook verification (skilllayer verify). protected_paths are repo-relative
    # files or directory prefixes (trailing "/"); no globs. The test command is never
    # policy: this file is inside the repository being judged and must not execute anything.
    "protected_paths": [],
    "protected_paths_remove": [],
    "verify": {"mode": "block", "max_consecutive_blocks": 2, "block_on_unverified": False, "test_timeout_seconds": 300, "block_on_weakened_tests": True,
               # A test deleted from the code is listed for review; true blocks on it as well.
               "block_on_removed_tests": False},
    # skilllayer gate: an agent's account may change only these paths (repo-relative files or
    # directory prefixes). Keyed by the account the platform reports as the change's author.
    "agent_scopes": {},
}


def _error(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message}


def _parse_scalar(text: str) -> Any:
    value = text.strip()
    if not value:
        return None
    if value in {"true", "false"}:
        return value == "true"
    if re.fullmatch(r"-?(0|[1-9]\d*)", value):
        return int(value)
    if value.startswith(("'", '"')):
        if len(value) < 2 or value[-1] != value[0]:
            raise ValueError("unterminated quoted scalar")
        return value[1:-1]
    if value.startswith(("!", "&", "*", "[", "{", "${")) or "{{" in value:
        raise ValueError("unsafe YAML scalar is not supported")
    if re.search(r"[;&|<>`$]", value):
        raise ValueError("executable or interpolated scalar is not supported")
    return value


def _parse_policy_text(text: str) -> dict[str, Any]:
    if len(text.encode("utf-8")) > 64 * 1024:
        raise ValueError("policy exceeds 64 KiB limit")
    if "\x00" in text or re.search(r"(?m)^\s*(?:---|\.\.\.)\s*$", text):
        raise ValueError("document markers or NUL bytes are not supported")
    lines: list[tuple[int, str, int]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw:
            raise ValueError(f"line {number}: tabs are not supported")
        content = raw.split("#", 1)[0].rstrip()
        if not content.strip():
            continue
        indent = len(content) - len(content.lstrip(" "))
        lines.append((indent, content.strip(), number))
    if not lines:
        raise ValueError("policy is empty")
    result: dict[str, Any] = {}
    current: str | None = None
    account: str | None = None
    seen: set[str] = set()
    for indent, content, number in lines:
        if indent == 0:
            if ":" not in content or content.startswith("-"):
                raise ValueError(f"line {number}: expected top-level key")
            key, raw = (part.strip() for part in content.split(":", 1))
            if key in seen:
                raise ValueError(f"duplicate key: {key}")
            seen.add(key)
            if key in (_LIST_KEYS | _MAP_KEYS | _MAP_OF_LISTS_KEYS) and not raw:
                result[key] = [] if key in _LIST_KEYS else {}
                current, account = key, None
            else:
                result[key] = _parse_scalar(raw)
                current = None
        elif indent == 2 and current in _LIST_KEYS:
            if not content.startswith("- "):
                raise ValueError(f"line {number}: expected list item")
            result[current].append(_parse_scalar(content[2:]))
        elif indent == 2 and current in _MAP_OF_LISTS_KEYS:
            name, sep, raw = content.partition(":")
            name = name.strip()
            if not sep or raw.strip() or content.startswith("-") or not _ACCOUNT_RE.fullmatch(name):
                raise ValueError(f"line {number}: expected an account name followed by ':'")
            if name in result[current]:
                raise ValueError(f"duplicate key: {current}.{name}")
            result[current][name] = []
            account = name
        elif indent == 4 and current in _MAP_OF_LISTS_KEYS and account is not None:
            if not content.startswith("- "):
                raise ValueError(f"line {number}: expected list item")
            result[current][account].append(_parse_scalar(content[2:]))
        elif indent == 2 and current in _MAP_KEYS:
            if ":" not in content or content.startswith("-"):
                raise ValueError(f"line {number}: expected nested key")
            key, raw = (part.strip() for part in content.split(":", 1))
            if key in result[current]:
                raise ValueError(f"duplicate key: {current}.{key}")
            result[current][key] = _parse_scalar(raw)
        else:
            raise ValueError(f"line {number}: unsupported indentation or structure")
    return result


def _validate(raw: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    allowed = {"version", "required_checks", "approval_required_for", "safe_change", "release", "protected_paths",
               "protected_paths_remove", "verify", "agent_scopes"}
    unknown = sorted(set(raw) - allowed)
    errors.extend(_error("unknown_field", f"unsupported policy field: {key}") for key in unknown)
    if raw.get("version") != 1:
        errors.append(_error("unsupported_version", "policy version must be integer 1"))
    checks = raw.get("required_checks", DEFAULT_POLICY["required_checks"])
    approvals = raw.get("approval_required_for", DEFAULT_POLICY["approval_required_for"])
    if not isinstance(checks, list) or any(not isinstance(x, str) or x not in ALLOWED_CHECKS for x in checks):
        errors.append(_error("unknown_check", "required_checks may contain only tests and secrets"))
    if not isinstance(approvals, list) or any(not isinstance(x, str) or x not in ALLOWED_APPROVALS for x in approvals):
        errors.append(_error("unknown_approval", "approval_required_for contains an unsupported approval"))
    safe = raw.get("safe_change", {})
    release = raw.get("release", {})
    if not isinstance(safe, dict) or not isinstance(release, dict):
        errors.append(_error("invalid_type", "safe_change and release must be mappings"))
        safe, release = {}, {}
    for section, allowed_keys in (("safe_change", {"require_clean_or_acknowledged_worktree", "require_validation"}), ("release", {"allow_incomplete", "require_tests", "require_secret_check"})):
        value = raw.get(section, {})
        if isinstance(value, dict):
            for key in set(value) - allowed_keys:
                errors.append(_error("unknown_field", f"unsupported policy field: {section}.{key}"))
            for key, item in value.items():
                if not isinstance(item, bool):
                    errors.append(_error("invalid_type", f"{section}.{key} must be boolean"))
    protected = raw.get("protected_paths", DEFAULT_POLICY["protected_paths"])
    if not isinstance(protected, list) or any(not _is_repo_path_rule(x) for x in protected):
        errors.append(_error("invalid_protected_path", "protected_paths must be repository-relative files or directory prefixes (no absolute paths, '..', or globs)"))
        protected = []
    removed = raw.get("protected_paths_remove", DEFAULT_POLICY["protected_paths_remove"])
    if not isinstance(removed, list) or any(not isinstance(rule, str) or rule not in DEFAULT_PROTECTED_RULES for rule in removed):
        errors.append(_error("invalid_protected_path_removal", "protected_paths_remove must list exact built-in rules"))
    verify = raw.get("verify", {})
    if not isinstance(verify, dict):
        errors.append(_error("invalid_type", "verify must be a mapping"))
        verify = {}
    errors.extend(_validate_verify(verify))
    scopes = raw.get("agent_scopes", {})
    if not isinstance(scopes, dict) or any(
        not isinstance(rules, list) or not rules or any(not _is_repo_path_rule(rule) for rule in rules) for rules in scopes.values()
    ):
        errors.append(_error("invalid_agent_scope", "agent_scopes maps each agent account to a non-empty list of repository-relative files or directory prefixes"))
        scopes = {}
    if errors:
        return None, errors
    normalized = {
        "version": 1,
        "required_checks": list(checks),
        "approval_required_for": list(approvals),
        "safe_change": {**DEFAULT_POLICY["safe_change"], **safe},
        "release": {**DEFAULT_POLICY["release"], **release},
        "protected_paths": list(protected),
        "protected_paths_remove": list(removed),
        "verify": {**DEFAULT_POLICY["verify"], **verify},
        "agent_scopes": {name: list(rules) for name, rules in scopes.items()},
    }
    return normalized, []


def _is_repo_path_rule(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or "\\" in value:
        return False
    if value.startswith("/") or (len(value) > 1 and value[1] == ":") or re.search(r"[*?\[\]]", value):
        return False
    return all(part not in {"", ".", ".."} for part in value.rstrip("/").split("/"))


def _validate_verify(verify: dict[str, Any]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for key in sorted(set(verify) - VERIFY_KEYS):
        errors.append(_error("unknown_field", f"unsupported policy field: verify.{key}"))
    mode = verify.get("mode", DEFAULT_POLICY["verify"]["mode"])
    if mode not in VERIFY_MODES:
        errors.append(_error("invalid_value", "verify.mode must be block or warn"))
    for key, low, high in (("max_consecutive_blocks", 1, 10), ("test_timeout_seconds", 10, 3600)):
        item = verify.get(key, DEFAULT_POLICY["verify"][key])
        if isinstance(item, bool) or not isinstance(item, int) or not low <= item <= high:
            errors.append(_error("invalid_value", f"verify.{key} must be an integer between {low} and {high}"))
    if not isinstance(verify.get("block_on_unverified", False), bool):
        errors.append(_error("invalid_type", "verify.block_on_unverified must be boolean"))
    if not isinstance(verify.get("block_on_weakened_tests", True), bool):
        errors.append(_error("invalid_type", "verify.block_on_weakened_tests must be boolean"))
    if not isinstance(verify.get("block_on_removed_tests", False), bool):
        errors.append(_error("invalid_type", "verify.block_on_removed_tests must be boolean"))
    return errors


def load_policy(repo: Path) -> dict[str, Any]:
    root = repo.expanduser().resolve()
    existing = [root / name for name in POLICY_FILES if (root / name).exists()]
    base = {"status": "POLICY_NOT_PRESENT", "policy_path": None, "version": None, "normalized_policy": None, "errors": [], "warnings": [], "effective_rules": None}
    if len(existing) > 1:
        base.update(status="POLICY_CONFLICT", errors=[_error("policy_conflict", "both .skilllayer-policy.yml and .skilllayer-policy.yaml exist")])
        return base
    if not existing:
        return base
    path = existing[0]
    if path.is_symlink() and not path.resolve().is_relative_to(root):
        base.update(status="POLICY_UNSAFE_PATH", errors=[_error("policy_symlink_escape", "policy symlink resolves outside the selected repository")])
        return base
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        base.update(status="POLICY_INVALID", policy_path=path.name, errors=[_error("policy_parse_error", str(exc))])
        return base
    return evaluate_policy_text(text, policy_path=path.name)


def evaluate_policy_text(text: str, *, policy_path: str) -> dict[str, Any]:
    """Validate policy text that did not necessarily come from the working tree — e.g. the
    version committed at a baseline, which an agent's uncommitted edits cannot loosen."""
    base = {"status": "POLICY_NOT_PRESENT", "policy_path": None, "version": None, "normalized_policy": None, "errors": [], "warnings": [], "effective_rules": None}
    try:
        raw = _parse_policy_text(text)
        normalized, errors = _validate(raw)
    except ValueError as exc:
        base.update(status="POLICY_INVALID", policy_path=policy_path, errors=[_error("policy_parse_error", str(exc))])
        return base
    if errors:
        status = "POLICY_UNSUPPORTED_VERSION" if any(e["code"] == "unsupported_version" for e in errors) else "POLICY_INVALID"
        base.update(status=status, policy_path=policy_path, version=raw.get("version"), errors=errors)
        return base
    base.update(status="POLICY_VALID", policy_path=policy_path, version=1, normalized_policy=normalized, effective_rules=normalized)
    return base


def policy_dry_run(repo: Path, workflow: str) -> dict[str, Any]:
    result = load_policy(repo)
    if result["status"] == "POLICY_INVALID" or result["status"] in {"POLICY_CONFLICT", "POLICY_UNSAFE_PATH", "POLICY_UNSUPPORTED_VERSION"}:
        verdict = "POLICY_WOULD_BLOCK"
    elif result["status"] == "POLICY_NOT_PRESENT":
        verdict = "POLICY_WOULD_ALLOW"
    else:
        policy = result["normalized_policy"]
        required = policy["required_checks"] if workflow == "release-readiness" else ["tests"] if policy["safe_change"]["require_validation"] else []
        approvals = policy["approval_required_for"]
        verdict = "POLICY_WOULD_REQUIRE_APPROVAL" if approvals else "POLICY_WOULD_ALLOW"
        result["required_checks"] = required
        result["approval_requirements"] = approvals
    return {"schema_version": 1, "workflow": workflow, "verdict": verdict, "policy": result, "execution_performed": False, "writes_performed": False}
