"""Short bilingual review comment. Rendering works entirely offline."""
from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from . import _change_parts, _forge_comment, diff_coverage, gate, review_map, review_packet
from .weakened_tests import is_weakening, labelled, lines_to_compare

_BODY_LIMIT = 60_000
_RU = {
    "title": "С чего начать ревью", "size": "Файлы (+/− строк)", "code": "код", "tests": "тесты", "other": "прочее",
    "checks": "Проверки", "unknown": "Проверки не подтверждены.", "passed": "пройдено",
    "failed": "не пройдены", "unverified": "не подтверждены", "unnamed": "без имени",
    "unsigned": "Подлинность источника и подпись не подтверждены.",
    "signed": "Подпись подтверждена.", "quiet": "Больше нечего отметить.",
    "places": "Забытые места", "uses": "по-прежнему использует", "imports": "по-прежнему импортирует",
    "start": "С чего начать", "columns": "Файл | Строк (+/−)", "details": "Части и связи изменения",
    "secret": "похоже на секрет", "protected": "защищённый файл изменён", "outside": "вне рамок агента",
    "test": "не прошёл", "exit": "код завершения {code}",
    "cycle": "Новый цикл импортов", "link": "Новая связь", "human": "Решение о слиянии принимает человек.",
}
_EN = {
    "title": "Review starting points", "size": "Files (+/− lines)", "code": "code", "tests": "tests", "other": "other",
    "checks": "Checks", "unknown": "Checks are not confirmed.", "passed": "passed",
    "failed": "failed", "unverified": "unverified", "unnamed": "unnamed",
    "unsigned": "Origin and signature are not confirmed.",
    "signed": "Signature confirmed.", "quiet": "Nothing left to point at.",
    "places": "Places left behind", "uses": "still uses", "imports": "still imports",
    "start": "Where to start", "columns": "File | Lines (+/−)", "details": "Parts and links of the change",
    "secret": "looks like a secret", "protected": "protected file changed", "outside": "outside the agent's scope",
    "test": "failed", "exit": "exit code {code}",
    "cycle": "New import cycle", "link": "New link", "human": "A person decides about merging.",
}


@dataclass(frozen=True)
class Comment:
    body: str
    interesting: bool


def _span(value):
    return f"`{review_map._safe(value)}`"


def _capped(rows, lang, limit=5):
    """At most `limit` rows; the reader is told how many were left out."""
    more = diff_coverage._RU["more"] if lang == "ru" else diff_coverage._EN["more"]
    return diff_coverage._limited(rows, limit, "- " + more)


def _checks(inputs, lang, t, *, limit=None):
    packet_text = review_packet._RU if lang == "ru" else review_packet._EN
    if inputs.receipt is None:
        reason = packet_text[inputs.refused] + " " if inputs.refused != "no_receipt" else ""
        return reason + t["unknown"], False

    signature = t["signed" if inputs.signed else "unsigned"]
    checks = inputs.receipt.get("checks")
    if not isinstance(checks, list) or not checks:
        return t["unknown"] + " " + signature, False

    passed, groups = 0, {"failed": [], "unverified": []}
    for check in checks:
        check = check if isinstance(check, dict) else {}
        if check.get("status") == "passed":
            passed += 1
            continue
        name = check.get("name")
        if not isinstance(name, str) or not review_packet._CHECK_NAME.fullmatch(name):
            name = t["unnamed"]
        groups["failed" if check.get("status") == "failed" else "unverified"].append(_span(name))

    summary = [f"{t['passed']} {passed}"]
    for status, names in groups.items():
        if names:
            shown = ", ".join(names[:limit])
            if limit is not None and len(names) > limit:
                shown += f", … (+{len(names) - limit})"
            summary.append(t[status] + " " + shown)
    return f"{t['checks']}: " + " · ".join(summary) + ". " + signature, any(groups.values())


