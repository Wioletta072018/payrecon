"""Invoice numbers in a payment purpose: "рах. 12, 13, 15", "рах. №0012 від…", "INV-1043"."""

from __future__ import annotations

import re

KEY = re.compile(r"\b(?:рах\w*|inv(?:oice)?|інв(?:ойс)?\w*)\b\.?", re.IGNORECASE)
FACT = re.compile(r"\s*-?\s*фактур\w*", re.IGNORECASE)
TOKEN = re.compile(
    r"[\s\-:]*(?:№|N|#|no\.?)?\s*((?:[A-ZА-ЩЬЮЯҐЄІЇ]{1,4}[-/])?\d{1,8}(?:[-/]\d{1,6})?)\b",
    re.IGNORECASE,
)
SEP = re.compile(r"\s*(?:,|;|\bта\b|\bі\b|\bй\b|\band\b)\s*", re.IGNORECASE)


def norm(number: str) -> str:
    """Digits only, no leading zeros: "INV-0012" → "12"."""
    return re.sub(r"\D", "", number).lstrip("0") or "0"


def invoice_numbers(purpose: str) -> list[str]:
    found: list[str] = []
    for match in KEY.finditer(purpose):
        pos = match.end()
        fact = FACT.match(purpose, pos)
        if fact:
            pos = fact.end()
        while token := TOKEN.match(purpose, pos):
            found.append(norm(token.group(1)))
            pos = token.end()
            sep = SEP.match(purpose, pos)
            if not sep or not TOKEN.match(purpose, sep.end()):
                break
            pos = sep.end()
    return list(dict.fromkeys(found))
