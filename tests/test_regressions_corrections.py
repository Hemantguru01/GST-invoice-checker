"""Regression tests: corrections, place-of-supply codes, value limits, audit trail, dashboard escaping."""

import re
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from app.api.dependencies import get_invoice_service
from app.core.config import PROJECT_ROOT
from app.core.exceptions import InvalidValueError
from app.main import app
from app.models.invoice import FieldSource, InvoiceData
from app.models.validation import CheckStatus, OverallStatus
from app.services.extraction_service import ExtractionService, enforce_value_limits
from app.services.storage import InvoiceRepository
from app.utils.sample_invoice import export_invoice, render_pdf, valid_intra_state
from frontend.api_client import GSTApiClient
from frontend.safe_text import md_safe, status_card_html
from tests.conftest import as_extraction, checks_by_id, intra_state_invoice

D = Decimal

# What the dashboard's corrections form sends: no supply indicators, state code or raw date.
FORM_FIELDS = (
    "supplier_name",
    "supplier_gstin",
    "recipient_name",
    "recipient_gstin",
    "invoice_number",
    "invoice_date",
    "place_of_supply",
    "discount",
    "taxable_value",
    "cgst",
    "sgst",
    "igst",
    "round_off",
    "total_invoice_value",
    "line_items",
)


def _form_payload(invoice: InvoiceData, **changes) -> InvoiceData:
    data = invoice.model_dump(mode="json")
    payload = {name: data[name] for name in FORM_FIELDS}
    payload.update(changes)
    return InvoiceData.model_validate(payload)


def _upload(service, sample):
    invoice_id, _, extraction = service.upload("invoice.pdf", render_pdf(sample))
    return invoice_id, extraction


@pytest.fixture
def service(make_service):
    return make_service()


@pytest.fixture
def client(service):
    app.dependency_overrides[get_invoice_service] = lambda: service
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


# --- 1. Corrections keep export / SEZ / LUT detection -------------------------------------------


def test_unchanged_corrections_keep_export_detection(service):
    invoice_id, extraction = _upload(service, export_invoice())
    before = service.validate(invoice_id)

    after = service.validate(invoice_id, _form_payload(extraction.invoice))

    assert before.overall_status is after.overall_status is OverallStatus.NEEDS_REVIEW
    assert after.extraction.invoice.supply_indicators == extraction.invoice.supply_indicators != []
    assert after.extraction.invoice.place_of_supply_code == "96"
    assert checks_by_id(after)["supply.type"].status is CheckStatus.MANUAL_REVIEW


def test_omitted_fields_are_kept_and_explicit_null_clears(service):
    invoice_id, extraction = _upload(service, valid_intra_state())

    report = service.validate(
        invoice_id, InvoiceData.model_validate({"supplier_name": "Renamed Ltd", "recipient_name": None})
    )

    merged = report.extraction.invoice
    assert merged.supplier_name == "Renamed Ltd"
    assert merged.recipient_name is None
    assert merged.total_invoice_value == extraction.invoice.total_invoice_value
    assert merged.line_items == extraction.invoice.line_items
    assert report.extraction.field_sources["supplier_name"] is FieldSource.USER
    assert "recipient_name" not in report.extraction.field_sources


def test_changed_place_of_supply_replaces_an_echoed_old_code(service):
    invoice_id, extraction = _upload(service, valid_intra_state())
    payload = extraction.invoice.model_dump(mode="json")
    payload["place_of_supply"] = "Gujarat"  # the old code "29" is sent back with it

    report = service.validate(invoice_id, InvoiceData.model_validate(payload))

    assert report.extraction.invoice.place_of_supply_code == "24"


def test_state_code_chosen_by_the_user_survives_later_corrections(service):
    invoice_id, _ = _upload(service, valid_intra_state())
    service.validate(invoice_id, InvoiceData(place_of_supply="Atlantis", place_of_supply_code="24"))

    report = service.validate(invoice_id, InvoiceData(supplier_name="Renamed Ltd"))

    assert report.extraction.invoice.place_of_supply_code == "24"


def test_export_wording_typed_as_a_correction_is_detected(service):
    invoice_id, extraction = _upload(service, valid_intra_state())

    report = service.validate(invoice_id, _form_payload(extraction.invoice, place_of_supply="Outside India"))

    assert report.extraction.invoice.place_of_supply_code == "96"


def test_printed_invoice_number_survives_corrections(service):
    sample = valid_intra_state()
    sample.invoice_number = "STS / 25-26 / 0142"
    invoice_id, extraction = _upload(service, sample)
    assert extraction.invoice.invoice_number_raw == "STS / 25-26 / 0142"

    report = service.validate(invoice_id, _form_payload(extraction.invoice, supplier_name="Renamed Ltd"))

    assert report.extraction.invoice.invoice_number_raw == "STS / 25-26 / 0142"