def _failed_places(check, lang, t):
    """Where a failed check points and why, from the receipt: known labels, the rest inside code spans."""
    def number(value):
        return isinstance(value, int) and not isinstance(value, bool)

    def where(item):
        line = item.get("line")
        return _span(str(item.get("file") or item.get("path")) + (f":{line}" if number(line) else ""))

    def old_line(item, labels):
        """The same note as in the gate's report: this line number is of the file before the change."""
        if not number(item.get("line")):
            return ""
        note = lines_to_compare({"line": item["line"], "new_line": item.get("new_line") if number(item.get("new_line"))
                                 else None, "line_before_change": item.get("line_before_change") is True}, labels)
        return f" ({note.removeprefix('; ')})" if note else ""

    def rows(key):
        value = check.get(key)
        return value if isinstance(value, list) else []

    name = check.get("name")
    found = [item for item in rows("findings") if isinstance(item, dict)]
    if name == "test_integrity":
        labels = gate._INTEGRITY_RU if lang == "ru" else gate._INTEGRITY_EN
        return [f"{labelled(item, labels)}: {where(item)}{old_line(item, labels)}" for item in found
                if item.get("kind") in labels and is_weakening(item)]
    if name == "secrets":
        return [f"{t['secret']}: {where(item)}" for item in found]
    if name == "protected_paths":
        return [f"{t['protected']}: {where(item)}" for item in found if is_weakening(item)]
    if name == "agent_scope":
        return [f"{t['outside']}: {_span(path)}" for path in rows("outside") if isinstance(path, str)]
    if name == "tests" and rows("failed_tests"):
        return [f"{t['test']}: {_span(test)}" for test in rows("failed_tests") if isinstance(test, str)]
    code = check.get("exit_code")
    return [t["exit"].format(code=code)] if isinstance(code, int) and not isinstance(code, bool) else []


def _failures(inputs, lang, t):
    """Up to three places for every failed check, five checks at most."""
    checks = inputs.receipt.get("checks") if inputs.receipt else None
    rows = []
    for check in checks if isinstance(checks, list) else []:
        if not isinstance(check, dict) or check.get("status") != "failed":
            continue
        name = check.get("name")
        if not isinstance(name, str) or not review_packet._CHECK_NAME.fullmatch(name):
            continue
        places = _failed_places(check, lang, t)
        if places:
            more = f" … (+{len(places) - 3})" if len(places) > 3 else ""
            rows.append(f"- {_span(name)}: " + "; ".join(places[:3]) + more + ".")
    return _capped(rows, lang)


def _unread(change, lang):
    """What the map of the change could not look at. Silence about it would read as "nothing found"."""
    text = review_map._RU if lang == "ru" else review_map._EN
    rows = [text["limits"][change.links_note]] if change.links_note else []
    if change.other_code and not change.links_note:
        rows.append(text["other"].format(n=change.other_code))
    if change.unreadable:
        rows.append(text["unreadable"].format(files=review_map._files(change.unreadable, text["more"])))
    return rows


def _places(change, lang, t):
    imports = (f"- {_span(user)} {t['imports']} {_span(path)}."
               for path, users in change.lost for user in users)
    calls = (f"- {_span(place)} {t['uses']} {_span(item.old)} ({_span(item.path)})."
             for item in change.breaks for place in item.places)
    return _capped([*imports, *calls], lang)


def _details(change, lang, t):
    rows = _change_parts.render(change.parts, lang) if change.parts else []
    rows += _capped([f"- {t['link']}: {_span(x)} → {_span(y)}." for _, _, x, y, _ in change.new_links], lang)
    rows += _capped([f"- {t['cycle']}: " + " → ".join(map(_span, route)) + "." for route, _, _ in change.cycles], lang)
    if rows:
        return [f"<details><summary>{t['details']}</summary>", "", *rows, "", "</details>", ""]
    return []


