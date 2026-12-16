"""Request/response schemas for the HTTP API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.core.exceptions import InvalidValueError
from app.models.invoice import ExtractionResult, InvoiceData
from app.models.validation import OverallStatus, ValidationSummary

# Size limits for corrections sent by a client, far above any real invoice. They are checked on the raw
# JSON, before any field is parsed or normalised.
MAX_LINE_ITEMS = 1000
MAX_SUPPLY_INDICATORS = 50
MAX_TEXT_LENGTH = 1000  # names, descriptions, addresses
MAX_VALUE_LENGTH = 100  # everything else: identifiers, dates, amounts
_TEXT_FIELDS = {"supplier_name", "recipient_name", "place_of_supply", "description", "supply_indicators"}


def oversized_fields(invoice: dict[str, Any]) -> list[str]:
    """Names (never values) of fields that are longer, or lists with more entries, than allowed."""
    problems: list[str] = []

    def check(path: str, name: str, value: object) -> None:
        if isinstance(value, str) and len(value) > (MAX_TEXT_LENGTH if name in _TEXT_FIELDS else MAX_VALUE_LENGTH):
            problems.append(path)

    for name, value in invoice.items():
        if name == "line_items" and isinstance(value, list):
            if len(value) > MAX_LINE_ITEMS:
                return [f"line_items (at most {MAX_LINE_ITEMS} lines)"]
            for index, item in enumerate(value, start=1):
                if isinstance(item, dict):
                    for key, cell in item.items():
                        check(f"line_items[{index}].{key}", key, cell)
        elif name == "supply_indicators" and isinstance(value, list):
            if len(value) > MAX_SUPPLY_INDICATORS:
                problems.append(f"supply_indicators (at most {MAX_SUPPLY_INDICATORS} entries)")
            else:
                for entry in value:
                    check(name, name, entry)
        else:
            check(name, name, value)
    return problems


class HealthResponse(BaseModel):
    status: str
    app: str
    version: str
    ocr_engine: str | None
    llm_configured: bool
    llm_model: str | None
    reference_data_version: str
    # "ok" or "unavailable". Only this word is reported: never a path or a database error message.
    database: str = "ok"


class FieldChange(BaseModel):
    field: str
    old: Any = None
    new: Any = None


class CorrectionEntry(BaseModel):
    corrected_at: datetime
    changes: list[FieldChange]


class InvoiceRecord(BaseModel):
    invoice_id: str
    original_filename: str
    content_type: str
    size_bytes: int
    uploaded_at: datetime
    extraction: ExtractionResult | None = None
    overall_status: OverallStatus | None = None
    validated_at: datetime | None = None
    original_extraction: ExtractionResult | None = Field(
        default=None, description="The extraction as first read, before any correction; null if unknown"
    )
    corrections: list[CorrectionEntry] = Field(default_factory=list, description="Audit trail, oldest first")


class UploadResponse(BaseModel):
    invoice_id: str
    original_filename: str
    extraction: ExtractionResult


class ValidateRequest(BaseModel):
    invoice: InvoiceData | None = Field(
        default=None,
        description="Optional corrections. Fields that are sent replace the current values (null clears a "
        "field); fields that are left out are kept.",
    )
    use_llm: bool = Field(default=True, description="Use the LLM for explanations when configured")

    @field_validator("invoice", mode="before")
    @classmethod
    def _within_size_limits(cls, value: object) -> object:
        problems = oversized_fields(value) if isinstance(value, dict) else []
        if problems:
            # Not a ValueError, so it reaches the client with the field names (and no values).
            raise InvalidValueError(f"Too long or too many entries: {', '.join(problems[:10])}.")
        return value


class ValidateResponse(BaseModel):
    invoice_id: str
    overall_status: OverallStatus
    summary: ValidationSummary
    report_url: str


class HistoryItem(BaseModel):
    invoice_id: str
    original_filename: str
    uploaded_at: datetime
    extraction_status: str | None
    overall_status: OverallStatus | None
    validated_at: datetime | None


class ErrorResponse(BaseModel):
    error: str
    detail: str
