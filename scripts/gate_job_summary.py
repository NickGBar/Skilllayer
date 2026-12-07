"""Render a short GitHub Actions summary from a SkillLayer Gate result."""
import json
import sys
from pathlib import Path


OUTCOMES = {
    (0, "VERIFIED"): ("Проверки пройдены", "Откройте **Files changed**, чтобы проверить смысл изменения."),
    (0, "NO_CHANGES"): ("Нет изменений для проверки", "Проверьте целевую ветку PR."),
    (2, "BLOCKED"): ("Найдено нарушение", "Откройте журнал Gate, исправьте нарушение и обновите PR."),
    (3, "UNVERIFIED"): ("Проверка не завершена", "Откройте журнал Gate и устраните причину незавершённой проверки."),
}
CHECKS = {
    "tests": "Тесты",
    "test_integrity": "Изменения существующих тестов",
    "secrets": "Поиск секретов",
    "protected_paths": "Защищённые пути",
    "agent_scope": "Разрешённая область изменений",
}
STATUSES = {
    "passed": "Пройдено",
    "failed": "Есть нарушение",
    "not_verified": "Не подтверждено",
}


def render(result: dict, exit_code: int, approvals: list[dict] | None = None) -> str:
    verdict = result.get("verdict")
    title, action = OUTCOMES.get(
        (exit_code, verdict) if isinstance(verdict, str) else None,
        ("Результат недоступен", "Откройте журнал Gate и проверьте ошибку запуска."),
    )
    lines = [f"## SkillLayer · {title}", ""]
    checks = result.get("checks")
    if isinstance(checks, list):
        for check in checks:
            if not isinstance(check, dict):
                continue
            name, status = check.get("name"), check.get("status")
            if not isinstance(name, str) or not isinstance(status, str):
                continue
            if name not in CHECKS or status not in STATUSES:
                continue
            line = f"- **{CHECKS[name]}** — {STATUSES[status]}"
            if name == "tests":
                passed, failed = check.get("pass_count"), check.get("failure_count")
                if type(passed) is int and type(failed) is int:
                    line += f" ({passed} прошло, {failed} упало)"
            lines.append(line)
    for approval in approvals or []:
        lines.append(f"- **Одобрение** — `{approval['actor']}` · `{approval['label']}`")
    lines.extend(["", action, "", "Подробности: **Jobs → ubuntu-full-suite → SkillLayer Gate**."])
    return "\n".join(lines)


if __name__ == "__main__":
    try:
        result = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        result = {}
    approvals = json.loads(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else []
    print(render(result if isinstance(result, dict) else {}, int(sys.argv[2]), approvals))
