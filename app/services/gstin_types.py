"""Special GSTIN type definitions, from data/reference/gstin_types.json.

The regular GSTIN structure (state code + PAN + entity code + 'Z' + checksum) is built into
app/validators/gstin.py. Every other kind of registration number (TDS, e-commerce TCS, UIN, non-resident)
is described only by this file, one definition per type, each with a verification status. A definition is
used to accept a GSTIN only when it is verified against official evidence; unverified definitions can only
send a GSTIN to manual review. Nothing about special GSTIN formats is hard-coded.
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
from app.services.reference_data import ReferenceDataError, VerificationStatus
from app.services.reference_data import _date as _iso_date

GSTIN_TYPES_SCHEMA_VERSION = 1
ROLES = frozenset({"supplier", "recipient"})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


class GSTINType(str, Enum):
    REGULAR = "regular"  # built in: the standard structure with 'Z' in position 14
    TDS = "tds"
    TCS_ECOMMERCE = "tcs_ecommerce"
    UIN = "uin"
    NON_RESIDENT = "non_resident"
    UNKNOWN = "unknown"  # no recognised structure, or the regular structure with an unusual 14th character


SPECIAL_TYPES = frozenset(GSTINType) - {GSTINType.REGULAR, GSTINType.UNKNOWN}
TYPE_LABELS = {
    GSTINType.REGULAR: "regular",
    GSTINType.TDS: "TDS deductor",
    GSTINType.TCS_ECOMMERCE: "e-commerce operator (TCS)",
    GSTINType.UIN: "UIN holder",
    GSTINType.NON_RESIDENT: "non-resident taxable person",
    GSTINType.UNKNOWN: "unknown",
}


@dataclass(frozen=True)
class GSTINTypeDefinition:
    id: str
    category: GSTINType
    description: str
    pattern: re.Pattern[str]  # matched against the whole normalised 15-character value
    state_code_check: bool  # positions 1-2 must be a known state/UT code
    checksum_check: bool  # position 15 must be the base-36 check character of positions 1-14
    allowed_roles: frozenset[str]
    status: VerificationStatus
    source: str
    notification_ref: str | None = None
    source_url: str | None = None
    verified_by: str | None = None
    verified_on: date | None = None
    notes: str | None = None

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED

    @property
    def label(self) -> str:
        return TYPE_LABELS[self.category]

    def describe(self) -> str:
        ref = f", {self.notification_ref}" if self.notification_ref else ""
        return f"{self.id} ({self.label}; {self.status.value}{ref})"


@dataclass(frozen=True)
class GSTINTypeReference:
    version: str
    source: str
    legal_status: str
    types: tuple[GSTINTypeDefinition, ...] = ()
    test_only: bool = False

    def matching(self, gstin: str | None) -> list[GSTINTypeDefinition]:
        if not gstin or len(gstin) != 15:
            return []
        return [t for t in self.types if t.pattern.fullmatch(gstin)]


def _definition(row: dict[str, Any], test_only: bool, index: int) -> GSTINTypeDefinition:
    tid = str(row.get("id", "")).strip()
    what = f"type {index} ({tid or 'no id'})"
    if not _ID_RE.match(tid):
        raise ReferenceDataError(f"{what}: id must be 1-64 letters, digits, '.', '_' or '-'")
    try:
        category = GSTINType(row.get("category"))
    except ValueError as exc:
        raise ReferenceDataError(f"{what}: category must be one of {sorted(t.value for t in SPECIAL_TYPES)}") from exc
    if category not in SPECIAL_TYPES:
        raise ReferenceDataError(f"{what}: the regular structure is built in; only special types can be defined")
    try:
        pattern = re.compile(str(row.get("pattern") or ""))
    except re.error as exc:
        raise ReferenceDataError(f"{what}: pattern is not a valid regular expression ({exc})") from exc
    if not pattern.pattern or pattern.fullmatch(""):
        raise ReferenceDataError(f"{what}: pattern must not match an empty value")
    roles = row.get("allowed_roles")
    if not isinstance(roles, list) or not roles or not set(roles) <= ROLES:
        raise ReferenceDataError(f"{what}: allowed_roles must list 'supplier' and/or 'recipient'")
    for flag in ("state_code_check", "checksum_check"):
        if not isinstance(row.get(flag), bool):
            raise ReferenceDataError(f"{what}: {flag} must be true or false")
    try:
        status = VerificationStatus(row.get("verification_status"))
    except ValueError as exc:
        raise ReferenceDataError(
            f"{what}: verification_status must be one of {[s.value for s in VerificationStatus]}"
        ) from exc
    definition = GSTINTypeDefinition(
        id=tid,
        category=category,
        description=str(row.get("description") or "").strip(),
        pattern=pattern,
        state_code_check=row["state_code_check"],
        checksum_check=row["checksum_check"],
        allowed_roles=frozenset(roles),
        status=status,
        source=str(row.get("source") or "").strip(),
        notification_ref=row.get("notification_ref"),
        source_url=row.get("source_url"),
        verified_by=row.get("verified_by"),
        verified_on=_iso_date(row.get("verified_on"), what),
        notes=row.get("notes"),
    )
    if not definition.description or not definition.source:
        raise ReferenceDataError(f"{what}: description and source are required")
    for example in row.get("examples_must_match") or []:
        if not pattern.fullmatch(str(example)):
            raise ReferenceDataError(f"{what}: pattern does not match its own example '{example}'")
    if status is not VerificationStatus.UNVERIFIED and not test_only:
        if not definition.notification_ref or definition.verified_on is None:
            raise ReferenceDataError(f"{what}: a {status.value} type needs notification_ref and verified_on")
        if not (definition.source_url or "").startswith("https://"):
            raise ReferenceDataError(f"{what}: a {status.value} type needs an https source_url")
    return definition


def load_gstin_types(path: Path, *, allow_test_only: bool = False) -> GSTINTypeReference:
    raw = json.loads(path.read_text(encoding="utf-8"))
    meta = raw["metadata"]
    schema = int(meta.get("schema_version", 0))
    if schema != GSTIN_TYPES_SCHEMA_VERSION:
        raise ReferenceDataError(f"{path.name}: unsupported GSTIN types schema_version {schema}")
    test_only = bool(meta.get("test_only", False))
    if test_only and not allow_test_only:
        raise ReferenceDataError(f"{path.name} is a test-only dataset and cannot be used to check invoices")
    types = [_definition(row, test_only, i) for i, row in enumerate(raw["types"], start=1)]
    ids = [t.id for t in types]
    if len(ids) != len(set(ids)):
        raise ReferenceDataError(f"{path.name}: type ids must be unique")
    return GSTINTypeReference(
        version=meta["version"],
        source=meta["source"],
        legal_status=meta["legal_status"],
        types=tuple(types),
        test_only=test_only,
    )


EMPTY_GSTIN_TYPES = GSTINTypeReference(
    version="none", source="No special GSTIN types loaded.", legal_status="NOT LEGALLY AUTHORITATIVE."
)


@lru_cache
def get_gstin_types() -> GSTINTypeReference:
    return load_gstin_types(get_settings().reference_dir / "gstin_types.json")
