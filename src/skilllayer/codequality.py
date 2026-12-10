"""A gate receipt as a GitLab Code Quality report.

GitLab shows a job's ``artifacts:reports:codequality`` file in the merge request's Reports tab on
every tier, Free included, so the reasons a change set was stopped reach the reviewer without a
token that can write to the merge request. The format is a JSON array of CodeClimate-style issues
with ``description``, ``check_name``, ``fingerprint``, ``severity`` and ``location``.

Severities: ``blocker`` — this stops the change set; ``critical`` — a required check could not be
verified, which also stops it in block mode; ``major`` — a person should look; ``info`` — accepted
with the caller's approval, or recorded only. The receipt stays the evidence; this file only
points at it.
"""
from __future__ import annotations

import hashlib
from typing import Any

from .verify import _protected_detail
from .weakened_tests import LABELS, is_weakening

PASSED, FAILED, NOT_VERIFIED = "passed", "failed", "not_verified"

_TITLES = {
    "en": {
        "agent_scope": "agent scope",
        "protected_paths": "protected path",
        "secrets": "secret",
        "test_integrity": "test integrity",
        "test_outcomes": "test outcomes",
        "tests": "tests",
        "not_verified": "not verified",
        "approved": "accepted with approval",
        "outside_scope": "{author} may change only {rules}; this path is outside",
        "failed_test": "failed",
        "flaky_test": "failed, then passed on re-run — not a pass",
        "change_set": "whole change set",
        "secret_note": "key-shaped string, not blocking",
    },
    "ru": {
        "agent_scope": "зона агента",
        "protected_paths": "защищённый путь",
        "secrets": "секрет",
        "test_integrity": "целостность тестов",
        "test_outcomes": "исходы тестов",
        "tests": "тесты",
        "not_verified": "не проверено",
        "approved": "принято с разрешения",
        "outside_scope": "{author} может менять только {rules}; этот путь вне зоны",
        "failed_test": "упал",
        "flaky_test": "упал, затем прошёл при повторе — это не успех",
        "change_set": "весь набор изменений",
        "secret_note": "строка, похожая на ключ, не блокирует",
    },
}


def _fingerprint(*parts: Any) -> str:
    # No commit SHAs: the same finding keeps its fingerprint across pushes, so GitLab can tell a
    # finding that persists from one that is new or resolved.
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def _issue(check: str, description: str, severity: str, path: str | None, line: Any, *key: Any) -> dict[str, Any]:
    where = path or "."
    while where.startswith("./"):
        where = where[2:]
    where = where or "."
    begin = line if isinstance(line, int) and line > 0 else 1
    return {
        "description": description[:1000],
        "check_name": f"skilllayer/{check}",
        "fingerprint": _fingerprint(check, where, *key),
        "severity": severity,
        "location": {"path": where, "lines": {"begin": begin}},
    }


def _file_of(test_id: str) -> str | None:
    head = test_id.split("::", 1)[0]
    return head if "/" in head or head.endswith((".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs")) else None


def _changed_anchor(receipt: dict[str, Any]) -> str:
    """Where a finding about the whole change set is shown: the first changed path."""
    paths = (receipt.get("changes") or {}).get("paths") or []
    return paths[0] if paths else "."


