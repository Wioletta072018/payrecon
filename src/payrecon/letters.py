"""Reminder letter texts: built-in defaults, optionally overridden from a TOML file.

Placeholders: {number} invoice number, {due} due date, {amount} amount still owed,
{days} days overdue, {company} the sender's name. Anything else, including attribute or
index access, is refused when the file is loaded, so a typo fails at startup rather than
in a letter to a client.
"""

from __future__ import annotations

import string
import tomllib
from pathlib import Path

Letters = dict[str, tuple[str, str]]
PLACEHOLDERS = frozenset({"number", "due", "amount", "days", "company"})

DEFAULT_LETTERS: Letters = {
    "pre_due": (
        "Нагадування: строк оплати рахунку №{number} — {due}",
        "Добрий день!\n\nНагадуємо, що {due} настає строк оплати рахунку №{number} "
        "на суму {amount}.\nЯкщо рахунок уже оплачено, просто проігноруйте цей лист.\n\n{company}",
    ),
    "overdue_1": (
        "Рахунок №{number} не оплачено",
        "Добрий день!\n\nСтрок оплати рахунку №{number} на суму {amount} минув {due}. "
        "Якщо потрібна копія рахунку або оплата вже в дорозі, дайте відповідь на цей лист."
        "\n\n{company}",
    ),
    "overdue_2": (
        "Прострочення {days} дн. за рахунком №{number}",
        "Добрий день!\n\nЗа рахунком №{number} лишається борг {amount}, прострочення {days} дн. "
        "Будь ласка, повідомте, коли плануєте оплату.\n\n{company}",
    ),
    "escalation": (
        "Борг за рахунком №{number}: просимо зв'язатися з нами",
        "Добрий день!\n\nБорг за рахунком №{number} — {amount}, прострочення {days} дн. "
        "Просимо зв'язатися з нами, щоб домовитися про строки.\n\n{company}",
    ),
    "final": (
        "Останнє нагадування за рахунком №{number}",
        "Добрий день!\n\nБорг за рахунком №{number} — {amount}, прострочення {days} дн. "
        "Це останнє автоматичне нагадування.\n\n{company}",
    ),
}


def check_placeholders(text: str, where: str) -> None:
    try:
        fields = [field for _, field, _, _ in string.Formatter().parse(text) if field is not None]
    except ValueError as exc:
        raise ValueError(f"{where}: {exc} (a literal brace is written as {{{{ or }}}})") from exc
    for field in fields:
        if field not in PLACEHOLDERS:
            allowed = ", ".join(f"{{{name}}}" for name in sorted(PLACEHOLDERS))
            raise ValueError(f"{where}: unknown placeholder {{{field}}}; allowed: {allowed}")


def load_letters(path: Path | None) -> Letters:
    letters = dict(DEFAULT_LETTERS)
    if path is None:
        return letters
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"letters file {path}: {exc}") from exc
    unknown = sorted(set(data) - set(DEFAULT_LETTERS))
    if unknown:
        raise ValueError(
            f"letters file {path}: unknown letters {unknown}; known: {sorted(DEFAULT_LETTERS)}"
        )
    for name, entry in data.items():
        if not isinstance(entry, dict) or not set(entry) <= {"subject", "body"}:
            raise ValueError(f"letters file {path}: [{name}] may only have subject and body")
        subject = entry.get("subject", letters[name][0])
        body = entry.get("body", letters[name][1])
        if not isinstance(subject, str) or not isinstance(body, str):
            raise ValueError(f"letters file {path}: [{name}] subject and body must be text")
        if "\n" in subject or "\r" in subject or not subject.strip():
            raise ValueError(f"letters file {path}: [{name}] subject must be one non-empty line")
        check_placeholders(subject, f"[{name}] subject")
        check_placeholders(body, f"[{name}] body")
        letters[name] = (subject, body)
    return letters
