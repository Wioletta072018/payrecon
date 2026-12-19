from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from defusedxml import ElementTree as SafeET
from pydantic import BaseModel
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from .models import BankTransaction, StatementImport, TxStatus
from .money import parse_amount

INSERT_CHUNK = 500


@dataclass(frozen=True)
class ParsedTransaction:
    booked_at: date
    amount_cents: int
    currency: str
    purpose: str
    payer_name: str | None = None
    payer_tax_code: str | None = None
    payer_iban: str | None = None
    bank_ref: str | None = None


def normalize_iban(value: str | None) -> str | None:
    if not value:
        return None
    return re.sub(r"\s+", "", value).upper() or None


def normalize_tax_code(value: str | None) -> str | None:
    if not value:
        return None
    return re.sub(r"\D", "", value) or None


def _fingerprint(tx: ParsedTransaction) -> tuple[str, ...]:
    """Fields that identify a row when the bank gives no reference, in normalized form."""
    return (
        tx.booked_at.isoformat(),
        str(tx.amount_cents),
        tx.currency.upper(),
        normalize_tax_code(tx.payer_tax_code) or "",
        normalize_iban(tx.payer_iban) or "",
        " ".join(tx.purpose.split()).lower(),
    )


def idem_key(tx: ParsedTransaction, ordinal: int) -> str:
    """The bank's reference is the best key. Without it: a hash of the fields plus the
    ordinal among identical rows of the file, so two equal payments on one day both stay."""
    if tx.bank_ref:
        raw = f"ref|{tx.bank_ref}|{tx.booked_at.isoformat()}|{tx.amount_cents}"
    else:
        raw = "|".join([*_fingerprint(tx), str(ordinal)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def with_ordinals(txs: Sequence[ParsedTransaction]) -> list[tuple[ParsedTransaction, int]]:
    seen: Counter[tuple[str, ...]] = Counter()
    out = []
    for tx in txs:
        key = _fingerprint(tx)
        out.append((tx, seen[key]))
        seen[key] += 1
    return out


@dataclass(frozen=True)
class ImportResult:
    import_id: int
    total: int
    new: int
    skipped_outgoing: int

    @property
    def duplicates(self) -> int:
        return self.total - self.skipped_outgoing - self.new


def import_transactions(
    session: Session,
    txs: Sequence[ParsedTransaction],
    *,
    source: str,
    file_name: str,
    file_bytes: bytes,
) -> ImportResult:
    incoming = [tx for tx in txs if tx.amount_cents > 0]
    record = StatementImport(
        source=source,
        file_name=file_name[:300],
        file_sha256=hashlib.sha256(file_bytes).hexdigest(),
        rows_total=len(txs),
        rows_new=0,
    )
    session.add(record)
    session.flush()
    rows = [
        {
            "idem_key": idem_key(tx, ordinal),
            "import_id": record.id,
            "booked_at": tx.booked_at,
            "amount_cents": tx.amount_cents,
            "currency": tx.currency.upper(),
            "payer_name": (tx.payer_name or "")[:300] or None,
            "payer_tax_code": normalize_tax_code(tx.payer_tax_code),
            "payer_iban": normalize_iban(tx.payer_iban),
            "purpose": tx.purpose,
            "bank_ref": (tx.bank_ref or "")[:100] or None,
            "status": TxStatus.NEW,
        }
        for tx, ordinal in with_ordinals(incoming)
    ]
    dialect = session.get_bind().dialect.name
    insert = postgresql.insert if dialect == "postgresql" else sqlite.insert
    inserted = 0
    for start in range(0, len(rows), INSERT_CHUNK):
        stmt = (
            insert(BankTransaction)
            .values(rows[start : start + INSERT_CHUNK])
            .on_conflict_do_nothing(index_elements=["idem_key"])
            .returning(BankTransaction.id)
        )
        inserted += len(session.execute(stmt).all())
    record.rows_new = inserted
    session.flush()
    return ImportResult(record.id, len(txs), inserted, len(txs) - len(incoming))


class CsvMapping(BaseModel):
    """Which statement column means what; every bank exports its own layout."""

    delimiter: str = ","
    encoding: str = "utf-8"
    decimal_sep: str = "."
    date_format: str = "%Y-%m-%d"
    date: str = "date"
    amount: str | None = "amount"
    credit: str | None = None
    debit: str | None = None
    currency: str | None = "currency"
    default_currency: str = "UAH"
    payer_name: str | None = "payer_name"
    payer_tax_code: str | None = "payer_tax_code"
    payer_iban: str | None = "payer_iban"
    purpose: str = "purpose"
    bank_ref: str | None = "bank_ref"

    def required_columns(self) -> list[str]:
        money = [self.amount] if self.amount else [c for c in (self.credit, self.debit) if c]
        return [self.date, self.purpose, *money]


PRESETS: dict[str, CsvMapping] = {
    "generic": CsvMapping(),
    "ibank2ua": CsvMapping(
        delimiter=";",
        encoding="cp1251",
        decimal_sep="auto",
        date_format="%d.%m.%Y",
        date="Дата операції",
        amount=None,
        credit="Кредит",
        debit="Дебет",
        currency="Валюта",
        payer_name="Кореспондент",
        payer_tax_code="ЄДРПОУ кореспондента",
        payer_iban="Рахунок кореспондента",
        purpose="Призначення платежу",
        bank_ref="Ідентифікатор операції",
    ),
}


def _amount(text: str | None, decimal_sep: str) -> int:
    text = text or "0"
    if decimal_sep == "auto":
        decimal_sep = "," if "," in text and "." not in text else "."
    return parse_amount(text, decimal_sep)


def _date(text: str, date_format: str) -> date:
    """A date, or a date followed by a time ("01.12.2026 10:15:00")."""
    try:
        return datetime.strptime(text, date_format).date()
    except ValueError:
        first = text.split(maxsplit=1)[0] if text.strip() else text
        return datetime.strptime(first, date_format).date()


def _cell(row: dict[str, str], column: str | None) -> str | None:
    if column is None:
        return None
    value = (row.get(column) or "").strip()
    return value or None


def _column_key(name: str) -> str:
    """Header names compared without case, quotes and spaces; bank documents and exports mix
    the Latin i and the Ukrainian і in the same words."""
    return " ".join(name.strip().strip('"').casefold().replace("i", "і").split())


def _resolve(mapping: CsvMapping, header: Sequence[str]) -> CsvMapping:
    """The mapping with each column name replaced by the header's own spelling of it."""
    actual = {_column_key(h): h for h in header}
    columns = ("date", "amount", "credit", "debit", "currency", "payer_name",
               "payer_tax_code", "payer_iban", "purpose", "bank_ref")  # fmt: skip
    update = {}
    for field in columns:
        name = getattr(mapping, field)
        if name is not None and _column_key(name) in actual:
            update[field] = actual[_column_key(name)]
    return mapping.model_copy(update=update)


def parse_csv(data: bytes, mapping: CsvMapping) -> list[ParsedTransaction]:
    text = data.decode(mapping.encoding).lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text), delimiter=mapping.delimiter)
    mapping = _resolve(mapping, reader.fieldnames or [])
    missing = [c for c in mapping.required_columns() if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"missing columns: {', '.join(missing)} (wrong format or encoding?)")
    txs: list[ParsedTransaction] = []
    try:
        for row in reader:
            tx = _parse_row(row, mapping)
            if tx is not None:
                txs.append(tx)
    except (ValueError, csv.Error) as exc:
        raise ValueError(f"line {reader.line_num}: {exc}") from exc
    return txs


