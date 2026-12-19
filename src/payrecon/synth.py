from __future__ import annotations

import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy.orm import Session

from .evaluation import Truth
from .importers import ParsedTransaction
from .matching.invoice_numbers import norm
from .matching.names import normalize_name
from .models import Client, ClientAlias, Invoice

STEMS = [
    "Ромашка", "Вектор", "Горизонт", "Альфа", "Сигма", "Прайм", "Північ", "Дельта", "Оріон",
    "Мрія", "Каскад", "Енергія", "Техно", "Будсервіс", "Агро", "Медіа", "Логістик", "Фарм",
    "Інтер", "Стандарт",
]  # fmt: skip
SUFFIXES = ["", " Плюс", " Груп", " Трейд", " Сервіс", " Девелопмент"]
FORMS = ["ТОВ", "ФОП", "ПП", "ПрАТ"]
PERSONS = [
    "Іваненко Іван Іванович",
    "Петренко Олена Петрівна",
    "Сидоренко Сергій Сергійович",
    "Коваленко Андрій Миколайович",
]
SUBSCRIPTIONS = [500_000, 990_000, 1_200_000, 2_500_000]
CASES: dict[str, float] = {
    "exact": 40,
    "format": 15,
    "multi": 10,
    "partial": 10,
    "amount_only": 10,
    "identical": 5,
    "third_party": 5,
    "refund": 5,
    "wrong_number": 0.5,
}


@dataclass
class SynthConfig:
    clients: int = 40
    transactions: int = 600
    seed: int = 42
    start: date = date(2026, 9, 1)
    days: int = 90
    currency: str = "UAH"

    @property
    def end(self) -> date:
        return self.start + timedelta(days=self.days)


@dataclass
class _ClientState:
    id: int
    name: str
    tax_code: str
    iban: str
    iban_known: bool
    open: dict[int, int] = field(default_factory=dict)


@dataclass
class SynthResult:
    transactions: list[ParsedTransaction]
    truth: dict[str, Truth]
    cases: Counter[str]


def _fmt_date(d: date) -> str:
    return d.strftime("%d.%m.%Y")