def render(inputs: review_packet.PacketInputs, lang: str, *, pr_head: str | None = None) -> Comment:
    if pr_head is not None and not _forge_comment.SHA.fullmatch(pr_head):
        raise ValueError("invalid pull request head SHA")
    t = _RU if lang == "ru" else _EN
    change = inputs.change
    groups = {"code": [], "tests": [], "other": []}
    for item in change.files:
        groups[item.kind if item.kind in groups else "other"].append(item)
    sizes = []
    for kind, files in groups.items():
        known = [f for f in files if f.added is not None and f.removed is not None]
        delta = f"+{sum(f.added for f in known)}/−{sum(f.removed for f in known)}"
        if len(known) < len(files):
            delta += " + ?"
        sizes.append(f"{t[kind]} {len(files)} ({delta})" if files else f"{t[kind]} 0")
    code_lines = sum(f.lines for f in groups["code"])
    checks, has_problems = _checks(inputs, lang, t)
    title = f"## {t['title']} · {_span((pr_head or inputs.head_sha)[:8])}"
    opening = [_forge_comment.MARKER, title, "",
               t["size"] + ": " + " · ".join(sizes), "", checks]
    failures = _failures(inputs, lang, t)
    if failures:
        opening += ["", *failures]
    places = _places(change, lang, t)
    coverage = inputs.coverage
    missed = coverage and any(f.missed_count for f in coverage.files)
    interesting = bool(has_problems or places or missed or change.parts or code_lines >= 200)
    unread = _unread(change, lang)
    if unread:
        opening += ["", " ".join(unread)]
    elif not interesting:
        opening += ["", t["quiet"]]
    if places:
        opening += ["", "### " + t["places"], "", *places]
    if coverage and (missed or coverage.no_data or coverage.problems):
        # Keep the open report short even if many broken reports were supplied.
        shown = replace(coverage, problems=coverage.problems[:2], problem_reports=coverage.problem_reports[:2])
        title, *rest = diff_coverage.render(shown, lang, limit=5)
        opening += ["", "#" + title, *rest]  # one level below the title of the comment
    if change.order:
        opening += ["", "### " + t["start"], ""]
        table = len(change.order) > 3
        if table:
            opening += ["| " + t["columns"] + " |", "|---|---:|"]
        for item, *_ in change.order[:5]:
            delta = f"+{item.added} / −{item.removed}" if item.added is not None else "—"
            opening.append(f"| {_span(item.path)} | {delta} |" if table else f"- {_span(item.path)}")
        if len(change.order) > 5:
            opening.append(f"| {_capped(change.order, lang)[-1][2:]} | |")
    ending = [t["human"]]
    if coverage is None:
        ending.insert(0, diff_coverage.render(None, lang, limit=5)[0] + "\n")
    folded = _details(change, lang, t)

    def assemble(lines, details):
        return "\n".join([*lines, "", *details, *ending, ""])

    body = assemble(opening, folded)
    if len(body) >= _BODY_LIMIT:
        body = assemble(opening, [])
    if len(body) >= _BODY_LIMIT:
        # Only the receipt can supply an unbounded open list. Keep whole names and the signature.
        index = opening.index(checks)
        opening[index], _ = _checks(inputs, lang, t, limit=5)
        body = assemble(opening, [])
    return Comment(body, interesting)


def configure_parser(subparsers):
    parser = subparsers.add_parser("review-comment", help="Render or update one short pull request comment.")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--gate-receipt", type=Path)
    parser.add_argument("--coverage", type=Path, action="append")
    parser.add_argument("--lang", choices=("en", "ru"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--post", choices=("github", "gitlab"))
    parser.add_argument("--number", help="GitHub pull request number.")
    parser.add_argument("--comment-author", default="github-actions[bot]", help="Expected GitHub comment login.")
    parser.add_argument("--pr-head", help="Current PR head SHA to display and recheck before writing.")
    parser.add_argument("--always", action="store_true", help="Also create a comment on a quiet change.")
    parser.set_defaults(handler=run)


def run(args):
    tokens = _forge_comment.Tokens.take()
    key, _ = gate.take_receipt_key_from_env()
    try:
        inputs = review_packet.load_inputs(args.repo.expanduser(), args.base, args.head, args.gate_receipt,
                                           key=key, coverage_reports=args.coverage, quiet_git=True)
        comment = render(inputs, gate.resolve_lang(args.lang), pr_head=args.pr_head)
        if any(secret and secret in comment.body for secret in (tokens.github, tokens.gitlab)):
            raise _forge_comment.CommentError("comment contains the posting credential")
        if args.output:
            args.output.expanduser().write_text(comment.body, encoding="utf-8")
        if not args.post:
            sys.stdout.write(comment.body)
            status = "rendered"
        else:
            status = _forge_comment.post(args.post, comment.body, args.always or comment.interesting,
                                         token=tokens.github if args.post == "github" else tokens.gitlab,
                                         number=args.number, author=args.comment_author,
                                         pr_head=args.pr_head)
    except _forge_comment.CommentError as exc:
        status = str(exc)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        status = "could not render or write the comment (check refs and paths)"
    else:
        print(f"skilllayer review-comment: {status}", file=sys.stderr)
        return 0
    print(f"skilllayer review-comment: {status}", file=sys.stderr)
    return 1