def _parse_row(row: dict[str, str], mapping: CsvMapping) -> ParsedTransaction | None:
    if mapping.amount:
        amount = _amount(_cell(row, mapping.amount), mapping.decimal_sep)
    else:
        credit = _amount(_cell(row, mapping.credit), mapping.decimal_sep)
        debit = _amount(_cell(row, mapping.debit), mapping.decimal_sep)
        amount = credit - debit
    booked = _date(_cell(row, mapping.date) or "", mapping.date_format)
    if amount == 0:
        return None
    return ParsedTransaction(
        booked_at=booked,
        amount_cents=amount,
        currency=(_cell(row, mapping.currency) or mapping.default_currency).upper(),
        purpose=_cell(row, mapping.purpose) or "",
        payer_name=_cell(row, mapping.payer_name),
        payer_tax_code=_cell(row, mapping.payer_tax_code),
        payer_iban=_cell(row, mapping.payer_iban),
        bank_ref=_cell(row, mapping.bank_ref),
    )


def to_csv(txs: Sequence[ParsedTransaction]) -> str:
    """A statement in the ``generic`` layout, for synthetic data and tests."""
    buffer = io.StringIO()
    fields = [
        "date",
        "amount",
        "currency",
        "payer_name",
        "payer_tax_code",
        "payer_iban",
        "purpose",
        "bank_ref",
    ]
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    for tx in txs:
        sign = "-" if tx.amount_cents < 0 else ""
        whole, frac = divmod(abs(tx.amount_cents), 100)
        writer.writerow(
            {
                "date": tx.booked_at.isoformat(),
                "amount": f"{sign}{whole}.{frac:02d}",
                "currency": tx.currency,
                "payer_name": tx.payer_name or "",
                "payer_tax_code": tx.payer_tax_code or "",
                "payer_iban": tx.payer_iban or "",
                "purpose": tx.purpose,
                "bank_ref": tx.bank_ref or "",
            }
        )
    return buffer.getvalue()


def _text(element: Any, path: str) -> str | None:
    found = element.find(path)
    if found is None or found.text is None:
        return None
    return found.text.strip() or None