def generate(session: Session, cfg: SynthConfig) -> SynthResult:
    rng = random.Random(cfg.seed)
    clients: list[_ClientState] = []
    numbers: dict[int, str] = {}
    amounts: dict[int, int] = {}
    issue_dates: dict[int, date] = {}
    next_number = 1001
    tax_codes: set[str] = set()

    for i in range(cfg.clients):
        stem = STEMS[i % len(STEMS)]
        suffix = SUFFIXES[(i // len(STEMS)) % len(SUFFIXES)]
        name = f'{rng.choice(FORMS)} "{stem}{suffix}"'
        tax_code = str(rng.randrange(10_000_000, 99_999_999))
        while tax_code in tax_codes:
            tax_code = str(rng.randrange(10_000_000, 99_999_999))
        tax_codes.add(tax_code)
        iban = "UA" + "".join(str(rng.randrange(10)) for _ in range(27))
        record = Client(
            name=name,
            name_norm=normalize_name(name),
            tax_code=tax_code,
            emails=[f"billing{i}@client{i}.example"],
        )
        session.add(record)
        session.flush()
        iban_known = rng.random() < 0.5
        if iban_known:
            session.add(ClientAlias(client_id=record.id, kind="iban", value=iban, source="rule"))
        state = _ClientState(record.id, name, tax_code, iban, iban_known)

        subscription = rng.choice(SUBSCRIPTIONS)
        months = rng.randint(6, 10)
        one_offs = rng.randint(6, 10)
        plan = [subscription] * months + [
            rng.randrange(100_000, 5_000_000) for _ in range(one_offs)
        ]
        rng.shuffle(plan)
        for k, amount in enumerate(plan):
            issued = cfg.end - timedelta(days=30 * (len(plan) - 1 - k) + rng.randint(0, 20))
            invoice = Invoice(
                client_id=record.id,
                number=str(next_number),
                number_norm=norm(str(next_number)),
                issued_at=issued,
                due_at=issued + timedelta(days=10),
                amount_cents=amount,
                currency=cfg.currency,
            )
            session.add(invoice)
            session.flush()
            numbers[invoice.id] = invoice.number
            amounts[invoice.id] = amount
            issue_dates[invoice.id] = issued
            state.open[invoice.id] = amount
            next_number += 1
        clients.append(state)

    txs: list[ParsedTransaction] = []
    truth: dict[str, Truth] = {}
    counts: Counter[str] = Counter()
    day = cfg.start

    def payer(client: _ClientState) -> tuple[str | None, str | None, str | None]:
        roll = rng.random()
        if roll < 0.7:
            return client.name, client.tax_code, None
        if roll < 0.9 and client.iban_known:
            return client.name.replace('"', ""), None, client.iban
        return client.name.replace('"', "«", 1).replace('"', "»", 1), None, None

    def avail(client: _ClientState) -> dict[int, int]:
        """Open invoices already issued on the payment date: only these can be paid."""
        return {i: r for i, r in client.open.items() if issue_dates[i] <= day}

    def with_open(predicate: Callable[[dict[int, int]], bool]) -> _ClientState | None:
        candidates = [c for c in clients if predicate(avail(c))]
        return rng.choice(candidates) if candidates else None

    def emit(
        case: str,
        client: _ClientState | None,
        amount: int,
        purpose: str,
        lines: list[tuple[int, int]],
        identity: tuple[str | None, str | None, str | None] | None = None,
        resolution: list[tuple[int, int]] | None = None,
    ) -> None:
        """``resolution`` is what a person posts when the system rightly sends a payment to
        the queue; it keeps the generator's residuals in line with the reviewed books."""
        nonlocal day
        ref = f"SYN-{len(txs) + 1:06d}"
        name, tax, iban = identity or (payer(client) if client else (None, None, None))
        txs.append(
            ParsedTransaction(
                booked_at=day,
                amount_cents=amount,
                currency=cfg.currency,
                purpose=purpose,
                payer_name=name,
                payer_tax_code=tax,
                payer_iban=iban,
                bank_ref=ref,
            )
        )
        paid_lines = lines or resolution or []
        truth[ref] = Truth(
            tuple((numbers[i], a) for i, a in lines),
            tuple((numbers[i], a) for i, a in (resolution or [])) if not lines else (),
        )
        if paid_lines:
            if client is None:
                raise ValueError("a paid invoice needs a client")
            for invoice_id, paid in paid_lines:
                client.open[invoice_id] -= paid
                if client.open[invoice_id] <= 0:
                    del client.open[invoice_id]
        counts[case] += 1
        if rng.random() < cfg.days / max(cfg.transactions, 1):
            day += timedelta(days=1)

    def has_twins(invoices: dict[int, int]) -> bool:
        return any(n >= 2 for n in Counter(invoices.values()).values())

    def formats(number: str, issued: date) -> list[str]:
        return [
            f"Оплата за рах. №{number} від {_fmt_date(issued)}, без ПДВ",
            f"Оплата згідно рахунку № {number} від {_fmt_date(issued)}",
            f"Payment for invoice {number}",
        ]

    def variants(number: str, issued: date) -> list[str]:
        return [
            f"опл. рах {number}",
            f"INV-{number}",
            f"рах. №00{number} від {_fmt_date(issued)}",
            f"Оплата рахунку {number}",
        ]

    case_names = list(CASES)
    weights = list(CASES.values())
    while len(txs) < cfg.transactions:
        case = rng.choices(case_names, weights)[0]
        if case in ("exact", "format", "amount_only"):
            client = with_open(bool)
            if client is None:
                if not any(c.open for c in clients):
                    break
                day += timedelta(days=1)
                continue
            invoice_id = rng.choice(sorted(avail(client)))
            residual = client.open[invoice_id]
            number, issued = numbers[invoice_id], issue_dates[invoice_id]
            if case == "amount_only":
                same = [i for i, r in client.open.items() if r == residual and i != invoice_id]
                lines = [] if same else [(invoice_id, residual)]
                emit(
                    case,
                    client,
                    residual,
                    f"За послуги, {issued:%m.%Y}",
                    lines,
                    resolution=[(invoice_id, residual)],
                )
            else:
                pool = formats if case == "exact" else variants
                emit(
                    case,
                    client,
                    residual,
                    rng.choice(pool(number, issued)),
                    [(invoice_id, residual)],
                )
        elif case == "multi":
            client = with_open(lambda invoices: len(invoices) >= 2)
            if client is None:
                continue
            a, b = rng.sample(sorted(avail(client)), 2)
            amount = client.open[a] + client.open[b]
            purpose = (
                f"Оплата рах. {numbers[a]}, {numbers[b]}"
                if rng.random() < 0.5
                else "Оплата за договором"
            )
            emit(case, client, amount, purpose, [(a, client.open[a]), (b, client.open[b])])
        elif case == "partial":
            client = with_open(lambda invoices: any(r >= 200 for r in invoices.values()))
            if client is None:
                continue
            invoice_id = rng.choice(sorted(i for i, r in avail(client).items() if r >= 200))
            part = int(client.open[invoice_id] * rng.uniform(0.3, 0.7))
            emit(
                case,
                client,
                part,
                f"Часткова оплата рах. {numbers[invoice_id]}",
                [(invoice_id, part)],
            )
        elif case == "identical":
            client = with_open(has_twins)
            if client is None:
                continue
            twin = next(r for r, n in Counter(avail(client).values()).items() if n >= 2)
            oldest = min(
                (i for i, r in avail(client).items() if r == twin), key=lambda i: issue_dates[i]
            )
            emit(case, client, twin, "Абонентська плата", [], resolution=[(oldest, twin)])
        elif case == "wrong_number":
            client = with_open(has_twins)
            if client is None:
                continue
            twin = next(r for r, n in Counter(avail(client).values()).items() if n >= 2)
            paid, cited = rng.sample(sorted(i for i, r in avail(client).items() if r == twin), 2)
            emit(case, client, twin, f"Оплата рах. {numbers[cited]}", [(paid, twin)])
        elif case == "third_party":
            client = with_open(bool)
            if client is None:
                continue
            invoice_id = rng.choice(sorted(avail(client)))
            residual = client.open[invoice_id]
            person = (rng.choice(PERSONS), None, None)
            if rng.random() < 0.5:
                emit(
                    case,
                    client,
                    residual,
                    f"Оплата за {client.name} згідно рах. {numbers[invoice_id]}",
                    [(invoice_id, residual)],
                    identity=person,
                )
            else:
                emit(
                    case,
                    client,
                    residual,
                    "Оплата за послуги",
                    [],
                    identity=person,
                    resolution=[(invoice_id, residual)],
                )
        else:
            client = rng.choice(clients)
            amount = rng.randrange(10_000, 500_000)
            emit(case, client, amount, f"Повернення коштів за договором {rng.randint(10, 99)}", [])

    session.flush()
    return SynthResult(txs, truth, counts)
