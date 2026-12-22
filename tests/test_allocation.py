from __future__ import annotations

from datetime import date, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from payrecon.matching.allocation import (
    Line,
    OpenInvoice,
    SearchLimit,
    find_allocations,
    plan_full,
    plan_partial,
)

BASE = date(2026, 10, 1)


def inv(id_: int, residual: int, days: int = 0) -> OpenInvoice:
    return OpenInvoice(id_, str(id_), BASE + timedelta(days=days), residual)


INVOICES = [inv(1, 100_000, 0), inv(2, 250_000, 14), inv(3, 150_000, 31), inv(4, 250_000, 45)]


def ids(combos: list[list[OpenInvoice]]) -> list[list[int]]:
    return [[i.id for i in combo] for combo in combos]


def test_single_invoice() -> None:
    assert ids(find_allocations(100_000, INVOICES)) == [[1]]


def test_identical_amounts_are_ambiguous() -> None:
    assert ids(find_allocations(250_000, INVOICES)) == [[2], [4]]


def test_combinations_are_searched_smallest_first() -> None:
    assert ids(find_allocations(400_000, INVOICES)) == [[2, 3], [3, 4]]
    assert ids(find_allocations(500_000, INVOICES)) == [[2, 4], [1, 2, 3]]


def test_tolerance() -> None:
    assert find_allocations(100_500, INVOICES) == []
    assert ids(find_allocations(100_500, INVOICES, tol_cents=1_000)) == [[1]]


def test_max_k_limits_search() -> None:
    assert find_allocations(750_000, INVOICES, max_k=2) == []
    assert ids(find_allocations(750_000, INVOICES, max_k=4)) == [[1, 2, 3, 4]]


def test_search_is_bounded() -> None:
    many = [inv(i, 1_000 + 7 * i, i) for i in range(300)]
    with pytest.raises(SearchLimit):
        find_allocations(10**9, many, budget=10_000)
    assert ids(find_allocations(1_007, many, budget=10_000)) == [[1]]


def test_plan_partial_pays_oldest_first_and_keeps_advance() -> None:
    assert plan_partial(300_000, INVOICES[:2]) == [Line(1, 100_000), Line(2, 200_000)]
    assert plan_partial(400_000, INVOICES[:2]) == [
        Line(1, 100_000),
        Line(2, 250_000),
        Line(None, 50_000),
    ]
    assert plan_full(INVOICES[:1]) == [Line(1, 100_000)]


def test_line_roundtrip() -> None:
    line = Line(None, 42)
    assert Line.from_dict(line.as_dict()) == line


residuals = st.lists(st.integers(min_value=1, max_value=10_000_000), min_size=1, max_size=8)


@given(residuals=residuals, amount=st.integers(min_value=1, max_value=50_000_000))
def test_plan_partial_never_loses_or_overpays(residuals: list[int], amount: int) -> None:
    invoices = [inv(i + 1, r, i) for i, r in enumerate(residuals)]
    lines = plan_partial(amount, invoices)
    assert sum(line.amount_cents for line in lines) == amount
    by_id = {i.id: i.residual_cents for i in invoices}
    for line in lines:
        assert line.amount_cents > 0
        if line.invoice_id is not None:
            assert line.amount_cents <= by_id[line.invoice_id]
    advance = [line for line in lines if line.invoice_id is None]
    assert bool(advance) == (amount > sum(residuals))


@given(residuals=residuals, pick=st.data())
def test_found_combinations_sum_to_amount(residuals: list[int], pick: st.DataObject) -> None:
    invoices = [inv(i + 1, r, i) for i, r in enumerate(residuals)]
    chosen = pick.draw(st.lists(st.sampled_from(invoices), min_size=1, max_size=4, unique=True))
    amount = sum(i.residual_cents for i in chosen)
    combos = find_allocations(amount, invoices, limit=5)
    assert combos, "a combination that exists must be found"
    for combo in combos:
        assert sum(i.residual_cents for i in combo) == amount
        assert len({i.id for i in combo}) == len(combo)