def _party_id(party: Any) -> str | None:
    for path in (
        "{*}Id/{*}OrgId/{*}Othr/{*}Id",
        "{*}Pty/{*}Id/{*}OrgId/{*}Othr/{*}Id",
        "{*}Id/{*}PrvtId/{*}Othr/{*}Id",
        "{*}Pty/{*}Id/{*}PrvtId/{*}Othr/{*}Id",
    ):
        value = _text(party, path)
        if value:
            return value
    return None


def _purpose(detail: Any) -> str:
    return " ".join((el.text or "").strip() for el in detail.findall("{*}RmtInf/{*}Ustrd")).strip()


def _booking_date(entry: Any) -> date:
    for path in ("{*}BookgDt/{*}Dt", "{*}BookgDt/{*}DtTm", "{*}ValDt/{*}Dt", "{*}ValDt/{*}DtTm"):
        value = _text(entry, path)
        if value:
            return date.fromisoformat(value[:10])
    ref = _text(entry, "{*}AcctSvcrRef") or _text(entry, "{*}NtryRef") or "?"
    raise ValueError(f"entry {ref} has no booking or value date")


def parse_camt053(data: bytes) -> list[ParsedTransaction]:
    """camt.053 versions 001.02-001.08, namespace-agnostic; parsed with defusedxml."""
    root = SafeET.fromstring(data)
    txs: list[ParsedTransaction] = []
    for entry in root.iter():
        if not str(entry.tag).endswith("}Ntry") and entry.tag != "Ntry":
            continue
        sign = 1 if _text(entry, "{*}CdtDbtInd") == "CRDT" else -1
        amount_el = entry.find("{*}Amt")
        if amount_el is None or amount_el.text is None:
            continue
        currency = amount_el.get("Ccy", "UAH")
        booked = _booking_date(entry)
        entry_ref = _text(entry, "{*}AcctSvcrRef") or _text(entry, "{*}NtryRef")
        details = entry.findall("{*}NtryDtls/{*}TxDtls")
        amounts = [_text(d, "{*}AmtDtls/{*}TxAmt/{*}Amt") or _text(d, "{*}Amt") for d in details]
        if len(details) > 1 and not all(amounts):
            txs.append(
                ParsedTransaction(
                    booked_at=booked,
                    amount_cents=sign * parse_amount(amount_el.text),
                    currency=currency,
                    purpose=" | ".join(p for p in map(_purpose, details) if p),
                    bank_ref=entry_ref,
                )
            )
            continue
        for detail, own_amount in zip(details or [None], amounts or [None], strict=True):
            ref = entry_ref if len(details) <= 1 else None
            name = tax = iban = None
            purpose = ""
            tx_amount = amount_el.text
            if detail is not None:
                if own_amount and len(details) > 1:
                    tx_amount = own_amount
                ref = _text(detail, "{*}Refs/{*}AcctSvcrRef") or ref
                debtor = detail.find("{*}RltdPties/{*}Dbtr")
                if debtor is not None:
                    name = _text(debtor, "{*}Nm") or _text(debtor, "{*}Pty/{*}Nm")
                    tax = _party_id(debtor)
                iban = _text(detail, "{*}RltdPties/{*}DbtrAcct/{*}Id/{*}IBAN")
                purpose = _purpose(detail)
            txs.append(
                ParsedTransaction(
                    booked_at=booked,
                    amount_cents=sign * parse_amount(tx_amount),
                    currency=currency,
                    purpose=purpose,
                    payer_name=name,
                    payer_tax_code=tax,
                    payer_iban=iban,
                    bank_ref=ref,
                )
            )
    return txs


STATEMENT_FORMATS = ("auto", *PRESETS, "camt053")


def detect_format(data: bytes) -> str:
    """camt.053 is XML; a CSV is told apart by its header, so the user does not pick."""
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"<"):
        return "camt053"
    for name, mapping in PRESETS.items():
        if name != "generic" and _header_matches(head, mapping):
            return name
    return "generic"


def _header_matches(head: bytes, mapping: CsvMapping) -> bool:
    try:
        first_line = head.decode(mapping.encoding, errors="strict").splitlines()[0]
    except (UnicodeDecodeError, IndexError):
        return False
    found = {_column_key(c) for c in first_line.split(mapping.delimiter)}
    return all(_column_key(c) in found for c in mapping.required_columns())


def parse_statement(data: bytes, fmt: str = "auto") -> list[ParsedTransaction]:
    """Any supported statement; ``auto`` picks the format by the file's content."""
    if fmt == "auto":
        fmt = detect_format(data)
    if fmt == "camt053":
        return parse_camt053(data)
    if fmt in PRESETS:
        return parse_csv(data, PRESETS[fmt])
    raise ValueError(f"unknown statement format {fmt!r}; known: {', '.join(STATEMENT_FORMATS)}")
