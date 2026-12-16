"""Reverse-charge (RCM) category reference data, from data/reference/rcm_categories.json.

A category lists the HSN/SAC code prefixes it covers, the conditions under which it applies, its rate
periods and a verification status, in the same way as the HSN/SAC rate reference (schema v3). A category
match is only ever a hint: reverse charge is never inferred from a code alone, because whether it applies
also depends on the supplier, the recipient and the conditions of the notification.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.services.reference_data import GST_START, ReferenceDataError, VerificationStatus
from app.services.reference_data import _date as _iso_date

RCM_SCHEMA_VERSION = 1
_PREFIX_RE = re.compile(r"^\d{4}(\d{2}){0,2}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


@dataclass(frozen=True)
class RCMCategory:
    """One period of one reverse-charge category."""

    id: str
    description: str
    supply_type: str  # "goods" | "services"
    code_prefixes: tuple[str, ...]
    conditions: tuple[str, ...]
    status: VerificationStatus
    effective_from: date
    effective_to: date | None = None
    source: str | None = None
    notification_ref: str | None = None
    source_url: str | None = None
    verified_by: str | None = None
    verified_on: date | None = None
    notes: str | None = None

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED

    @property
    def unconditional(self) -> bool:
        return not self.conditions

    def covers(self, on: date) -> bool:
        return self.effective_from <= on and (self.effective_to is None or on <= self.effective_to)

    def label(self) -> str:
        ref = f", notification {self.notification_ref}" if self.notification_ref else ""
        return f"{self.id} ({self.description}; {self.status.value}{ref})"


class MatchKind(str, Enum):
    DEFINITE = "definite"  # the invoice code falls inside a listed prefix and the date is in a period
    POSSIBLE = "possible"  # the invoice code is broader than the prefix, or the invoice date is unknown


@dataclass(frozen=True)
class RCMMatch:
    line: int  # 1-based line number
    code: str
    category: RCMCategory
    kind: MatchKind


@dataclass(frozen=True)
class RCMReference:
    version: str
    source: str
    legal_status: str
    categories: tuple[RCMCategory, ...] = ()
    test_only: bool = False

    @property
    def verified_count(self) -> int:
        return len({c.id for c in self.categories if c.is_verified})

    def matches(self, line: int, code: str | None, on_date: date | None) -> list[RCMMatch]:
        """Categories that may cover one invoice line. An invoice code shorter than a listed prefix is only
        a possible match; so is any match when the invoice date is unknown."""
        code = (code or "").strip()
        if not code.isdigit() or len(code) < 4:
            return []
        found: list[RCMMatch] = []
        for category in self.categories:
            if on_date is not None and not category.covers(on_date):
                continue
            kinds = []
            for prefix in category.code_prefixes:
                if code.startswith(prefix):
                    kinds.append(MatchKind.DEFINITE)
                elif prefix.startswith(code):
                    kinds.append(MatchKind.POSSIBLE)
            if not kinds:
                continue
            definite = MatchKind.DEFINITE in kinds and on_date is not None
            found.append(RCMMatch(line, code, category, MatchKind.DEFINITE if definite else MatchKind.POSSIBLE))
        return found


def _text_list(value: Any, what: str, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ReferenceDataError(f"{what}: {field} must be a list of non-empty strings")
    return tuple(v.strip() for v in value)


def _category(row: dict[str, Any], test_only: bool, index: int) -> RCMCategory:
    cid = str(row.get("id", "")).strip()
    what = f"category {index} ({cid or 'no id'})"
    if not _ID_RE.match(cid):
        raise ReferenceDataError(f"{what}: id must be 1-64 letters, digits, '.', '_' or '-'")
    supply_type = row.get("supply_type")
    if supply_type not in ("goods", "services"):
        raise ReferenceDataError(f"{what}: supply_type must be 'goods' or 'services'")
    prefixes = _text_list(row.get("code_prefixes"), what, "code_prefixes")
    if not prefixes or not all(_PREFIX_RE.match(p) for p in prefixes):
        raise ReferenceDataError(f"{what}: code_prefixes must list codes of 4, 6 or 8 digits")
    start = _iso_date(row.get("effective_from"), what)
    if start is None:
        raise ReferenceDataError(f"{what}: effective_from is required")
    if start < GST_START:
        raise ReferenceDataError(f"{what}: effective_from {start} is before GST began on {GST_START}")
    end = _iso_date(row.get("effective_to"), what)
    if end is not None and end < start:
        raise ReferenceDataError(f"{what}: effective_to {end} is before effective_from {start}")
    try:
        status = VerificationStatus(row.get("verification_status"))
    except ValueError as exc:
        raise ReferenceDataError(
            f"{what}: verification_status must be one of {[s.value for s in VerificationStatus]}"
        ) from exc
    category = RCMCategory(
        id=cid,
        description=str(row.get("description") or "").strip(),
        supply_type=supply_type,
        code_prefixes=prefixes,
        conditions=_text_list(row.get("conditions"), what, "conditions"),
        status=status,
        effective_from=start,
        effective_to=end,
        source=row.get("source"),
        notification_ref=row.get("notification_ref"),
        source_url=row.get("source_url"),
        verified_by=row.get("verified_by"),
        verified_on=_iso_date(row.get("verified_on"), what),
        notes=row.get("notes"),
    )
    if not category.description or not category.source:
        raise ReferenceDataError(f"{what}: description and source are required")
    if status is not VerificationStatus.UNVERIFIED and not test_only:
        if not category.notification_ref or category.verified_on is None:
            raise ReferenceDataError(f"{what}: a {status.value} category needs notification_ref and verified_on")
        if not (category.source_url or "").startswith("https://"):
            raise ReferenceDataError(f"{what}: a {status.value} category needs an https source_url")
    return category


def load_rcm_reference(path: Path, *, allow_test_only: bool = False) -> RCMReference:
    raw = json.loads(path.read_text(encoding="utf-8"))
    meta = raw["metadata"]
    schema = int(meta.get("schema_version", 0))
    if schema != RCM_SCHEMA_VERSION:
        raise ReferenceDataError(f"{path.name}: unsupported RCM schema_version {schema}")
    test_only = bool(meta.get("test_only", False))
    if test_only and not allow_test_only:
        raise ReferenceDataError(f"{path.name} is a test-only dataset and cannot be used to check invoices")

    categories = [_category(row, test_only, i) for i, row in enumerate(raw["categories"], start=1)]
    by_id: dict[str, list[RCMCategory]] = {}
    for category in categories:
        by_id.setdefault(category.id, []).append(category)
    for cid, periods in by_id.items():
        periods.sort(key=lambda c: c.effective_from)
        for earlier, later in zip(periods, periods[1:], strict=False):
            if earlier.effective_to is None or earlier.effective_to >= later.effective_from:
                raise ReferenceDataError(
                    f"category {cid}: the period from {earlier.effective_from} overlaps the one from "
                    f"{later.effective_from}"
                )
    return RCMReference(
        version=meta["version"],
        source=meta["source"],
        legal_status=meta["legal_status"],
        categories=tuple(sorted(categories, key=lambda c: (c.id, c.effective_from))),
        test_only=test_only,
    )


EMPTY_RCM_REFERENCE = RCMReference(
    version="none", source="No RCM category data loaded.", legal_status="NOT LEGALLY AUTHORITATIVE."
)


@lru_cache
def get_rcm_reference() -> RCMReference:
    return load_rcm_reference(get_settings().reference_dir / "rcm_categories.json")
