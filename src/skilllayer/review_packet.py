"""Review packet: a local Markdown summary for the person who reviews a change set.

It summarizes the Git change, caller-supplied line coverage, and matching gate results.
Without a matching gate receipt it says the checks are not confirmed. A verify receipt is
shown as context only, because it cannot prove which working tree was checked.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import diff_coverage, review_map
from ._code_links import git_env
from .gate import check_receipt
from .policy import POLICY_FILES

_CHECK_NAME = re.compile(r"[A-Za-z0-9_:-]{1,80}")
_CHECK_STATUSES = {"passed", "failed", "not_run", "not_verified"}
_VERIFY_VERDICTS = {"VERIFIED", "TESTS_FAILING", "POLICY_VIOLATION", "TESTS_WEAKENED",
                    "UNVERIFIED_NO_TESTS", "UNVERIFIED_ENVIRONMENT", "UNVERIFIED_TIMEOUT", "UNVERIFIED_UNKNOWN",
                    "UNVERIFIED_INTEGRITY"}
_VERIFY_PROBLEMS = {"TESTS_FAILING", "POLICY_VIOLATION", "TESTS_WEAKENED"}

_RU = {
    "title": "# Пакет для ревью",
    "changed": "## Что изменилось",
    "base": "Базовый коммит",
    "head": "Проверяемый коммит",
    "merge_base": "Общий предок",
    "statuses": {
        "passed": "пройдена",
        "failed": "не пройдена",
        "not_run": "не запущена",
        "not_verified": "не подтверждена",
        "inconclusive": "результат неясен",
    },
    "files": "- Изменённые файлы (статус Git):",
    "all_files": "Все изменённые файлы: {n}",
    "no_changes": "  - Нет изменений.",
    "meaning": "Смысл изменений и бизнес-корректность не определялись; для подробностей смотрите diff.",
    "checks": "## Какие проверки выполнены",
    "not_gate": "Файл не является квитанцией гейта.",
    "bad_digest": "Контрольная сумма квитанции гейта неверна или отсутствует.",
    "unsigned": "Квитанция гейта не подписана, хотя ключ проверки задан.",
    "bad_signature": "Подпись квитанции гейта не совпадает с ключом.",
    "other_change": "Квитанция гейта относится к другому изменению.",
    "other_policy": "Квитанция гейта выдана по другой политике: в базовой ветке политика с тех пор изменилась.",
    "unreadable": "Не удалось прочитать или проверить квитанцию гейта.",
    "no_receipt": "Квитанция гейта не предоставлена.",
    "digest_only": "- Квитанция гейта `{name}`: контрольная сумма совпадает; подлинность источника и подпись не подтверждены.",
    "signed": "- Квитанция гейта `{name}`: контрольная сумма и подпись совпадают.",
    "no_checks": "- Квитанция гейта не содержит результатов отдельных проверок; их выполнение не подтверждено.",
    "unknown_check": "- Неизвестная проверка. Результат неясен.",
    "unknown_name": "неизвестная проверка",
    "details": "- Подробности и команды: смотрите исходную квитанцию гейта; проверьте её перед передачей.",
    "unconfirmed": "- {why} Результаты проверок не подтверждены.",
    "verify_said": "- Verify: квитанция сообщает `{verdict}`. Её подлинность и соответствие проверенного рабочего дерева текущему коммиту не подтверждены; учитывать только как контекст.",
    "verify_bad": "- Verify: квитанция не прочитана или имеет неизвестный формат; результат не подтверждён.",
    "verify_none": "- Verify: данные не предоставлены; отдельная проверка не подтверждена.",
    "problems": "## Обнаруженные нарушения",
    "failed_count": "- Гейт зафиксировал неуспешных проверок: {count}. Подробности — в квитанции.",
    "none_failed": "- Неуспешные проверки в переданной квитанции не указаны. Это не доказывает отсутствие дефектов.",
    "unknown_problems": "- Неизвестно: проверенная квитанция гейта отсутствует.",
    "verify_problem": "- Verify сообщает `{verdict}`; соответствие этому коммиту не установлено.",
    "human": "## Человеку проверить",
    "todo": [
        "- Сопоставить diff с задачей и проверить бизнес-логику.",
        "- Убедиться, что необходимые проверки действительно выполнены; изучить неуспешные и непроверенные.",
        "- Просмотреть пакет и квитанцию перед передачей: имена файлов и другие данные могут быть чувствительными.",
        "- Самостоятельно принять решение об остаточном риске и слиянии.",
    ],
}

_EN = {
    "title": "# Review packet",
    "changed": "## What changed",
    "base": "Base",
    "head": "Head",
    "merge_base": "Merge base",
    "statuses": {},
    "files": "- Changed files (git status):",
    "all_files": "All changed files: {n}",
    "no_changes": "  - No changes.",
    "meaning": "The meaning of the change and its business correctness were not assessed; see the diff for details.",
    "checks": "## Which checks ran",
    "not_gate": "The file is not a gate receipt.",
    "bad_digest": "The gate receipt's digest is wrong or missing.",
    "unsigned": "The gate receipt is not signed, although a verification key is set.",
    "bad_signature": "The gate receipt's signature does not match the key.",
    "other_change": "The gate receipt belongs to a different change.",
    "other_policy": "The gate receipt was issued under another policy: the policy on the base branch has changed since.",
    "unreadable": "The gate receipt could not be read or checked.",
    "no_receipt": "No gate receipt was given.",
    "digest_only": "- Gate receipt `{name}`: the digest matches; its origin and signature are not confirmed.",
    "signed": "- Gate receipt `{name}`: the digest and the signature match.",
    "no_checks": "- The gate receipt holds no individual check results; that they ran is not confirmed.",
    "unknown_check": "- Unknown check: inconclusive.",
    "unknown_name": "unknown check",
    "details": "- Details and commands: see the gate receipt itself; review it before sharing.",
    "unconfirmed": "- {why} Check results are not confirmed.",
    "verify_said": "- Verify: the receipt reports `{verdict}`. Its origin, and that the checked working tree matches this commit, are not confirmed; treat it as context only.",
    "verify_bad": "- Verify: the receipt could not be read or has an unknown format; no result is confirmed.",
    "verify_none": "- Verify: no data given; no separate check is confirmed.",
    "problems": "## Problems found",
    "failed_count": "- The gate recorded failed checks: {count}. Details are in the receipt.",
    "none_failed": "- The given receipt lists no failed checks. That does not prove the absence of defects.",
    "unknown_problems": "- Unknown: there is no checked gate receipt.",
    "verify_problem": "- Verify reports `{verdict}`; that it applies to this commit is not established.",
    "human": "## For a person to check",
    "todo": [
        "- Compare the diff with the task and check the business logic.",
        "- Make sure the required checks really ran; look into failed and unverified ones.",
        "- Review the packet and the receipt before sharing: file names and other data may be sensitive.",
        "- Decide on the remaining risk and on merging yourself.",
    ],
}

_MAX_OPEN_FILES = 30  # a longer list is folded: the map above it is easier to start from

_CHECK_REASONS = {
    "no_integrity_block": "bad_digest",
    "digest_mismatch": "bad_digest",
    "unsigned_receipt": "unsigned",
    "signature_mismatch": "bad_signature",
    "key_id_mismatch": "bad_signature",
}


def _git(repo: Path, *args: str, quiet: bool = False) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, env=git_env(),
                                   stderr=subprocess.PIPE if quiet else None).strip()


def _code(text: str) -> str:
    return text.replace("`", "'")


def _same_policy(repo: Path, judged_base: object, base_sha: str) -> bool:
    """The gate reads its policy at the base. That commit may move on; the policy there must not differ."""
    if judged_base == base_sha:
        return True
    if not isinstance(judged_base, str) or not re.fullmatch(r"[0-9a-f]{40,64}", judged_base):
        return False
    try:
        return not _git(repo, "diff", "--no-ext-diff", "--name-only", judged_base, base_sha, "--", *POLICY_FILES, quiet=True)
    except (subprocess.CalledProcessError, OSError):
        return False  # the commit it was judged against is gone


def _load_gate(repo: Path, path: Path, base_sha: str, head_sha: str, merge_base: str, key: bytes | None) -> tuple[dict[str, Any] | None, str | None, bool]:
    """(receipt, reason it was refused, signature confirmed)."""
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict) or loaded.get("kind") != "skilllayer.gate":
            return None, "not_gate", False
        checked = check_receipt(loaded, key=key)
        if not checked.get("valid"):
            return None, _CHECK_REASONS.get(checked.get("reason"), "bad_digest"), False
        if (loaded.get("head") or {}).get("sha") != head_sha or loaded.get("merge_base") != merge_base:
            return None, "other_change", False
        if not _same_policy(repo, (loaded.get("base") or {}).get("sha"), base_sha):
            return None, "other_policy", False
        return loaded, None, checked.get("reason") == "signature_ok"
    except (OSError, ValueError, TypeError, AttributeError):
        return None, "unreadable", False


@dataclass
class PacketInputs:
    base_sha: str
    head_sha: str
    merge_base: str
    change: review_map.ReviewMap
    coverage: diff_coverage.DiffCoverage | None
    receipt: dict[str, Any] | None
    refused: str | None
    signed: bool


def load_inputs(repo: Path, base: str, head: str, receipt_path: Path | None, *,
                key: bytes | None = None, coverage_reports: list[Path] | None = None,
                quiet_git: bool = False) -> PacketInputs:
    base_sha = _git(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}", quiet=quiet_git)
    head_sha = _git(repo, "rev-parse", "--verify", "--end-of-options", head + "^{commit}", quiet=quiet_git)
    merge_base = _git(repo, "merge-base", base_sha, head_sha, quiet=quiet_git)
    change = review_map.build(repo, merge_base, head_sha)
    coverage = diff_coverage.measure(repo, merge_base, head_sha, coverage_reports, change.files) if coverage_reports else None
    receipt, refused, signed = (None, "no_receipt", False)
    if receipt_path:
        receipt, refused, signed = _load_gate(repo, receipt_path, base_sha, head_sha, merge_base, key)
    return PacketInputs(base_sha, head_sha, merge_base, change, coverage, receipt, refused, signed)


def make_packet(repo: Path, base: str, head: str, receipt_path: Path | None,
                verify_path: Path | None = None, *, lang: str = "ru", key: bytes | None = None,
                coverage_reports: list[Path] | None = None) -> str:
    text = _RU if lang == "ru" else _EN
    inputs = load_inputs(repo, base, head, receipt_path, key=key, coverage_reports=coverage_reports)
    base_sha, head_sha, merge_base = inputs.base_sha, inputs.head_sha, inputs.merge_base
    change, coverage = inputs.change, inputs.coverage
    receipt, refused, signed = inputs.receipt, inputs.refused, inputs.signed
    lines = [text["title"], "", text["changed"], "",
             f"- {text['base']}: `{base_sha}`", f"- {text['head']}: `{head_sha}`",
             f"- {text['merge_base']}: `{merge_base}`"]
    files = []
    for item in change.files:
        path = review_map._safe(item.path, limit=None)
        if item.old_path != item.path:
            path = f"{review_map._safe(item.old_path, limit=None)} → {path}"
        files.append(f"  - `{item.status}\t{path}`")
    if len(files) > _MAX_OPEN_FILES:
        lines += ["", f"<details><summary>{text['all_files'].format(n=len(files))}</summary>", "", *files, "", "</details>"]
    else:
        lines += [text["files"], "", *(files or [text["no_changes"]])]
    if files:
        lines += ["", *review_map.render(change, lang)]
    lines += ["", text["meaning"], "", *diff_coverage.render(coverage, lang, limit=10), "", text["checks"], ""]

    if receipt:
        name = _code(receipt_path.name)
        lines.append(text["signed" if signed else "digest_only"].format(name=name))
        checks = receipt.get("checks")
        if not isinstance(checks, list) or not checks:
            lines.append(text["no_checks"])
        else:
            for check in checks:
                if not isinstance(check, dict):
                    lines.append(text["unknown_check"])
                    continue
                raw = check.get("name", "")
                check_name = raw if isinstance(raw, str) and _CHECK_NAME.fullmatch(raw) else text["unknown_name"]
                status = check.get("status")
                status = status if isinstance(status, str) and status in _CHECK_STATUSES else "inconclusive"
                lines.append(f"- `{check_name}`: **{text['statuses'].get(status, status)}**.")
        lines.append(text["details"])
    else:
        lines.append(text["unconfirmed"].format(why=text[refused]))

    verify_verdict = None
    if verify_path:
        try:
            verify = json.loads(verify_path.read_text(encoding="utf-8"))
            verdict = verify.get("verdict") if isinstance(verify, dict) and verify.get("kind") == "skilllayer.verify" else None
            if verdict not in _VERIFY_VERDICTS:
                raise ValueError("invalid verify receipt")
            verify_verdict = verdict
            lines.append(text["verify_said"].format(verdict=verdict))
        except (OSError, ValueError, TypeError):
            lines.append(text["verify_bad"])
    else:
        lines.append(text["verify_none"])

    lines += ["", text["problems"], ""]
    if receipt:
        failed = [c for c in (receipt.get("checks") or []) if isinstance(c, dict) and c.get("status") == "failed"]
        lines.append(text["failed_count"].format(count=len(failed)) if failed else text["none_failed"])
    else:
        lines.append(text["unknown_problems"])
    if verify_verdict in _VERIFY_PROBLEMS:
        lines.append(text["verify_problem"].format(verdict=verify_verdict))
    lines += ["", text["human"], "", *text["todo"], ""]
    return "\n".join(lines)
