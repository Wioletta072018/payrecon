"""How a payment amount can be spread over open invoices."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

SEARCH_BUDGET = 200_000


class SearchLimit(Exception):
    """Too many open invoices to search exhaustively; a person has to decide."""


@dataclass(frozen=True)
class OpenInvoice:
    id: int
    number_norm: str
    due_at: date
    residual_cents: int


@dataclass(frozen=True)
class Line:
    """One allocation line; ``invoice_id=None`` is an advance to the client."""

    invoice_id: int | None
    amount_cents: int

    def as_dict(self) -> dict[str, int | None]:
        return {"invoice_id": self.invoice_id, "amount_cents": self.amount_cents}

    @classmethod
    def from_dict(cls, data: dict[str, int | None]) -> Line:
        amount = data.get("amount_cents")
        if amount is None:
            raise ValueError("allocation line without amount")
        return cls(data.get("invoice_id"), int(amount))


def find_allocations(
    amount_cents: int,
    invoices: Sequence[OpenInvoice],
    *,
    tol_cents: int = 0,
    max_k: int = 4,
    limit: int = 2,
    budget: int | None = None,
) -> list[list[OpenInvoice]]:
    """Combinations of up to ``max_k`` invoices whose residuals add up to the amount.

    Smaller combinations come first, older invoices first within a size. The search stops
    at ``limit`` results (two already mean "ambiguous"). Residuals are positive, so branches
    that overshoot are cut; if the search still needs more than ``budget`` steps it raises
    SearchLimit instead of stalling the run.
    """
    budget = SEARCH_BUDGET if budget is None else budget
    high = amount_cents + tol_cents
    low = amount_cents - tol_cents
    ordered = [
        inv
        for inv in sorted(invoices, key=lambda i: (i.due_at, i.id))
        if 0 < inv.residual_cents <= high
    ]
    found: list[list[OpenInvoice]] = []
    picked: list[OpenInvoice] = []
    steps = 0

    def search(start: int, left: int, total: int) -> bool:
        nonlocal steps
        if left == 0:
            if low <= total <= high:
                found.append(list(picked))
            return len(found) >= limit
        for i in range(start, len(ordered) - left + 1):
            steps += 1
            if steps > budget:
                raise SearchLimit(f"more than {budget} combinations to check")
            invoice = ordered[i]
            if total + invoice.residual_cents > high:
                continue
            picked.append(invoice)
            done = search(i + 1, left - 1, total + invoice.residual_cents)
            picked.pop()
            if done:
                return True
        return False

    for size in range(1, min(max_k, len(ordered)) + 1):
        if search(0, size, 0):
            break
    return found


def plan_full(invoices: Sequence[OpenInvoice]) -> list[Line]:
    return [Line(inv.id, inv.residual_cents) for inv in invoices]


def plan_partial(amount_cents: int, invoices: Sequence[OpenInvoice]) -> list[Line]:
    """Pay the oldest invoices first; whatever exceeds the debt becomes an advance."""
    lines: list[Line] = []
    left = amount_cents
    for inv in sorted(invoices, key=lambda i: (i.due_at, i.id)):
        if left <= 0:
            break
        part = min(left, inv.residual_cents)
        if part > 0:
            lines.append(Line(inv.id, part))
            left -= part
    if left > 0:
        lines.append(Line(None, left))
    return lines
