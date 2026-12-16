"""Phase 3B: cess, reverse charge and TCS. All amounts are synthetic and only exercise the arithmetic;
no cess or TCS rate here is a real one."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.models.api import ValidateRequest
from app.models.invoice import ExtractionResult, ExtractionStatus, InvoiceData
from app.models.validation import CheckStatus, OverallStatus, Severity
from app.services.extraction_service import ExtractionService, enforce_value_limits
from app.services.invoice_parser import InvoiceParser, reverse_charge_statement
from app.services.ocr_service import TextLine
from app.services.report_service import to_html, to_markdown
from app.utils.sample_invoice import render_pdf, valid_intra_state
from tests.conftest import TODAY, as_extraction, checks_by_id, intra_state_invoice

D = Decimal
TOTAL_CHECKS = ("calc.invoice_total", "calc.invoice_total_expected")


def _sample(summary, note=""):
    sample = valid_intra_state()
    sample.summary = summary
    sample.note = note
    return sample


def _run_pdf(engine, sample):
    extraction = ExtractionService(None, None).extract(render_pdf(sample), "pdf")
    return extraction, engine.run(extraction, today=TODAY)


def _no_errors(result):
    return [c.check_id for c in result.checks if c.severity is Severity.ERROR]


TAXES = [("Taxable Value", "1,50,000.00"), ("CGST @ 9%", "13,500.00"), ("SGST @ 9%", "13,500.00")]


# --- the three confirmed false INVALID results ----------------------------------------------------------


def test_cess_line_no_longer_makes_a_correct_total_invalid(engine):
    extraction, result = _run_pdf(
        engine, _sample([*TAXES, ("Compensation Cess", "1,500.00"), ("Total Invoice Value", "1,78,500.00")])
    )
    assert extraction.invoice.cess == D("1500.00")
    checks = checks_by_id(result)
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.PASS, check_id
        assert "printed cess ₹1,500.00" in checks[check_id].message
    assert checks["calc.cess"].status is CheckStatus.MANUAL_REVIEW  # no verified cess schedule
    assert _no_errors(result) == []
    assert result.overall_status is OverallStatus.NEEDS_REVIEW


def test_reverse_charge_invoice_total_without_tax_is_not_invalid(engine):
    extraction, result = _run_pdf(
        engine, _sample([*TAXES, ("Total Invoice Value", "1,50,000.00")], "Tax payable on reverse charge: Yes")
    )
    assert extraction.invoice.reverse_charge is True
    checks = checks_by_id(result)
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.PASS, check_id
    assert checks["supply.reverse_charge"].status is CheckStatus.MANUAL_REVIEW
    assert checks["calc.cgst"].status is CheckStatus.PASS  # printed tax figures are still checked
    assert _no_errors(result) == []
    assert result.overall_status is OverallStatus.NEEDS_REVIEW


def test_tcs_line_no_longer_makes_a_correct_total_invalid(engine):
    extraction, result = _run_pdf(
        engine, _sample([*TAXES, ("TCS u/s 206C", "177.00"), ("Total Invoice Value", "1,77,177.00")])
    )
    assert extraction.invoice.tcs == D("177.00")
    assert extraction.invoice.tcs_label == "TCS u/s 206C"
    checks = checks_by_id(result)
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.PASS, check_id
    assert checks["calc.tcs"].status is CheckStatus.MANUAL_REVIEW
    assert "TCS u/s 206C" in checks["calc.tcs"].message
    assert _no_errors(result) == []


# --- the checks are not weakened ---------------------------------------------------------------------


def test_cess_printed_but_missing_from_the_total_still_fails(engine):
    _, result = _run_pdf(
        engine, _sample([*TAXES, ("Compensation Cess", "1,500.00"), ("Total Invoice Value", "1,77,000.00")])
    )
    checks = checks_by_id(result)
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.FAIL, check_id
    assert result.overall_status is OverallStatus.INVALID


def test_wrong_total_on_a_normal_invoice_still_fails(engine):
    invoice = intra_state_invoice(total_invoice_value=D("150000"))  # tax left out without reverse charge
    checks = checks_by_id(engine.run(as_extraction(invoice), today=TODAY))
    assert checks["calc.invoice_total"].status is CheckStatus.FAIL
    assert "supply.reverse_charge" not in checks


# --- decision 5: reverse charge with tax added to the total is never an automatic failure ----------------


def test_reverse_charge_with_tax_added_to_total_is_a_warning(engine):
    invoice = intra_state_invoice(reverse_charge=True)  # total 1,77,000 includes the 27,000 GST
    result = engine.run(as_extraction(invoice), today=TODAY)
    checks = checks_by_id(result)
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.WARNING, check_id
        assert "includes the GST" in checks[check_id].message
    assert _no_errors(result) == []
    assert result.overall_status is OverallStatus.NEEDS_REVIEW


def test_reverse_charge_without_printed_tax_needs_no_tax_amounts(engine):
    invoice = intra_state_invoice(reverse_charge=True, cgst=None, sgst=None, total_invoice_value=D("150000"))
    result = engine.run(as_extraction(invoice), today=TODAY)
    checks = checks_by_id(result)
    assert not [c for c in result.checks if c.status is CheckStatus.MISSING and c.check_id.startswith("calc.")]
    assert "calc.total_tax" not in checks and "calc.tax_type" not in checks
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.PASS, check_id
    assert _no_errors(result) == []


def test_reverse_charge_with_wrong_printed_tax_is_still_caught(engine):
    invoice = intra_state_invoice(reverse_charge=True, cgst=D("9000"), sgst=D("9000"), total_invoice_value=D("150000"))
    checks = checks_by_id(engine.run(as_extraction(invoice), today=TODAY))
    assert checks["calc.cgst"].status is CheckStatus.FAIL
    assert checks["calc.invoice_total"].status is CheckStatus.PASS


def test_reverse_charge_total_matching_neither_reading_fails(engine):
    invoice = intra_state_invoice(reverse_charge=True, total_invoice_value=D("160000"))
    checks = checks_by_id(engine.run(as_extraction(invoice), today=TODAY))
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.FAIL, check_id
        assert "matches neither" in checks[check_id].message


def test_reverse_charge_total_with_cess_but_no_gst_needs_review(engine):
    invoice = intra_state_invoice(reverse_charge=True, cess=D("1500"), total_invoice_value=D("151500"))
    checks = checks_by_id(engine.run(as_extraction(invoice), today=TODAY))
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.MANUAL_REVIEW, check_id


def test_reverse_charge_with_tax_and_cess_added_is_a_warning(engine):
    invoice = intra_state_invoice(reverse_charge=True, cess=D("1500"), total_invoice_value=D("178500"))
    checks = checks_by_id(engine.run(as_extraction(invoice), today=TODAY))
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.WARNING, check_id


def test_reverse_charge_tcs_and_round_off_are_part_of_the_total(engine):
    invoice = intra_state_invoice(
        reverse_charge=True, tcs=D("150"), round_off=D("0.40"), total_invoice_value=D("150150.40")
    )
    checks = checks_by_id(engine.run(as_extraction(invoice), today=TODAY))
    for check_id in TOTAL_CHECKS:
        assert checks[check_id].status is CheckStatus.PASS, check_id


def test_reverse_charge_stated_as_no_changes_nothing(engine):
    plain = engine.run(as_extraction(intra_state_invoice()), today=TODAY)
    stated_no = engine.run(as_extraction(intra_state_invoice(reverse_charge=False)), today=TODAY)
    assert [(c.check_id, c.status) for c in plain.checks] == [(c.check_id, c.status) for c in stated_no.checks]


# --- parsing ---------------------------------------------------------------------------------------


def _parse(state_codes, *texts):
    return InvoiceParser(state_codes).parse([TextLine(t, 1.0) for t in texts])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Whether tax is payable on reverse charge: Yes", True),
        ("Tax payable under Reverse Charge - No", False),
        ("Reverse Charge (Y/N): N", False),
        ("Reverse Charge (Y/N) : Y", True),
        ("Reverse charge applicable: Yes", True),
        ("RCM: Not Applicable", False),
        ("Reverse Charge Mechanism - Applicable", True),
        ("Reverse charge: N/A", False),
        ("Reverse charge provisions may apply to some services", None),  # no stated answer
        ("Reverse Charge", None),
        ("Reverse charge: Nothing to declare", None),
    ],
)
def test_reverse_charge_statement_needs_an_explicit_answer(text, expected):
    assert reverse_charge_statement([text]) == (expected, False)


def test_conflicting_reverse_charge_statements_are_left_for_a_person(state_codes):
    result = _parse(state_codes, "Reverse Charge: Yes", "Taxable Value 1,000.00", "Reverse charge: No")
    assert result.invoice.reverse_charge is None
    assert "reverse_charge" in result.uncertain_fields
    assert any("reverse charge applies and that it does not" in w for w in result.warnings)


def test_invoice_number_is_not_extended_into_a_reverse_charge_label(state_codes):
    result = _parse(state_codes, "Invoice No: INV-77 Reverse Charge: No")
    assert result.invoice.invoice_number == "INV-77"
    assert result.invoice.reverse_charge is False


@pytest.mark.parametrize(
    "line",
    [
        "Processing charges 500.00",
        "Access fee 250.00",
        "Excess paid 100.00",
        "Total Invoice Value (incl. Cess) 1,78,500.00",
        "Taxable value excl cess 1,50,000.00",
        "Cess @ 12%",
        "Total Cess 1,500.00",
    ],
)
def test_words_containing_cess_are_not_read_as_cess(state_codes, line):
    assert _parse(state_codes, line).invoice.cess is None


def test_several_cess_rows_are_added_together(state_codes):
    result = _parse(state_codes, "Taxable Value 1,000.00", "Comp. Cess @ 12% 60.00", "Compensation Cess 40.00")
    assert result.invoice.cess == D("100.00")
    assert any("Cess is printed in 2 rows" in w for w in result.warnings)


@pytest.mark.parametrize(
    ("line", "amount", "label"),
    [
        ("TCS u/s 206C(1H) 150.00", D("150.00"), "TCS u/s 206C(1H)"),
        ("Tax collected at source : ₹ 75.50", D("75.50"), "Tax collected at source"),
        ("TCS @ 0.1%", None, None),
        ("Stocks and other items 500.00", None, None),
        ("TCS rate 0.1% 150.00", None, None),
    ],
)
def test_tcs_amount_and_label(state_codes, line, amount, label):
    invoice = _parse(state_codes, line).invoice
    assert invoice.tcs == amount
    assert invoice.tcs_label == label


# --- storage, API and report compatibility -----------------------------------------------------------


def test_invoices_stored_before_these_fields_still_load():
    old = intra_state_invoice().model_dump(mode="json")
    for name in ("cess", "tcs", "tcs_label", "reverse_charge"):
        old.pop(name)
    restored = InvoiceData.model_validate(old)
    assert restored.cess is None and restored.tcs is None and restored.reverse_charge is None


def test_negative_cess_and_tcs_are_rejected_like_other_amounts():
    invoice = intra_state_invoice(cess=D("-5"), tcs=D("1e13"))
    extraction = enforce_value_limits(
        ExtractionResult(invoice=invoice, status=ExtractionStatus.SUCCESS, method="manual")
    )
    assert extraction.invoice.cess is None and extraction.invoice.tcs is None
    assert set(extraction.rejected_values) == {"cess", "tcs"}


def test_reverse_charge_can_be_corrected_through_the_api_model():
    request = ValidateRequest.model_validate({"invoice": {"reverse_charge": True, "cess": "10.00"}})
    assert request.invoice.reverse_charge is True
    assert {"reverse_charge", "cess"} <= request.invoice.model_fields_set


def test_corrected_reverse_charge_changes_the_result(make_service):
    service = make_service()
    pdf = render_pdf(_sample([*TAXES, ("Total Invoice Value", "1,50,000.00")]))
    invoice_id, _, _ = service.upload("rcm.pdf", pdf)
    assert service.validate(invoice_id).overall_status is OverallStatus.INVALID
    corrected = InvoiceData.model_validate({"reverse_charge": True})
    report = service.validate(invoice_id, corrected=corrected)
    assert report.overall_status is OverallStatus.NEEDS_REVIEW
    assert service.get(invoice_id).extraction.invoice.reverse_charge is True
    changes = [c for entry in service.repository.corrections(invoice_id) for c in entry["changes"]]
    assert {"field": "reverse_charge", "old": None, "new": True} in changes


def test_reports_show_cess_tcs_and_reverse_charge(engine, hsn_ref):
    from app.agent.invoice_agent import InvoiceCheckerAgent

    invoice = intra_state_invoice(reverse_charge=True, cess=D("1500"), tcs=D("150"), total_invoice_value=D("151650"))
    report = InvoiceCheckerAgent(engine, hsn_ref, None).run("id", as_extraction(invoice), today=TODAY)
    markdown, page = to_markdown(report), to_html(report)
    assert "| Tax payable on reverse charge | Yes |" in markdown
    assert "| Cess | ₹1,500.00 |" in markdown and "| TCS | ₹150.00 |" in markdown
    assert "<th>Tax payable on reverse charge</th><td>Yes</td>" in page
    assert "<th>Cess</th><td>₹1,500.00</td>" in page
    unstated = InvoiceCheckerAgent(engine, hsn_ref, None).run("id", as_extraction(intra_state_invoice()), today=TODAY)
    assert "| Tax payable on reverse charge | Not stated |" in to_markdown(unstated)
