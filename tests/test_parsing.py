from __future__ import annotations

import pytest

from payrecon.matching.invoice_numbers import invoice_numbers, norm
from payrecon.matching.names import normalize_name
from payrecon.money import format_amount, parse_amount


@pytest.mark.parametrize(
    ("purpose", "expected"),
    [
        ("Оплата за рах. №1043 від 03.11.2026, без ПДВ", ["1043"]),
        ("опл. рах 1043", ["1043"]),
        ("INV-1043 payment", ["1043"]),
        ("рах. №0012 від 01.11.2026", ["12"]),
        ("оплата за рах. 12, 13, 15 за листопад", ["12", "13", "15"]),
        ("за рахунками 12 та 13", ["12", "13"]),
        ("Invoice #2026-045", ["2026045"]),
        ("за послуги листопад", []),
        ("рахунок-фактура №45 від 01.12.2026", ["45"]),
        ("Оплата рах 1043 від 03.11.2026, 1 200,00 грн", ["1043"]),
        ("рах.12,13", ["12", "13"]),
        ("інвойс 2001", ["2001"]),
        ("Payment for investment 2026", []),
        ("згідно рахунку № 77 та 78", ["77", "78"]),
        ("Поповнення рахунку 26001234567890", []),
    ],
)
def test_invoice_numbers(purpose: str, expected: list[str]) -> None:
    assert invoice_numbers(purpose) == expected


def test_norm_strips_prefix_and_zeros() -> None:
    assert norm("INV-0012") == "12"
    assert norm("000") == "0"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('ТОВ "Ромашка-Плюс"', "romashka plius"),
        ("ПрАТ «Ромашка Плюс»", "romashka plius"),
        ("Товариство з обмеженою відповідальністю Ромашка Плюс", "romashka plius"),
        ("ROMASHKA PLIUS LLC", "romashka plius"),
        ("Приватне акціонерне товариство «Горизонт»", "horyzont"),
        ("HORYZONT LTD", "horyzont"),
        ("ФОП Іваненко Іван", "ivanenko ivan"),
        ("Згурський Юрій", "zghurskyi yurii"),
        ("Мар'яна Їжак", "mariana yizhak"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_name(raw: str | None, expected: str) -> None:
    assert normalize_name(raw) == expected


@pytest.mark.parametrize(
    ("text", "sep", "cents"),
    [
        ("1234.56", ".", 123456),
        ("1,234.56", ".", 123456),
        ("1 234,56", ",", 123456),
        ("1\u00a0234,5", ",", 123450),
        ("(100.00)", ".", -10000),
        ("-15.5", ".", -1550),
        ("0.005", ".", 1),
    ],
)
def test_parse_amount(text: str, sep: str, cents: int) -> None:
    assert parse_amount(text, sep) == cents


@pytest.mark.parametrize("text", ["12 грн", "NaN", "Infinity", "1e5", "", "--5", "1.2.3"])
def test_parse_amount_rejects_garbage(text: str) -> None:
    with pytest.raises(ValueError, match="not an amount"):
        parse_amount(text, ".")


def test_format_amount_uses_non_breaking_spaces() -> None:
    nbsp = "\u00a0"
    assert format_amount(123456789, "UAH") == f"1{nbsp}234{nbsp}567,89{nbsp}UAH"
    assert format_amount(-5, "EUR") == f"-0,05{nbsp}EUR"