# --- 2. State code from the place of supply ------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Unit 12, Pune, Maharashtra", "27"),
        ("Plot 29, Sector 18, Gurugram, Haryana", "06"),
        ("12-Cross Road, Pune, Maharashtra", "27"),
        ("29-Karnataka", "29"),
        ("29 - Karnataka", "29"),
        ("Karnataka (29)", "29"),
        ("Maharashtra, State Code: 27", "27"),
        ("29", "29"),
        ("29-KA", "29"),
        ("Goalpara, Assam", "18"),
        ("Andhra Pradesh", "37"),
        ("Unit 12, Pune", None),  # a house number is not a state code
        ("27-Karnataka", None),  # code and name disagree
        ("Delhi and Haryana", None),  # two states
        ("Atlantis", None),
    ],
)
def test_state_code_extraction(state_codes, text, expected):
    assert state_codes.code_for_name(text) == expected


# --- 3. Value limits -----------------------------------------------------------------------------


def _line(**values):
    return [{"description": "x", "hsn_sac": "8471", "taxable_value": "100", **values}]


@pytest.mark.parametrize(
    "changes",
    [
        {"total_invoice_value": "1e30"},
        {"total_invoice_value": "1e1000000000"},
        {"taxable_value": "-1"},
        {"cgst": "0.0000001"},
        {"round_off": "-1e20"},
        {"line_items": _line(gst_rate="-18")},
        {"line_items": _line(gst_rate="101")},
        {"line_items": _line(quantity="-2")},
        {"line_items": _line(quantity="1e12")},
        {"line_items": _line(unit_price="1e30")},
    ],
)
def test_api_rejects_out_of_range_corrections(client, service, changes):
    invoice_id, _ = _upload(service, valid_intra_state())

    response = client.post(f"/invoices/{invoice_id}/validate", json={"invoice": changes})

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_value"
    assert client.get(f"/invoices/{invoice_id}/report").status_code == 404  # nothing was saved
    assert service.repository.corrections(invoice_id) == []


@pytest.mark.parametrize("value", ["NaN", "Infinity", "abc"])
def test_api_rejects_non_numbers(client, service, value):
    invoice_id, _ = _upload(service, valid_intra_state())
    response = client.post(f"/invoices/{invoice_id}/validate", json={"invoice": {"cgst": value}})
    assert response.status_code == 422


def test_boundary_values_are_accepted(service):
    invoice_id, _ = _upload(service, valid_intra_state())
    service.validate(
        invoice_id,
        InvoiceData.model_validate(
            {"round_off": "-0.40", "total_invoice_value": "1000000000000", "line_items": _line(gst_rate="0")}
        ),
    )


def test_service_rejects_out_of_range_values_without_the_api(service):
    invoice_id, _ = _upload(service, valid_intra_state())
    with pytest.raises(InvalidValueError, match="total_invoice_value"):
        service.validate(invoice_id, InvoiceData(total_invoice_value=D("1e30")))


def test_out_of_range_extracted_values_are_dropped_and_flagged(service):
    sample = valid_intra_state()
    sample.lines[0].qty = "-2"
    sample.summary[-1] = ("Total Invoice Value", "9" * 30)
    invoice_id, extraction = _upload(service, sample)

    assert extraction.invoice.total_invoice_value is None
    assert extraction.invoice.line_items[0].quantity is None
    assert extraction.rejected_values == ["line_items[1].quantity", "total_invoice_value"]

    report = service.validate(invoice_id)
    assert checks_by_id(report)["fields.rejected_values"].status is CheckStatus.MANUAL_REVIEW


def test_values_stored_before_the_limits_do_not_crash_validation(service):
    invoice_id, extraction = _upload(service, valid_intra_state())
    extraction.invoice.total_invoice_value = D("1e30")
    with service.repository._connect() as conn:
        conn.execute("UPDATE invoices SET extraction_json=? WHERE id=?", (extraction.model_dump_json(), invoice_id))

    report = service.validate(invoice_id)

    assert report.extraction.invoice.total_invoice_value is None
    assert report.overall_status is OverallStatus.INVALID


def test_rejection_note_clears_once_a_value_is_supplied(service):
    sample = valid_intra_state()
    sample.lines[0].qty = "-2"
    invoice_id, extraction = _upload(service, sample)
    items = extraction.invoice.model_dump(mode="json")["line_items"]
    items[0]["quantity"] = "2"

    report = service.validate(invoice_id, InvoiceData.model_validate({"line_items": items}))

    assert report.extraction.rejected_values == []
    assert "fields.rejected_values" not in checks_by_id(report)


def test_negative_discount_is_read_as_a_discount():
    extraction = as_extraction(intra_state_invoice(discount=D("-500")))
    result = enforce_value_limits(extraction)
    assert result.invoice.discount == D("500")
    assert result.rejected_values == []


# --- 4. Dashboard never renders untrusted markup --------------------------------------------------

ATTACK = '<img src=x onerror="alert(1)"> ![p](https://attacker.example/p.png) <script>x()</script>'


def test_status_card_escapes_html():
    card = status_card_html("VALID", "ok", ATTACK, "#000", "#fff")
    assert "<img" not in card and "<script" not in card
    assert "&lt;img" in card


def test_md_safe_neutralises_markdown_and_html():
    safe = md_safe(ATTACK + "\n\n[link](javascript:alert(1))")
    assert not re.search(r"(?<!\\)[\[\]<>!]", safe)  # every markup character is backslash-escaped
    assert "\n" not in safe
    assert "\\<script\\>" in safe


