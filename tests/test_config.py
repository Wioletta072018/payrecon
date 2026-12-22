from __future__ import annotations

import pytest
from pydantic import ValidationError

from payrecon.config import Settings


def test_env_values_are_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAYRECON_USERS", '{"anna": "s3cret"}')
    monkeypatch.setenv("PAYRECON_AUTO_STEPS", '["number"]')
    monkeypatch.setenv("PAYRECON_SMTP_USER", "")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.users["anna"].get_secret_value() == "s3cret"
    assert settings.auto_steps == ["number"]
    assert not settings.smtp_user


def test_typo_in_auto_steps_fails_fast() -> None:
    with pytest.raises(ValidationError, match="unknown steps"):
        Settings(auto_steps=["numbr"], _env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("timezone", "Mars/Olympus", "unknown time zone"),
        ("sending_hours_start", 19, "earlier than"),
        ("amount_tolerance_cents", -1, "greater than or equal"),
    ],
)
def test_bad_values_fail_fast(field: str, value: object, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(**{field: value}, _env_file=None)  # type: ignore[arg-type, call-arg]
