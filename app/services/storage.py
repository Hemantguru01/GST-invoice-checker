"""SQLite persistence for invoice records, extraction results and reports."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from app.models.invoice import ExtractionResult
from app.models.validation import ValidationReport

_SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY,
    original_filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    kind TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    stored_path TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    extraction_status TEXT,
    extraction_json TEXT,
    overall_status TEXT,
    report_json TEXT,
    validated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoices_uploaded ON invoices(uploaded_at DESC);
CREATE TABLE IF NOT EXISTS invoice_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id TEXT NOT NULL,
    corrected_at TEXT NOT NULL,
    changes_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corrections_invoice ON invoice_corrections(invoice_id, id);
"""
# Columns added after the first release; created on older databases at start-up.
_MIGRATIONS = {
    "supplier_gstin": "TEXT",
    "invoice_number_raw": "TEXT",
    "invoice_number_key": "TEXT",
    "financial_year": "TEXT",
    "original_extraction_json": "TEXT",  # written once at upload, never updated
}


@dataclass
class DuplicateCandidate:
    id: str
    original_filename: str
    uploaded_at: datetime
    invoice_number_raw: str | None
    financial_year: str | None


def financial_year(invoice_date: date | None) -> str | None:
    """Indian financial year (April-March), e.g. 2025-26."""
    if invoice_date is None:
        return None
    start = invoice_date.year if invoice_date.month >= 4 else invoice_date.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def _invoice_changes(before: ExtractionResult, after: ExtractionResult) -> list[dict]:
    """Field-by-field difference, comparing values (45000 equals 45000.00) and storing them as JSON."""
    computed = {"invoice_number_key"}
    old, new = before.invoice.model_dump(exclude=computed), after.invoice.model_dump(exclude=computed)
    old_json = before.invoice.model_dump(mode="json", exclude=computed)
    new_json = after.invoice.model_dump(mode="json", exclude=computed)
    return [{"field": name, "old": old_json[name], "new": new_json[name]} for name in old if old[name] != new[name]]


@dataclass
class StoredInvoice:
    id: str
    original_filename: str
    content_type: str
    kind: str
    size_bytes: int
    stored_path: str
    uploaded_at: datetime
    extraction: ExtractionResult | None
    overall_status: str | None
    report: ValidationReport | None
    validated_at: datetime | None
    extraction_status: str | None
    original_extraction: ExtractionResult | None = None


