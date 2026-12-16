"""Phase 3C: reverse-charge (RCM) category handling.

Every category below is SYNTHETIC test-only data: the ids, descriptions, conditions and code links are
invented to exercise the logic. None of them describes a real reverse-charge category or notification.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.core.config import PROJECT_ROOT
from app.models.validation import CheckStatus, OverallStatus, Severity
from app.services.rcm_reference import (
    EMPTY_RCM_REFERENCE,
    MatchKind,
    get_rcm_reference,
    load_rcm_reference,
)
from app.services.reference_data import ReferenceDataError
from app.validators.engine import RuleEngine
from tests.conftest import TODAY, as_extraction, checks_by_id, intra_state_invoice

D = Decimal
PRODUCTION_FILE = PROJECT_ROOT / "data" / "reference" / "rcm_categories.json"
VERIFIED = {
    "notification_ref": "TEST-RCM-REF",
    "source_url": "https://example.invalid/test-rcm",
    "verified_by": "test",
    "verified_on": "2026-01-01",
}


def _category(cid: str, prefixes: list[str], status: str = "verified", conditions=None, **extra: Any) -> dict:
    row = {
        "id": cid,
        "description": f"Synthetic category {cid} (TEST ONLY)",
        "supply_type": "services",
        "code_prefixes": prefixes,
        "conditions": conditions or [],
        "effective_from": "2017-07-01",
        "effective_to": None,
        "verification_status": status,
        "source": "TEST synthetic",
    }
    if status != "unverified":
        row.update(VERIFIED)
    row.update(extra)
    return row


def _write(tmp_path: Path, categories: list[dict], **meta: Any) -> Path:
    metadata = {
        "schema_version": 1,
        "version": "synthetic-rcm-1",
        "source": "TEST synthetic",
        "legal_status": "NOT LEGALLY AUTHORITATIVE. Test data.",
        "test_only": True,
    }
    metadata.update(meta)
    path = tmp_path / "rcm.json"
    path.write_text(json.dumps({"metadata": metadata, "categories": categories}), encoding="utf-8")
    return path


def _reference(tmp_path, *categories):
    return load_rcm_reference(_write(tmp_path, list(categories)), allow_test_only=True)


def _run(hsn_ref, state_codes, rcm, **invoice_overrides):
    engine = RuleEngine(hsn_ref, state_codes, rounding_tolerance=1.0, rcm_reference=rcm)
    result = engine.run(as_extraction(intra_state_invoice(**invoice_overrides)), today=TODAY)
    return result, checks_by_id(result)


# The intra-state test invoice has two lines: 8471 (line 1) and 998314 (line 2).
RCM_TOTAL = {"reverse_charge": True, "total_invoice_value": D("150000")}  # stated RCM, GST not in the total


# --- the shipped dataset and the loader -----------------------------------------------------------


def test_production_dataset_is_empty_and_claims_nothing():
    raw = json.loads(PRODUCTION_FILE.read_text(encoding="utf-8"))
    assert raw["categories"] == []
    assert "NOT LEGALLY AUTHORITATIVE" in raw["metadata"]["legal_status"]
    reference = get_rcm_reference()
    assert reference.categories == () and not reference.test_only and reference.verified_count == 0


def test_test_only_dataset_is_refused_for_real_use(tmp_path):
    with pytest.raises(ReferenceDataError, match="test-only"):
        load_rcm_reference(_write(tmp_path, []))


@pytest.mark.parametrize(
    ("category", "message"),
    [
        (_category("bad id!", ["9983"]), "id must be"),
        (_category("A", ["9983"], supply_type="both"), "supply_type"),
        (_category("A", []), "code_prefixes"),
        (_category("A", ["998"]), "4, 6 or 8 digits"),
        (_category("A", ["99AB"]), "4, 6 or 8 digits"),
        (_category("A", ["9983"], effective_from="2017-06-30"), "before GST began"),
        (_category("A", ["9983"], effective_from=None), "effective_from is required"),
        (_category("A", ["9983"], effective_to="2017-01-01"), "before effective_from"),
        (_category("A", ["9983"], status="maybe"), "verification_status"),
        (_category("A", ["9983"], description=""), "description and source"),
        (_category("A", ["9983"], source=None), "description and source"),
        (_category("A", ["9983"], conditions="recipient is registered"), "list of non-empty strings"),
        (_category("A", ["9983"], notification_ref=None), "needs notification_ref"),
        (_category("A", ["9983"], status="conditional", verified_on=None), "needs notification_ref"),
        (_category("A", ["9983"], source_url="http://example.invalid"), "https source_url"),
    ],
)
def test_loader_rejects_inconsistent_categories(tmp_path, category, message):
    with pytest.raises(ReferenceDataError, match=message):
        load_rcm_reference(_write(tmp_path, [category], test_only=False))


def test_loader_rejects_overlapping_periods_and_unknown_schema(tmp_path):
    overlapping = [
        _category("A", ["9983"], effective_to="2020-12-31"),
        _category("A", ["9983"], effective_from="2020-06-01"),
    ]
    with pytest.raises(ReferenceDataError, match="overlaps"):
        load_rcm_reference(_write(tmp_path, overlapping), allow_test_only=True)
    with pytest.raises(ReferenceDataError, match="schema_version"):
        load_rcm_reference(_write(tmp_path, [], schema_version=2), allow_test_only=True)


def test_matching_is_by_code_prefix_and_date(tmp_path):
    reference = _reference(
        tmp_path,
        _category("A", ["998314"]),
        _category("OLD", ["8471"], effective_to="2019-12-31"),
        _category("B", ["84713010"]),
    )
    when = date(2025, 10, 15)
    assert [(m.category.id, m.kind) for m in reference.matches(1, "99831400", when)] == [("A", MatchKind.DEFINITE)]
    assert reference.matches(1, "998315", when) == []
    # 8471 is broader than the 8-digit prefix of B: only a possible match. OLD is no longer in force.
    assert [(m.category.id, m.kind) for m in reference.matches(1, "8471", when)] == [("B", MatchKind.POSSIBLE)]
    assert [m.category.id for m in reference.matches(1, "8471", date(2018, 1, 1))] == ["B", "OLD"]
    # Without a date every period counts, but only as a possible match.
    assert {m.kind for m in reference.matches(1, "998314", None)} == {MatchKind.POSSIBLE}
    assert reference.matches(1, None, when) == reference.matches(1, "84A1", when) == []


# --- an invoice that states reverse charge -----------------------------------------------------------


def test_verified_category_match_alone_never_confirms_reverse_charge(tmp_path, hsn_ref, state_codes):
    # Phase 3C decision 1: applicability conditions are not evaluated, so even a verified category without
    # listed conditions covering every line leaves the stated reverse charge for a person to confirm.
    rcm = _reference(tmp_path, _category("A", ["8471"]), _category("B", ["998314"]))
    result, checks = _run(hsn_ref, state_codes, rcm, **RCM_TOTAL)
    check = checks["supply.reverse_charge"]
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert "Every line matches a verified reverse-charge category" in check.message
    assert "A (Synthetic category A" in check.message and "TEST-RCM-REF" in check.message
    assert "does not by itself establish" in check.explanation
    assert result.overall_status is OverallStatus.NEEDS_REVIEW
    assert checks["calc.invoice_total"].status is CheckStatus.PASS  # 3B total logic unchanged
    assert "supply.rcm_category" not in checks
    assert any("RCM dataset version synthetic-rcm-1" in a for a in result.assumptions)


@pytest.mark.parametrize(
    ("categories", "reason"),
    [
        ([_category("A", ["8471"], status="unverified"), _category("B", ["998314"])], "not every matching category"),
        ([_category("A", ["8471"], status="conditional"), _category("B", ["998314"])], "not every matching category"),
        (
            [_category("A", ["8471"], conditions=["Recipient is a synthetic test entity"]), _category("B", ["998314"])],
            "conditions the tool cannot check",
        ),
        ([_category("A", ["84713010"]), _category("B", ["998314"])], "not specific enough"),
    ],
)
def test_uncertain_categories_send_stated_reverse_charge_to_review(tmp_path, hsn_ref, state_codes, categories, reason):
    result, checks = _run(hsn_ref, state_codes, _reference(tmp_path, *categories), **RCM_TOTAL)
    check = checks["supply.reverse_charge"]
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert reason in check.explanation
    assert result.overall_status is OverallStatus.NEEDS_REVIEW


def test_conditions_are_shown_to_the_reviewer(tmp_path, hsn_ref, state_codes):
    rcm = _reference(tmp_path, _category("A", ["8471", "998314"], conditions=["Synthetic condition X"]))
    _, checks = _run(hsn_ref, state_codes, rcm, **RCM_TOTAL)
    assert "conditions: Synthetic condition X" in checks["supply.reverse_charge"].message


def test_a_line_outside_every_category_needs_review(tmp_path, hsn_ref, state_codes):
    _, checks = _run(hsn_ref, state_codes, _reference(tmp_path, _category("B", ["998314"])), **RCM_TOTAL)
    check = checks["supply.reverse_charge"]
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert "Lines not covered by a verified category without conditions: 1" in check.explanation


def test_no_matching_category_needs_review(tmp_path, hsn_ref, state_codes):
    _, checks = _run(hsn_ref, state_codes, _reference(tmp_path, _category("Z", ["9965"])), **RCM_TOTAL)
    check = checks["supply.reverse_charge"]
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert "No category in the local RCM dataset" in check.message


def test_unknown_invoice_date_cannot_confirm_reverse_charge(tmp_path, hsn_ref, state_codes):
    rcm = _reference(tmp_path, _category("A", ["8471"]), _category("B", ["998314"]))
    _, checks = _run(hsn_ref, state_codes, rcm, invoice_date=None, **RCM_TOTAL)
    assert checks["supply.reverse_charge"].status is CheckStatus.MANUAL_REVIEW


def test_without_category_data_the_3b_behaviour_is_unchanged(hsn_ref, state_codes):
    result, checks = _run(hsn_ref, state_codes, EMPTY_RCM_REFERENCE, **RCM_TOTAL)
    check = checks["supply.reverse_charge"]
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert "no verified reverse-charge data" in check.explanation
    assert not any("RCM dataset" in a for a in result.assumptions)
    production, _ = _run(hsn_ref, state_codes, get_rcm_reference(), **RCM_TOTAL)
    assert [(c.check_id, c.status, c.message) for c in production.checks] == [
        (c.check_id, c.status, c.message) for c in result.checks
    ]


def test_confirmed_category_does_not_hide_tax_added_to_the_total(tmp_path, hsn_ref, state_codes):
    rcm = _reference(tmp_path, _category("A", ["8471"]), _category("B", ["998314"]))
    result, checks = _run(hsn_ref, state_codes, rcm, reverse_charge=True)  # total 1,77,000 includes GST
    assert checks["supply.reverse_charge"].status is CheckStatus.MANUAL_REVIEW
    assert checks["calc.invoice_total"].status is CheckStatus.WARNING
    assert result.overall_status is OverallStatus.NEEDS_REVIEW


# --- an invoice that does not state reverse charge: never inferred from the code --------------------------


@pytest.mark.parametrize(("stated", "wording"), [(None, "does not state whether"), (False, "states that tax is not")])
def test_category_match_without_a_statement_is_only_a_prompt(tmp_path, hsn_ref, state_codes, stated, wording):
    rcm = _reference(tmp_path, _category("A", ["8471"]), _category("B", ["998314"]))
    result, checks = _run(hsn_ref, state_codes, rcm, reverse_charge=stated)
    prompt = checks["supply.rcm_category"]
    assert prompt.status is CheckStatus.MANUAL_REVIEW
    assert wording in prompt.message and "not inferred from the codes" in prompt.message
    assert "supply.reverse_charge" not in checks
    # Still checked as a supplier-charged invoice: the GST must be in the total.
    assert checks["calc.invoice_total"].status is CheckStatus.PASS
    assert checks["calc.cgst"].status is CheckStatus.PASS
    assert result.overall_status is OverallStatus.NEEDS_REVIEW


def test_category_match_does_not_excuse_a_missing_tax_in_the_total(tmp_path, hsn_ref, state_codes):
    rcm = _reference(tmp_path, _category("A", ["8471"]), _category("B", ["998314"]))
    result, checks = _run(hsn_ref, state_codes, rcm, total_invoice_value=D("150000"))
    assert checks["calc.invoice_total"].status is CheckStatus.FAIL  # unchanged supplier-charged arithmetic
    assert checks["supply.rcm_category"].status is CheckStatus.MANUAL_REVIEW
    assert result.overall_status is OverallStatus.INVALID


def test_no_category_match_adds_nothing(tmp_path, hsn_ref, state_codes):
    rcm = _reference(tmp_path, _category("Z", ["9965"]))
    with_data, _ = _run(hsn_ref, state_codes, rcm)
    without, _ = _run(hsn_ref, state_codes, EMPTY_RCM_REFERENCE)
    assert [(c.check_id, c.status) for c in with_data.checks] == [(c.check_id, c.status) for c in without.checks]
    assert with_data.assumptions == without.assumptions


def test_long_match_lists_are_shortened(tmp_path, hsn_ref, state_codes):
    rcm = _reference(tmp_path, *[_category(f"C{i}", ["8471"]) for i in range(7)])
    _, checks = _run(hsn_ref, state_codes, rcm)
    assert "and 2 more" in checks["supply.rcm_category"].message


@pytest.mark.parametrize("stated", [True, False, None])
@pytest.mark.parametrize("status", ["verified", "conditional", "unverified"])
def test_rcm_category_checks_are_always_manual_review(tmp_path, hsn_ref, state_codes, stated, status):
    rcm = _reference(tmp_path, _category("A", ["8471", "998314"], status=status))
    result, _ = _run(hsn_ref, state_codes, rcm, reverse_charge=stated)
    rcm_checks = [c for c in result.checks if c.check_id in ("supply.reverse_charge", "supply.rcm_category")]
    assert rcm_checks
    assert all(c.status is CheckStatus.MANUAL_REVIEW and c.severity is not Severity.ERROR for c in rcm_checks)
    assert result.overall_status is not OverallStatus.VALID