def codequality_issues(receipt: dict[str, Any], *, lang: str = "en") -> list[dict[str, Any]]:
    t = _TITLES.get(lang, _TITLES["en"])
    labels = LABELS
    if lang == "ru":
        from .gate import _INTEGRITY_RU
        labels = {**LABELS, **{k: v for k, v in _INTEGRITY_RU.items() if not k.startswith("_")}}
    anchor = _changed_anchor(receipt)
    issues: list[dict[str, Any]] = []

    for result in receipt.get("checks") or []:
        name, status = result.get("name", "?"), result.get("status")
        approved = bool(result.get("approved_by_caller"))
        title = t.get(name, name)

        if status == NOT_VERIFIED:
            reason = result.get("reason") or "?"
            issues.append(_issue(name, f"{title}: {t['not_verified']} ({reason})", "critical", anchor, 1, "not_verified", reason))
            continue

        if name == "agent_scope" and result.get("author_is_agent"):
            text = t["outside_scope"].format(author=result.get("author"), rules=", ".join(result.get("rules") or []))
            for path in result.get("outside") or []:
                severity = "info" if approved else "blocker"
                suffix = f" — {t['approved']}" if approved else ""
                issues.append(_issue(name, f"{title}: {text}{suffix}", severity, path, 1, "outside"))

        elif name == "protected_paths":
            for item in result.get("findings") or []:
                if approved and is_weakening(item):
                    severity, suffix = "info", f" — {t['approved']}"
                elif is_weakening(item):
                    severity, suffix = "blocker", ""
                else:
                    severity, suffix = "major", ""
                issues.append(_issue(name, f"{title}: {_protected_detail(item)}{suffix}", severity, item.get("path"), 1,
                                     item.get("group"), ",".join(item.get("reasons") or [])))

        elif name == "secrets":
            # Pattern names only: a receipt never carries the secret itself, and neither does this.
            for item in result.get("findings") or []:
                issues.append(_issue(name, f"{title}: {item.get('pattern')} ({item.get('severity')})", "blocker",
                                     item.get("file"), item.get("line"), item.get("pattern")))
            for item in result.get("notes") or []:
                issues.append(_issue(name, f"{title}: {item.get('pattern')} — {t['secret_note']}", "minor",
                                     item.get("file"), item.get("line"), item.get("pattern"), "note"))

        elif name in {"test_integrity", "test_outcomes"}:
            for item in result.get("findings") or []:
                kind = item.get("kind", "?")
                label = labels.get(kind, kind.replace("_", " "))
                if item.get("status") == "needs_human_review":
                    label += f" ({labels.get('needs_human_review', 'needs human review')})"
                if item.get("detail"):
                    label += f": {item['detail']}"
                if kind == "outcome_changed":
                    label += f": {item.get('test_id')} {item.get('base')} → {item.get('head')}"
                weakening = is_weakening(item)
                if weakening and approved:
                    severity, label = "info", f"{label} — {t['approved']}"
                elif weakening and status == FAILED:
                    severity = "blocker"
                elif kind == "test_removed_with_feature":
                    severity = "info"
                else:
                    severity = "major"
                path = item.get("file") or _file_of(str(item.get("test_id") or "")) or anchor
                issues.append(_issue(name, f"{title}: {label}", severity, path, item.get("line"), kind,
                                     item.get("test_id") or "", item.get("detail") or ""))

        elif name == "tests" and status == FAILED:
            failed = result.get("failed_tests") or []
            for test_id in failed[:50]:
                issues.append(_issue(name, f"{title}: {test_id} {t['failed_test']}", "blocker",
                                     _file_of(test_id) or anchor, 1, "failed", test_id))
            if not failed:
                issues.append(_issue(name, f"{title}: {result.get('outcome') or FAILED} ({t['change_set']})", "blocker",
                                     anchor, 1, "failed"))
        elif name == "tests" and result.get("flaky_tests"):
            severity = "info" if result.get("flaky_accepted_by_caller") else "critical"
            for test_id in result["flaky_tests"][:50]:
                issues.append(_issue(name, f"{title}: {test_id} {t['flaky_test']}", severity,
                                     _file_of(test_id) or anchor, 1, "flaky", test_id))

        elif name.startswith("check:") and status == FAILED:
            issues.append(_issue(name, f"{name}: exit {result.get('exit_code')} — {result.get('command')}", "blocker",
                                 anchor, 1, "failed"))
    return issues


# GitHub Actions workflow commands: one annotation per issue, shown on the pull request's diff and
# in the run summary. In warn mode nothing is an error: the gate only reports.
_GITHUB_LEVEL = {"blocker": "error", "critical": "error", "major": "warning"}


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def github_annotations(issues: list[dict[str, Any]], *, mode: str = "block") -> list[str]:
    """``::error``/``::warning``/``::notice`` lines for the Code Quality issues of a receipt."""
    lines = []
    for issue in issues:
        level = _GITHUB_LEVEL.get(issue.get("severity", ""), "notice")
        if mode == "warn" and level == "error":
            level = "warning"
        location = issue.get("location") or {}
        path = location.get("path") or "."
        title = _escape_property(issue.get("check_name", "skilllayer"))
        where = "" if path == "." else f"file={_escape_property(path)},line={(location.get('lines') or {}).get('begin', 1)},"
        lines.append(f"::{level} {where}title={title}::{_escape_data(issue.get('description', ''))}")
    return lines
