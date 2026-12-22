from __future__ import annotations

from datetime import date

import pytest
from defusedxml import EntitiesForbidden
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from payrecon.importers import (
    PRESETS,
    ParsedTransaction,
    detect_format,
    import_transactions,
    parse_camt053,
    parse_csv,
    to_csv,
)
from payrecon.models import BankTransaction, StatementImport

from .statements import HEADER, INCOMING, OUTGOING, ibank


def _import(session: Session, txs: list[ParsedTransaction], data: bytes = b"x") -> tuple[int, int]:
    result = import_transactions(session, txs, source="csv", file_name="s.csv", file_bytes=data)
    return result.new, result.duplicates


GENERIC = (
    "date,amount,currency,payer_name,payer_tax_code,payer_iban,purpose,bank_ref\n"
    '2026-12-01,1200.50,uah,"ТОВ ""Ромашка""",12345678,ua21 3223 1300 0002 6007 2335 6600 1,'
    "Оплата за рах. 1043,REF-1\n"
    "2026-12-01,-300.00,UAH,,,,Комиссия банка,REF-2\n"
    "2026-12-01,0,UAH,,,,Пустая строка,\n"
)


def test_parse_generic_csv() -> None:
    txs = parse_csv(GENERIC.encode(), PRESETS["generic"])
    assert len(txs) == 2
    first = txs[0]
    assert first.amount_cents == 120050
    assert first.currency == "UAH"
    assert first.payer_name == 'ТОВ "Ромашка"'
    assert first.booked_at == date(2026, 12, 1)
    assert txs[1].amount_cents == -30000


def test_ibank2ua_export() -> None:
    txs = parse_csv(ibank(INCOMING, OUTGOING), PRESETS["ibank2ua"])
    assert [t.amount_cents for t in txs] == [150000, -20050]
    incoming = txs[0]
    assert incoming.booked_at == date(2026, 12, 1)
    assert incoming.currency == "UAH"
    assert incoming.payer_name == 'ТОВ "Ромашка"'
    assert incoming.payer_tax_code == "12345678"
    assert incoming.payer_iban == "UA903052992990000026006000001"
    assert incoming.bank_ref == "OP-0001"
    assert detect_format(ibank(INCOMING)) == "ibank2ua"


def test_ibank2ua_without_operation_id_and_with_either_decimal_mark() -> None:
    header = HEADER.removesuffix(";Iдентифiкатор операцiї")
    rows = [
        INCOMING.removesuffix(";OP-0001").replace(";1500,00;Оплата", ";1 500,25;Оплата"),
        INCOMING.removesuffix(";OP-0001").replace(";1500,00;Оплата", ";99.10;Оплата"),
    ]
    data = "\r\n".join([header, *rows]).encode("cp1251")
    txs = parse_csv(data, PRESETS["ibank2ua"])
    assert [t.amount_cents for t in txs] == [150025, 9910]
    assert txs[0].bank_ref is None


def test_bad_row_reports_line_number() -> None:
    data = b"date,amount,purpose\n2026-12-01,10,ok\n01/12/2026,10,bad\n"
    with pytest.raises(ValueError, match="line 3"):
        parse_csv(data, PRESETS["generic"])


def test_import_is_idempotent_and_skips_outgoing(session: Session) -> None:
    txs = parse_csv(GENERIC.encode(), PRESETS["generic"])
    result = import_transactions(
        session, txs, source="csv", file_name="s.csv", file_bytes=GENERIC.encode()
    )
    assert (result.total, result.new, result.skipped_outgoing) == (2, 1, 1)
    again = import_transactions(
        session, txs, source="csv", file_name="s.csv", file_bytes=GENERIC.encode()
    )
    assert (again.new, again.duplicates) == (0, 1)
    stored = session.scalars(select(BankTransaction)).one()
    assert stored.payer_iban == "UA213223130000026007233566001"
    assert session.scalar(select(func.count()).select_from(StatementImport)) == 2


def test_identical_payments_on_one_day_are_both_kept(session: Session) -> None:
    payment = ParsedTransaction(
        date(2026, 12, 1), 50_000, "UAH", "Абонентська плата", "ФОП Петренко"
    )
    assert _import(session, [payment, payment]) == (2, 0)
    assert _import(session, [payment, payment]) == (0, 2)
    assert _import(session, [payment]) == (0, 1)


def test_csv_roundtrip() -> None:
    txs = parse_csv(GENERIC.encode(), PRESETS["generic"])
    assert parse_csv(to_csv(txs).encode(), PRESETS["generic"]) == txs


