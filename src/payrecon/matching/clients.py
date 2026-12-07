"""Who paid: tax code → IBAN → name.

Normalized names shorter than five characters ("agro", "alfa") are too easy to confuse, so
they are never matched by name; such payments need a known tax code or IBAN.
"""

from __future__ import annotations

from dataclasses import dataclass

from rapidfuzz import fuzz, process
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..importers import normalize_iban, normalize_tax_code
from ..models import Client, ClientAlias
from .names import normalize_name


@dataclass(frozen=True)
class ClientMatch:
    client_id: int
    method: str
    score: float


class ClientResolver:
    def __init__(
        self,
        session: Session,
        *,
        threshold: float = 90.0,
        margin: float = 5.0,
        min_name_len: int = 5,
    ) -> None:
        self.min_name_len = min_name_len
        self.threshold = threshold
        self.margin = margin
        self.by_tax: dict[str, int] = {}
        self.by_iban: dict[str, int] = {}
        self.by_name: dict[str, int] = {}
        self.ambiguous_names: set[str] = set()
        for client_id, name_norm, tax_code in session.execute(
            select(Client.id, Client.name_norm, Client.tax_code)
        ):
            if tax_code:
                self.by_tax[tax_code] = client_id
            self._add_name(name_norm, client_id)
        for client_id, kind, value in session.execute(
            select(ClientAlias.client_id, ClientAlias.kind, ClientAlias.value)
        ):
            if kind == "tax_code":
                self.by_tax[value] = client_id
            elif kind == "iban":
                self.by_iban[value] = client_id
            elif kind == "name":
                self._add_name(value, client_id)
        self._names = [
            n for n in self.by_name if n not in self.ambiguous_names and len(n) >= min_name_len
        ]

    def _add_name(self, name_norm: str, client_id: int) -> None:
        if not name_norm:
            return
        if self.by_name.get(name_norm, client_id) != client_id:
            self.ambiguous_names.add(name_norm)
        self.by_name[name_norm] = client_id

    def resolve(
        self, tax_code: str | None, iban: str | None, name: str | None
    ) -> ClientMatch | None:
        tax = normalize_tax_code(tax_code)
        if tax and tax in self.by_tax:
            return ClientMatch(self.by_tax[tax], "tax_code", 100.0)
        account = normalize_iban(iban)
        if account and account in self.by_iban:
            return ClientMatch(self.by_iban[account], "iban", 100.0)
        name_norm = normalize_name(name)
        if len(name_norm) < self.min_name_len or name_norm in self.ambiguous_names:
            return None
        if name_norm in self.by_name:
            return ClientMatch(self.by_name[name_norm], "name_exact", 100.0)
        candidates = process.extract(name_norm, self._names, scorer=fuzz.token_sort_ratio, limit=2)
        if not candidates:
            return None
        best_name, best_score, _ = candidates[0]
        second = candidates[1][1] if len(candidates) > 1 else 0.0
        if best_score >= self.threshold and best_score - second >= self.margin:
            return ClientMatch(self.by_name[best_name], "name_fuzzy", float(best_score))
        return None