class InvoiceRepository:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(invoices)")}
            for column, kind in _MIGRATIONS.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE invoices ADD COLUMN {column} {kind}")
                    if column == "original_extraction_json":
                        # Older rows that were never validated cannot have been corrected. For the rest the
                        # original may already be overwritten, so it is left unknown rather than guessed.
                        conn.execute(
                            "UPDATE invoices SET original_extraction_json = extraction_json WHERE validated_at IS NULL"
                        )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_invoices_number ON invoices(supplier_gstin, invoice_number_key)"
            )

    def is_healthy(self) -> bool:
        """True if the database file can be opened, passes SQLite's integrity check and has its table.

        Never raises and never reports why it failed: the caller only needs a yes or no, and the
        reason (a path, a SQLite message) must not reach an API response.
        """
        try:
            with self._connect() as conn:
                row = conn.execute("PRAGMA quick_check").fetchone()
                if row is None or row[0] != "ok":
                    return False
                conn.execute("SELECT 1 FROM invoices LIMIT 1").fetchall()
            return True
        except (sqlite3.Error, OSError):
            return False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with self._lock:
                yield conn
                conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _identity(extraction: ExtractionResult) -> tuple[str | None, str | None, str | None, str | None]:
        inv = extraction.invoice
        return (inv.supplier_gstin, inv.invoice_number_raw, inv.invoice_number_key, financial_year(inv.invoice_date))

    def create(
        self,
        invoice_id: str,
        filename: str,
        content_type: str,
        kind: str,
        size: int,
        stored_path: Path,
        extraction: ExtractionResult,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO invoices (id, original_filename, content_type, kind, size_bytes, stored_path, "
                "uploaded_at, extraction_status, extraction_json, supplier_gstin, invoice_number_raw, "
                "invoice_number_key, financial_year, original_extraction_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    invoice_id,
                    filename,
                    content_type,
                    kind,
                    size,
                    str(stored_path),
                    datetime.now(UTC).isoformat(),
                    extraction.status.value,
                    extraction.model_dump_json(),
                    *self._identity(extraction),
                    extraction.model_dump_json(),
                ),
            )

    def save_report(self, invoice_id: str, report: ValidationReport, *, corrected: bool = False) -> None:
        """Store the latest report. The current extraction changes only for a correction, which is logged
        in the same transaction against the values it actually replaces."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE invoices SET overall_status=?, report_json=?, validated_at=? WHERE id=?",
                (report.overall_status.value, report.model_dump_json(), report.generated_at.isoformat(), invoice_id),
            )
            if not corrected:
                return
            row = conn.execute("SELECT extraction_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
            if row is None:
                return
            if row["extraction_json"]:
                changes = _invoice_changes(
                    ExtractionResult.model_validate_json(row["extraction_json"]), report.extraction
                )
                if changes:
                    conn.execute(
                        "INSERT INTO invoice_corrections (invoice_id, corrected_at, changes_json) VALUES (?,?,?)",
                        (invoice_id, report.generated_at.isoformat(), json.dumps(changes)),
                    )
            conn.execute(
                "UPDATE invoices SET extraction_json=?, supplier_gstin=?, invoice_number_raw=?, "
                "invoice_number_key=?, financial_year=? WHERE id=?",
                (report.extraction.model_dump_json(), *self._identity(report.extraction), invoice_id),
            )

    def corrections(self, invoice_id: str) -> list[dict]:
        """Audit trail, oldest first: [{"corrected_at": ..., "changes": [{field, old, new}]}]."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT corrected_at, changes_json FROM invoice_corrections WHERE invoice_id=? ORDER BY id",
                (invoice_id,),
            ).fetchall()
        return [{"corrected_at": r["corrected_at"], "changes": json.loads(r["changes_json"])} for r in rows]

    def find_same_invoice_number(
        self, invoice_id: str, supplier_gstin: str, number_key: str, fy: str | None
    ) -> list[DuplicateCandidate]:
        """Other invoices from the same supplier with the same comparison key. Invoices from a different
        financial year are excluded (numbering may restart each year); unknown years are kept."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, original_filename, uploaded_at, invoice_number_raw, financial_year FROM invoices "
                "WHERE supplier_gstin=? AND invoice_number_key=? AND id<>? ORDER BY uploaded_at",
                (supplier_gstin, number_key, invoice_id),
            ).fetchall()
        return [
            DuplicateCandidate(
                r["id"],
                r["original_filename"],
                datetime.fromisoformat(r["uploaded_at"]),
                r["invoice_number_raw"],
                r["financial_year"],
            )
            for r in rows
            if fy is None or r["financial_year"] is None or r["financial_year"] == fy
        ]

    def get(self, invoice_id: str) -> StoredInvoice | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return self._to_model(row) if row else None

    def delete(self, invoice_id: str) -> bool:
        with self._connect() as conn:
            conn.execute("DELETE FROM invoice_corrections WHERE invoice_id=?", (invoice_id,))
            cursor = conn.execute("DELETE FROM invoices WHERE id=?", (invoice_id,))
        return cursor.rowcount > 0

    def ids_uploaded_before(self, cutoff: datetime) -> list[tuple[str, str]]:
        """(id, stored_path) of invoices uploaded before `cutoff`."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, stored_path FROM invoices WHERE uploaded_at < ?", (cutoff.isoformat(),)
            ).fetchall()
        return [(r["id"], r["stored_path"]) for r in rows]

    def list(self, limit: int = 50) -> list[StoredInvoice]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM invoices ORDER BY uploaded_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._to_model(r, include_payload=False) for r in rows]

    @staticmethod
    def _to_model(row: sqlite3.Row, include_payload: bool = True) -> StoredInvoice:
        return StoredInvoice(
            id=row["id"],
            original_filename=row["original_filename"],
            content_type=row["content_type"],
            kind=row["kind"],
            size_bytes=row["size_bytes"],
            stored_path=row["stored_path"],
            uploaded_at=datetime.fromisoformat(row["uploaded_at"]),
            extraction=ExtractionResult.model_validate_json(row["extraction_json"])
            if include_payload and row["extraction_json"]
            else None,
            overall_status=row["overall_status"],
            report=ValidationReport.model_validate_json(row["report_json"])
            if include_payload and row["report_json"]
            else None,
            validated_at=datetime.fromisoformat(row["validated_at"]) if row["validated_at"] else None,
            extraction_status=row["extraction_status"],
            original_extraction=ExtractionResult.model_validate_json(row["original_extraction_json"])
            if include_payload and row["original_extraction_json"]
            else None,
        )
