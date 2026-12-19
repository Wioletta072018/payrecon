from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import BankTransaction, Decision, DecisionMode, Invoice


@dataclass(frozen=True)
class Truth:
    """``lines``: what the system should propose, as (invoice number, amount) pairs; empty
    means the payment belongs in the queue. ``resolution``: what a person then posts for a
    queued payment; empty means it is not an invoice payment at all."""

    lines: tuple[tuple[str, int], ...]
    resolution: tuple[tuple[str, int], ...] = ()

    @property
    def is_queue(self) -> bool:
        return not self.lines


def dump_truth(truth: dict[str, Truth], path: Path) -> None:
    data = {
        ref: {"lines": [list(x) for x in t.lines], "resolution": [list(x) for x in t.resolution]}
        for ref, t in truth.items()
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _pairs(raw: list[list[Any]]) -> tuple[tuple[str, int], ...]:
    return tuple((str(number), int(amount)) for number, amount in raw)


def load_truth(path: Path) -> dict[str, Truth]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        ref: Truth(_pairs(item["lines"]), _pairs(item.get("resolution", [])))
        if isinstance(item, dict)
        else Truth(_pairs(item))
        for ref, item in data.items()
    }


def error_upper_bound(errors: int, n: int, z: float = 1.96) -> float | None:
    """95% upper bound of the error rate: rule of three for zero errors, Wilson otherwise."""
    if n == 0:
        return None
    if errors == 0:
        return min(1.0, 3.0 / n)
    p = errors / n
    centre = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return min(1.0, (centre + spread) / (1 + z * z / n))


@dataclass
class StepReport:
    proposals: int = 0
    correct: int = 0

    @property
    def precision(self) -> float | None:
        return self.correct / self.proposals if self.proposals else None

    @property
    def error_upper_95(self) -> float | None:
        return error_upper_bound(self.proposals - self.correct, self.proposals)


@dataclass
class EvalReport:
    total: int = 0
    proposed: int = 0
    queued: int = 0
    queued_correctly: int = 0
    missed: int = 0
    steps: dict[str, StepReport] = field(default_factory=lambda: defaultdict(StepReport))

    @property
    def coverage(self) -> float | None:
        return self.proposed / self.total if self.total else None

    @property
    def precision(self) -> float | None:
        correct = sum(s.correct for s in self.steps.values())
        return correct / self.proposed if self.proposed else None

    def render(self) -> str:
        def pct(value: float | None) -> str:
            return "—" if value is None else f"{value:.2%}"

        lines = [
            f"Платежів: {self.total}; з пропозицією: {self.proposed} ({pct(self.coverage)}); "
            f"у черзі: {self.queued}, з них по суті: {self.queued_correctly}, "
            f"пропущено: {self.missed}",
            f"Precision усіх пропозицій: {pct(self.precision)}",
            "",
            "| Крок | Пропозицій | Правильних | Precision | Верхня межа помилки (95%) |",
            "| --- | --- | --- | --- | --- |",
        ]
        for step, s in sorted(self.steps.items()):
            lines.append(
                f"| {step} | {s.proposals} | {s.correct} | {pct(s.precision)} "
                f"| {pct(s.error_upper_95)} |"
            )
        return "\n".join(lines)


def evaluate_against_truth(session: Session, truth: dict[str, Truth]) -> EvalReport:
    """Compare the system's first decision on every row with the right answer."""
    number_by_id = {
        invoice_id: number
        for invoice_id, number in session.execute(select(Invoice.id, Invoice.number))
    }
    report = EvalReport()
    txs = session.scalars(
        select(BankTransaction)
        .where(BankTransaction.bank_ref.in_(list(truth)))
        .options(selectinload(BankTransaction.decisions))
    ).all()
    for tx in txs:
        system = next((d for d in tx.decisions if d.mode is not DecisionMode.HUMAN), None)
        if system is None:
            continue
        if tx.bank_ref is None:
            continue
        expected = truth[tx.bank_ref]
        report.total += 1
        if system.proposal:
            report.proposed += 1
            got = sorted(
                (number_by_id.get(line["invoice_id"], "advance"), int(line["amount_cents"]))
                for line in system.proposal
            )
            step = report.steps[system.step]
            step.proposals += 1
            step.correct += int(got == sorted(expected.lines))
        else:
            report.queued += 1
            if expected.is_queue:
                report.queued_correctly += 1
            else:
                report.missed += 1
    return report


def review_agreement(session: Session) -> dict[str, StepReport]:
    """How often the accountant agreed with the system, per step: the basis for automation."""
    reviewed = session.scalars(
        select(Decision).where(Decision.reviewed_decision_id.is_not(None))
    ).all()
    system_ids = [d.reviewed_decision_id for d in reviewed]
    systems = {
        d.id: d for d in session.scalars(select(Decision).where(Decision.id.in_(system_ids)))
    }
    result: dict[str, StepReport] = defaultdict(StepReport)
    for human in reviewed:
        system = systems.get(human.reviewed_decision_id or -1)
        if system is None or not system.proposal:
            continue
        stats = result[system.step]
        stats.proposals += 1
        stats.correct += int(bool(human.agreed))
    return dict(result)
