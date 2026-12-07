"""Company name normalization: legal forms, quotes, Ukrainian transliteration.

Transliteration follows the official Ukrainian table (Cabinet of Ministers resolution
No. 55 of 2010), the one the registry and banks use for Latin names, so "Горизонт" and
"HORYZONT" normalize alike.
"""

from __future__ import annotations

import re

_FULL_FORMS = re.compile(
    r"приватне акціонерне товариство|публічне акціонерне товариство|акціонерне товариство"
    r"|товариство з обмеженою відповідальністю|товариство з додатковою відповідальністю"
    r"|фізична особа[- ]підприємець|приватне підприємство|державне підприємство"
    r"|комунальне підприємство",
    re.IGNORECASE,
)
_SHORT_FORMS = {
    "tov", "tdv", "fop", "pp", "at", "pat", "prat", "zat", "dp", "kp",
    "llc", "ltd", "inc", "corp", "gmbh", "sp", "zoo", "plc", "co",
}  # fmt: skip
_LETTERS = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie",
    "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l",
    "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "",
    "ю": "iu", "я": "ia", "'": "", "’": "", "ʼ": "",
}  # fmt: skip
_WORD_START = {"є": "ye", "ї": "yi", "й": "y", "ю": "yu", "я": "ya"}
_APOSTROPHES = "'’ʼ"
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def transliterate(text: str) -> str:
    """Lower-case Ukrainian to Latin: "Згурський Юрій" → "zghurskyi yurii"."""
    out = []
    previous = ""
    for char in text:
        in_word = previous.isalpha() or previous in _APOSTROPHES
        if char in _WORD_START and not in_word:
            out.append(_WORD_START[char])
        elif char == "г" and previous == "з":
            out.append("gh")  # зг is "zgh", so it is not read as ж
        else:
            out.append(_LETTERS.get(char, char))
        previous = char
    return "".join(out)


def normalize_name(name: str | None) -> str:
    """'ТОВ "Горизонт-Плюс"' and 'HORYZONT PLIUS LLC' → 'horyzont plius'."""
    if not name:
        return ""
    text = transliterate(_FULL_FORMS.sub(" ", name.casefold()))
    tokens = [t for t in _NON_ALNUM.split(text) if t and t not in _SHORT_FORMS]
    return " ".join(tokens)
