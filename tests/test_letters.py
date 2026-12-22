from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from payrecon.config import Settings
from payrecon.letters import DEFAULT_LETTERS, load_letters

EXAMPLE = Path(__file__).resolve().parents[1] / "letters.example.toml"


def test_example_file_matches_the_built_in_texts() -> None:
    assert load_letters(EXAMPLE) == DEFAULT_LETTERS


def test_override_one_field_and_keep_the_rest(tmp_path: Path) -> None:
    path = tmp_path / "letters.toml"
    path.write_text('[final]\nsubject = "Рахунок №{number}: передаємо юристам"\n', encoding="utf-8")
    letters = load_letters(path)
    assert letters["final"] == ("Рахунок №{number}: передаємо юристам", DEFAULT_LETTERS["final"][1])
    assert letters["pre_due"] == DEFAULT_LETTERS["pre_due"]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[final]\nsubject = "Долг {client}"\n', "unknown placeholder {client}"),
        ('[final]\nbody = "{number.__class__}"\n', "unknown placeholder"),
        ('[final]\nbody = "сумма {amount"\n', "brace"),
        ('[final]\nsubject = "две\\nстроки"\n', "one non-empty line"),
        ('[final]\nsubjekt = "x"\n', "may only have subject and body"),
        ('[reminder]\nsubject = "x"\n', "unknown letters"),
        ("[final\n", "letters file"),
    ],
)
def test_mistakes_are_refused_with_a_reason(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "letters.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_letters(path)


def test_a_broken_file_stops_the_start(tmp_path: Path) -> None:
    path = tmp_path / "letters.toml"
    path.write_text('[final]\nsubject = "{oops}"\n', encoding="utf-8")
    with pytest.raises(ValidationError, match="unknown placeholder"):
        Settings(letters_file=path, _env_file=None)  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="letters file"):
        Settings(letters_file=tmp_path / "missing.toml", _env_file=None)  # type: ignore[call-arg]