CAMT = b"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
 <BkToCstmrStmt><Stmt>
  <Ntry>
   <Amt Ccy="UAH">1200.50</Amt><CdtDbtInd>CRDT</CdtDbtInd>
   <BookgDt><Dt>2026-12-01</Dt></BookgDt><AcctSvcrRef>BANK-1</AcctSvcrRef>
   <NtryDtls><TxDtls>
    <RltdPties>
     <Dbtr><Nm>TOV Romashka</Nm><Id><OrgId><Othr><Id>12345678</Id></Othr></OrgId></Id></Dbtr>
     <DbtrAcct><Id><IBAN>UA213223130000026007233566001</IBAN></Id></DbtrAcct>
    </RltdPties>
    <RmtInf><Ustrd>Oplata rah. 1043</Ustrd><Ustrd>bez PDV</Ustrd></RmtInf>
   </TxDtls></NtryDtls>
  </Ntry>
  <Ntry>
   <Amt Ccy="UAH">35.00</Amt><CdtDbtInd>DBIT</CdtDbtInd>
   <BookgDt><DtTm>2026-12-01T10:00:00</DtTm></BookgDt><AcctSvcrRef>BANK-2</AcctSvcrRef>
  </Ntry>
  <Ntry>
   <Amt Ccy="UAH">300.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>
   <BookgDt><Dt>2026-12-01</Dt></BookgDt><AcctSvcrRef>BATCH-1</AcctSvcrRef>
   <NtryDtls>
    <TxDtls><Refs><AcctSvcrRef>B-1</AcctSvcrRef></Refs>
     <AmtDtls><TxAmt><Amt Ccy="UAH">100.00</Amt></TxAmt></AmtDtls>
     <RmtInf><Ustrd>INV-7</Ustrd></RmtInf></TxDtls>
    <TxDtls><Refs><AcctSvcrRef>B-2</AcctSvcrRef></Refs>
     <AmtDtls><TxAmt><Amt Ccy="UAH">200.00</Amt></TxAmt></AmtDtls>
     <RmtInf><Ustrd>INV-8</Ustrd></RmtInf></TxDtls>
   </NtryDtls>
  </Ntry>
 </Stmt></BkToCstmrStmt>
</Document>
"""


def test_parse_camt053() -> None:
    txs = parse_camt053(CAMT)
    assert [(t.amount_cents, t.bank_ref) for t in txs] == [
        (120050, "BANK-1"),
        (-3500, "BANK-2"),
        (10000, "B-1"),
        (20000, "B-2"),
    ]
    first = txs[0]
    assert first.payer_name == "TOV Romashka"
    assert first.payer_tax_code == "12345678"
    assert first.payer_iban == "UA213223130000026007233566001"
    assert first.purpose == "Oplata rah. 1043 bez PDV"


def test_camt_batch_lines_do_not_collapse(session: Session) -> None:
    assert _import(session, parse_camt053(CAMT), CAMT) == (3, 0)


def test_camt_rejects_entity_expansion() -> None:
    evil = b"""<?xml version="1.0"?>
<!DOCTYPE d [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>
<Document><Ntry><Amt Ccy="UAH">&b;</Amt></Ntry></Document>"""
    with pytest.raises(EntitiesForbidden):
        parse_camt053(evil)


def test_missing_columns_are_reported_instead_of_importing_nothing() -> None:
    data = b"Date;Sum;Text\n01.12.2026;10,00;x\n"
    with pytest.raises(ValueError, match="missing columns: date, purpose, amount"):
        parse_csv(data, PRESETS["generic"])


def test_idempotency_key_ignores_formatting_of_iban_and_tax_code(session: Session) -> None:
    plain = ParsedTransaction(
        date(2026, 12, 1), 50_000, "UAH", "Оплата", payer_tax_code="12345678",
        payer_iban="UA213223130000026007233566001",
    )  # fmt: skip
    spaced = ParsedTransaction(
        date(2026, 12, 1), 50_000, "uah", "  Оплата ", payer_tax_code="1234-5678",
        payer_iban="ua21 3223 1300 0002 6007 2335 6600 1",
    )  # fmt: skip
    assert _import(session, [plain]) == (1, 0)
    assert _import(session, [spaced]) == (0, 1)


def test_large_statement_is_inserted_in_chunks(session: Session) -> None:
    txs = [
        ParsedTransaction(date(2026, 12, 1), 100 + n, "UAH", f"payment {n}", bank_ref=f"R{n}")
        for n in range(7_000)
    ]
    assert _import(session, txs) == (7_000, 0)
    assert _import(session, txs) == (0, 7_000)


def test_camt_batch_without_amounts_stays_whole() -> None:
    xml = b"""<?xml version="1.0"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt>
 <Ntry><Amt Ccy="UAH">300.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>
  <ValDt><Dt>2026-12-01</Dt></ValDt><AcctSvcrRef>BATCH-9</AcctSvcrRef>
  <NtryDtls>
   <TxDtls><RmtInf><Ustrd>INV-7</Ustrd></RmtInf></TxDtls>
   <TxDtls><RmtInf><Ustrd>INV-8</Ustrd></RmtInf></TxDtls>
  </NtryDtls></Ntry>
</Stmt></BkToCstmrStmt></Document>"""
    [tx] = parse_camt053(xml)
    assert (tx.amount_cents, tx.bank_ref, tx.purpose) == (30000, "BATCH-9", "INV-7 | INV-8")
    assert tx.booked_at == date(2026, 12, 1)
