"""Loads the versioned reference datasets from data/reference."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.config import get_settings

# GST came into force on 1 July 2017; the reference data cannot describe rates before it.
GST_START = date(2017, 7, 1)
CURRENT_SCHEMA_VERSION = 3
_CODE_RE = re.compile(r"^\d{4}(\d{2}){0,2}$")


class ReferenceDataError(ValueError):
    """The reference dataset is malformed or inconsistent; it is not loaded rather than half-trusted."""


class VerificationStatus(str, Enum):
    VERIFIED = "verified"  # checked against the cited official notification
    CONDITIONAL = "conditional"  # checked, but the rate depends on conditions the tool cannot see
    UNVERIFIED = "unverified"  # not checked against an official notification


class ResolutionStatus(str, Enum):
    FOUND = "found"
    NOT_IN_DATASET = "not_in_dataset"
    NO_PERIOD_FOR_DATE = "no_period_for_date"  # the code is known, but no rate period covers the date
    DATE_UNKNOWN = "date_unknown"  # no invoice date, and the rate changed over time
    NEAR_RATE_CHANGE = "near_rate_change"  # the invoice date is close to a change of rate


@dataclass(frozen=True)
class HSNEntry:
    """One rate period of one code. A code with a rate history has several entries."""

    code: str
    type: str
    description: str
    gst_rate: Decimal
    status: VerificationStatus = VerificationStatus.UNVERIFIED
    notes: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None  # inclusive; None = still in force
    source: str | None = None
    notification_ref: str | None = None  # null until verified against the official notification
    source_url: str | None = None
    verified_by: str | None = None
    verified_on: date | None = None

    @property
    def confidence(self) -> str:
        """Kept for callers written against schema v2 ("high" / "low")."""
        return "high" if self.status is VerificationStatus.VERIFIED else "low"

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED

    def covers(self, on: date) -> bool:
        start = self.effective_from or GST_START
        return start <= on and (self.effective_to is None or on <= self.effective_to)


@dataclass(frozen=True)
class RateResolution:
    """What the reference data says about a code on a date. `entry` is the period that applies
    (FOUND, NEAR_RATE_CHANGE) or the closest one, for display only (the other statuses)."""

    status: ResolutionStatus
    code: str | None = None
    entry: HSNEntry | None = None
    periods: tuple[HSNEntry, ...] = ()
    neighbour: HSNEntry | None = None  # the period on the other side of a nearby rate change

    @property
    def usable(self) -> bool:
        return self.status is ResolutionStatus.FOUND and self.entry is not None


@dataclass(frozen=True)
class HSNReference:
    version: str
    effective_from: date
    source: str
    legal_status: str
    entries: dict[str, HSNEntry]  # latest period of each code (schema v2 view)
    periods: dict[str, tuple[HSNEntry, ...]] = field(default_factory=dict)  # every period, oldest first
    schema_version: int = CURRENT_SCHEMA_VERSION
    test_only: bool = False

    def _history(self) -> dict[str, tuple[HSNEntry, ...]]:
        return self.periods or {code: (entry,) for code, entry in self.entries.items()}

    def matched_code(self, code: str) -> str | None:
        """Longest-prefix match (at least 4 digits) so an 8-digit code finds its 4/6-digit heading.
        There is no fallback to a shorter heading when the longest match has no period for a date."""
        code = code.strip()
        history = self._history()
        for length in range(len(code), 3, -1):
            if code[:length] in history:
                return code[:length]
        return None

    def lookup(self, code: str) -> HSNEntry | None:
        """Latest period of the matching code, ignoring dates (schema v2 behaviour)."""
        matched = self.matched_code(code)
        return self._history()[matched][-1] if matched else None

    def resolve(self, code: str, on_date: date | None, review_days: int = 30) -> RateResolution:
        matched = self.matched_code(code)
        if matched is None:
            return RateResolution(ResolutionStatus.NOT_IN_DATASET)
        periods = self._history()[matched]
        latest = periods[-1]
        if on_date is None:
            if len({p.gst_rate for p in periods}) == 1:
                return RateResolution(ResolutionStatus.FOUND, matched, latest, periods)
            return RateResolution(ResolutionStatus.DATE_UNKNOWN, matched, latest, periods)

        index = next((i for i, p in enumerate(periods) if p.covers(on_date)), None)
        if index is None:
            later = [p for p in periods if (p.effective_from or GST_START) > on_date]
            return RateResolution(ResolutionStatus.NO_PERIOD_FOR_DATE, matched, later[0] if later else latest, periods)

        entry = periods[index]
        window = timedelta(days=max(review_days, 0))
        if review_days > 0:
            if index > 0:
                before = periods[index - 1]
                start = entry.effective_from or GST_START
                if before.gst_rate != entry.gst_rate and on_date - start < window:
                    return RateResolution(ResolutionStatus.NEAR_RATE_CHANGE, matched, entry, periods, before)
            if index + 1 < len(periods):
                after = periods[index + 1]
                start = after.effective_from or GST_START
                if after.gst_rate != entry.gst_rate and start - on_date <= window:
                    return RateResolution(ResolutionStatus.NEAR_RATE_CHANGE, matched, entry, periods, after)
        return RateResolution(ResolutionStatus.FOUND, matched, entry, periods)


@dataclass(frozen=True)
class StateCodes:
    version: str
    codes: dict[str, str]

    def name(self, code: str) -> str | None:
        return self.codes.get(code)

    def code_for_name(self, text: str) -> str | None:
        """Find a state code from free text such as '29-Karnataka' or 'Karnataka (29)'.

        A two-digit number counts as a state code only where it is written as one: next to the state
        name, after the word 'code', or (when no state is named) alone, in brackets or before a dash.
        House, unit and road numbers are ignored. Returns None when the text is ambiguous.
        """
        cleaned = text.strip().lower()
        named: set[str] = set()
        attached: set[str] = set()  # codes written as part of a state name
        remaining = cleaned
        # Longest name first, so a name contained in a longer one is not counted twice.
        for code, name in sorted(self.codes.items(), key=lambda kv: -len(kv[1])):
            if "(old)" in name.lower():
                continue
            pattern = re.compile(rf"(?<![a-z]){re.escape(name.lower())}(?![a-z])")
            while match := pattern.search(remaining):
                named.add(code)
                before = re.search(r"(?<!\d)(\d{2})\s*[-–—:/]?\s*\(?\s*$", remaining[: match.start()])
                after = re.match(r"\s*(?:[-–—:/]\s*|\(\s*)(\d{2})(?!\d)", remaining[match.end() :])
                attached.update(m.group(1) for m in (before, after) if m)
                remaining = remaining[: match.start()] + "#" + remaining[match.end() :]
        attached.update(re.findall(r"\bcode\s*[:\-]?\s*(\d{2})(?!\d)", cleaned))
        attached &= self.codes.keys()

        if named:
            # A code that contradicts the name, or two different states, needs a person to decide.
            if len(named) != 1 or attached - named:
                return None
            return next(iter(named))
        standalone = re.findall(
            r"^(\d{2})$|^(\d{2})\s*[-–—:/]\s*(?=[a-z]{2}|$)|\(\s*(\d{2})\s*\)|^(\d{2})\s+[a-z]{2}$", cleaned
        )
        attached.update(c for groups in standalone for c in groups if c in self.codes)
        return next(iter(attached)) if len(attached) == 1 else None


def _date(value: Any, what: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ReferenceDataError(f"{what}: '{value}' is not an ISO date") from exc


def _rate(value: Any, what: str) -> Decimal:
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ReferenceDataError(f"{what}: gst_rate '{value}' is not a number") from exc
    if not rate.is_finite() or not Decimal(0) <= rate <= Decimal(100):
        raise ReferenceDataError(f"{what}: gst_rate {value} is outside 0-100")
    return rate


def _status(row: dict[str, Any], schema: int, what: str) -> VerificationStatus:
    if schema >= 3:
        try:
            return VerificationStatus(row.get("verification_status"))
        except ValueError as exc:
            raise ReferenceDataError(
                f"{what}: verification_status must be one of {[s.value for s in VerificationStatus]}"
            ) from exc
    # Schema v2 had no verification status. Only an entry linked to a notification counts as checked.
    if not row.get("notification_ref"):
        return VerificationStatus.UNVERIFIED
    return VerificationStatus.VERIFIED if row.get("confidence") == "high" else VerificationStatus.CONDITIONAL


def _entry(row: dict[str, Any], meta: dict[str, Any], schema: int, test_only: bool, index: int) -> HSNEntry:
    code = str(row.get("code", "")).strip()
    what = f"entry {index} ({code or 'no code'})"
    if not _CODE_RE.match(code):
        raise ReferenceDataError(f"{what}: code must have 4, 6 or 8 digits")
    start = _date(row.get("effective_from") or (meta.get("effective_from") if schema < 3 else None), what)
    if start is None:
        raise ReferenceDataError(f"{what}: effective_from is required")
    end = _date(row.get("effective_to"), what)
    if start < GST_START:
        raise ReferenceDataError(f"{what}: effective_from {start} is before GST began on {GST_START}")
    if end is not None and end < start:
        raise ReferenceDataError(f"{what}: effective_to {end} is before effective_from {start}")
    status = _status(row, schema, what)
    entry = HSNEntry(
        code=code,
        type=row.get("type") or ("SAC" if code.startswith("99") else "HSN"),
        description=row.get("description") or "",
        gst_rate=_rate(row.get("gst_rate"), what),
        status=status,
        notes=row.get("notes"),
        effective_from=start,
        effective_to=end,
        source=row.get("source"),
        notification_ref=row.get("notification_ref"),
        source_url=row.get("source_url"),
        verified_by=row.get("verified_by"),
        verified_on=_date(row.get("verified_on"), what),
    )
    if schema >= 3 and not entry.source:
        raise ReferenceDataError(f"{what}: source is required")
    if schema >= 3 and status is not VerificationStatus.UNVERIFIED and not test_only:
        # A rate is only treated as checked when the official notification it was checked against is named.
        # (Schema v2 had no such fields; there notification_ref alone marked an entry as checked.)
        if not entry.notification_ref or entry.verified_on is None:
            raise ReferenceDataError(f"{what}: a {status.value} entry needs notification_ref and verified_on")
        if not (entry.source_url or "").startswith("https://"):
            raise ReferenceDataError(f"{what}: a {status.value} entry needs an https source_url")
    return entry


def load_hsn_reference(path: Path, *, allow_test_only: bool = False) -> HSNReference:
    """Loads schema v3 (rate periods with a verification status) or the older v2 file.

    Raises ReferenceDataError for overlapping periods, dates before 1 July 2017, or entries marked as
    verified without the notification they were verified against."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    meta = raw["metadata"]
    schema = int(meta.get("schema_version", 2))
    if schema > CURRENT_SCHEMA_VERSION:
        raise ReferenceDataError(f"{path.name}: schema_version {schema} is newer than this program supports")
    test_only = bool(meta.get("test_only", False))
    if test_only and not allow_test_only:
        raise ReferenceDataError(f"{path.name} is a test-only dataset and cannot be used to check invoices")

    grouped: dict[str, list[HSNEntry]] = {}
    for index, row in enumerate(raw["entries"], start=1):
        entry = _entry(row, meta, schema, test_only, index)
        grouped.setdefault(entry.code, []).append(entry)

    periods: dict[str, tuple[HSNEntry, ...]] = {}
    for code, rows in grouped.items():
        rows.sort(key=lambda e: e.effective_from or GST_START)
        for earlier, later in zip(rows, rows[1:], strict=False):
            later_start = later.effective_from or GST_START
            if earlier.effective_to is None or earlier.effective_to >= later_start:
                raise ReferenceDataError(
                    f"code {code}: the period from {earlier.effective_from} overlaps the one from {later_start}"
                )
        periods[code] = tuple(rows)

    return HSNReference(
        version=meta["version"],
        effective_from=date.fromisoformat(meta["effective_from"]),
        source=meta["source"],
        legal_status=meta["legal_status"],
        entries={code: rows[-1] for code, rows in periods.items()},
        periods=periods,
        schema_version=schema,
        test_only=test_only,
    )


def load_state_codes(path: Path) -> StateCodes:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return StateCodes(version=raw["metadata"]["version"], codes=raw["codes"])


@lru_cache
def get_hsn_reference() -> HSNReference:
    return load_hsn_reference(get_settings().reference_dir / "hsn_sac_rates.json")


@lru_cache
def get_state_codes() -> StateCodes:
    return load_state_codes(get_settings().reference_dir / "state_codes.json")