def test_dashboard_renders_llm_explanation_as_text(monkeypatch, service):
    invoice_id, extraction = _upload(service, valid_intra_state())
    report = service.validate(invoice_id).model_dump(mode="json")
    report["overall_explanation"] = ATTACK
    report["assumptions"] = [ATTACK]
    monkeypatch.setattr(GSTApiClient, "health", lambda self: {})
    monkeypatch.setattr(GSTApiClient, "history", lambda self, limit=50: [])
    monkeypatch.setattr(GSTApiClient, "report_text", lambda self, *a: "")

    at = AppTest.from_file(str(PROJECT_ROOT / "frontend" / "streamlit_app.py"), default_timeout=60)
    at.session_state["invoice_id"] = invoice_id
    at.session_state["extraction"] = extraction.model_dump(mode="json")
    at.session_state["report"] = report
    at.session_state["content"] = render_pdf(valid_intra_state())
    at.session_state["name"] = "invoice.pdf"
    at.run()

    assert not at.exception
    banner = next(h.proto.body for h in at.get("html") if "status-card" in h.proto.body)
    assert "&lt;img" in banner and "<img" not in banner
    rendered = [m.value for m in at.markdown]
    assert not any("![p](" in text or "<script>" in text for text in rendered)


# --- 5. Original extraction and audit trail -------------------------------------------------------


def test_original_is_preserved_and_each_correction_is_logged(client, service):
    invoice_id, extraction = _upload(service, valid_intra_state())

    client.post(f"/invoices/{invoice_id}/validate", json={"invoice": {"supplier_name": "First"}})
    client.post(f"/invoices/{invoice_id}/validate", json={"invoice": {"supplier_name": "Second"}})

    record = client.get(f"/invoices/{invoice_id}").json()
    assert record["extraction"]["invoice"]["supplier_name"] == "Second"
    assert record["original_extraction"]["invoice"]["supplier_name"] == extraction.invoice.supplier_name
    assert [c["changes"] for c in record["corrections"]] == [
        [{"field": "supplier_name", "old": extraction.invoice.supplier_name, "new": "First"}],
        [{"field": "supplier_name", "old": "First", "new": "Second"}],
    ]
    assert all(c["corrected_at"] for c in record["corrections"])


def test_revalidating_without_changes_logs_nothing_and_keeps_corrections(service):
    invoice_id, extraction = _upload(service, valid_intra_state())
    service.validate(invoice_id, _form_payload(extraction.invoice))  # same values
    assert service.repository.corrections(invoice_id) == []

    service.validate(invoice_id, InvoiceData(supplier_name="Fixed"))
    service.validate(invoice_id)

    assert service.get(invoice_id).extraction.invoice.supplier_name == "Fixed"
    assert len(service.repository.corrections(invoice_id)) == 1


def test_delete_removes_the_audit_trail(service):
    invoice_id, _ = _upload(service, valid_intra_state())
    service.validate(invoice_id, InvoiceData(supplier_name="Fixed"))

    service.delete(invoice_id)

    assert service.repository.corrections(invoice_id) == []


def test_migration_backfills_only_never_validated_rows(tmp_path: Path):
    db = tmp_path / "old.db"
    stored = as_extraction(intra_state_invoice()).model_dump_json()
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE invoices (id TEXT PRIMARY KEY, original_filename TEXT NOT NULL, "
        "content_type TEXT NOT NULL, kind TEXT NOT NULL, size_bytes INTEGER NOT NULL, "
        "stored_path TEXT NOT NULL, uploaded_at TEXT NOT NULL, extraction_status TEXT, "
        "extraction_json TEXT, overall_status TEXT, report_json TEXT, validated_at TEXT)"
    )
    for invoice_id, validated_at in (("new", None), ("validated", "2026-01-02T00:00:00+00:00")):
        conn.execute(
            "INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                invoice_id,
                "a.pdf",
                "application/pdf",
                "pdf",
                1,
                "a",
                "2026-01-01T00:00:00+00:00",
                "success",
                stored,
                None,
                None,
                validated_at,
            ),
        )
    conn.commit()
    conn.close()

    repository = InvoiceRepository(db)

    assert repository.get("new").original_extraction is not None
    assert repository.get("validated").original_extraction is None  # may already have been corrected


# --- 6. AI-filled fields follow the export rule ---------------------------------------------------


class _PlaceOfSupplyLLM:
    model = "fake"

    def complete_json(self, system, user, schema):
        return {"place_of_supply": "Outside India"}


def test_llm_filled_place_of_supply_uses_the_export_rule(state_codes):
    sample = valid_intra_state()
    sample.place_of_supply = None
    sample.note = "Goods to be delivered Outside India."

    result = ExtractionService(None, _PlaceOfSupplyLLM(), state_codes).extract(render_pdf(sample), "pdf")

    assert result.field_sources["place_of_supply"] is FieldSource.LLM_GROUNDED
    assert result.invoice.place_of_supply_code == "96"
