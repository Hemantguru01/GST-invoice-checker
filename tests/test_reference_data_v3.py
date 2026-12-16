"""Phase 3A: reference data schema v3 (rate periods with a verification status) and date-aware lookup.

Every rate and code in the synthetic datasets below is invented for testing the mechanics. None of it
describes a real GST rate.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.core.config import PROJECT_ROOT, Settings
from app.models.invoice import LineItem
from app.models.validation import CheckStatus
from app.services.reference_data import (
    GST_START,
    ReferenceDataError,
    ResolutionStatus,
    VerificationStatus,
    get_hsn_reference,
    load_hsn_reference,
)
from app.validators.engine import RuleEngine
from app.validators.hsn import check_hsn
from tests.conftest import TODAY, as_extraction, checks_by_id, intra_state_invoice

D = Decimal
PRODUCTION_FILE = PROJECT_ROOT / "data" / "reference" / "hsn_sac_rates.json"
FIXTURE_FILE = Path(__file__).parent / "fixtures" / "hsn_sac_rates.test.json"
VERIFIED = {
    "notification_ref": "TEST-REF-1",
    "source_url": "https://example.invalid/test-notification",
    "verified_by": "test",
    "verified_on": "2026-01-01",
}


def _row(code: str, rate: str, start: str, end: str | None = None, status: str = "verified", **extra: Any):
    row = {
        "code": code,
        "type": "HSN",
        "description": f"Synthetic item {code}",
        "gst_rate": rate,
        "effective_from": start,
        "effective_to": end,
        "verification_status": status,
        "source": "TEST synthetic",
    }
    if status != "unverified":
        row.update(VERIFIED)
    row.update(extra)
    return row


def _write(tmp_path: Path, entries: list[dict], **meta: Any) -> Path:
    metadata = {
        "schema_version": 3,
        "version": "synthetic-1",
        "effective_from": "2017-07-01",
        "source": "TEST synthetic",
        "legal_status": "NOT LEGALLY AUTHORITATIVE. Test data.",
    }
    metadata.update(meta)
    path = tmp_path / "rates.json"
    path.write_text(json.dumps({"metadata": metadata, "entries": entries}), encoding="utf-8")
    return path


# Code 1111: 12% until 30 Sep 2019, 18% from 1 Oct 2019. Code 111122 (a sub-heading) only from 2021.
# Code 2222: unverified. Code 3333: conditional. Code 4444: a gap between two periods.
HISTORY = [
    _row("1111", "12", "2017-07-01", "2019-09-30"),
    _row("1111", "18", "2019-10-01"),
    _row("111122", "5", "2021-01-01"),
    _row("2222", "18", "2017-07-01", status="unverified"),
    _row("3333", "18", "2017-07-01", status="conditional", notes="Depends on packaging (synthetic)."),
    _row("4444", "12", "2017-07-01", "2018-12-31"),
    _row("4444", "12", "2020-01-01"),
]


@pytest.fixture
def history(tmp_path):
    return load_hsn_reference(_write(tmp_path, HISTORY))


def _invoice(code: str, rate: str | None, when: date | None):
    item = LineItem(
        description="Synthetic", hsn_sac=code, quantity=D("1"), unit_price=D("1000"), taxable_value=D("1000")
    )
    if rate is not None:
        item = item.model_copy(update={"gst_rate": D(rate)})
    tax = D(rate or "18") * 10 / 2
    return intra_state_invoice(
        line_items=[item], taxable_value=D("1000"), cgst=tax, sgst=tax, total_invoice_value=D("1000") + 2 * tax
    ).model_copy(update={"invoice_date": when})


def _rate_check(reference, code, rate, when, review_days=30):
    return checks_by_id(check_hsn(_invoice(code, rate, when), reference, review_days))["hsn.line1.rate"]


# --- date-aware lookup -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("when", "rate"),
    [
        (date(2018, 5, 1), D("12")),
        (date(2019, 9, 30), D("12")),
        (date(2019, 10, 1), D("18")),
        (date(2026, 1, 1), D("18")),
    ],
)
def test_resolve_picks_the_period_in_force_on_the_invoice_date(history, when, rate):
    result = history.resolve("1111", when, review_days=0)
    assert result.status is ResolutionStatus.FOUND
    assert result.entry.gst_rate == rate


def test_resolve_uses_longest_prefix_and_never_falls_back_to_a_shorter_heading(history):
    assert history.resolve("11112233", date(2022, 1, 1)).entry.code == "111122"
    # 111122 has no period in 2018; the 4-digit heading 1111 (12% then) must not be used instead.
    result = history.resolve("11112233", date(2018, 1, 1))
    assert result.status is ResolutionStatus.NO_PERIOD_FOR_DATE
    assert result.code == "111122"


def test_resolve_reports_unknown_codes_and_dates_outside_every_period(history):
    assert history.resolve("9999", date(2022, 1, 1)).status is ResolutionStatus.NOT_IN_DATASET
    assert history.resolve("4444", date(2019, 6, 1)).status is ResolutionStatus.NO_PERIOD_FOR_DATE  # gap
    assert history.resolve("111122", date(2020, 6, 1)).status is ResolutionStatus.NO_PERIOD_FOR_DATE


def test_resolve_without_a_date_only_accepts_a_code_whose_rate_never_changed(history):
    assert history.resolve("1111", None).status is ResolutionStatus.DATE_UNKNOWN
    assert history.resolve("4444", None).status is ResolutionStatus.FOUND  # same 12% in both periods
    assert history.resolve("2222", None).status is ResolutionStatus.FOUND


@pytest.mark.parametrize("when", [date(2019, 9, 1), date(2019, 9, 30), date(2019, 10, 1), date(2019, 10, 30)])
def test_dates_near_a_rate_change_are_flagged(history, when):
    result = history.resolve("1111", when, review_days=30)
    assert result.status is ResolutionStatus.NEAR_RATE_CHANGE
    assert {result.entry.gst_rate, result.neighbour.gst_rate} == {D("12"), D("18")}


def test_near_change_window_is_configurable_and_ignores_unchanged_rates(history):
    assert history.resolve("1111", date(2019, 8, 15), review_days=30).status is ResolutionStatus.FOUND
    assert history.resolve("1111", date(2019, 8, 15), review_days=60).status is ResolutionStatus.NEAR_RATE_CHANGE
    assert history.resolve("1111", date(2019, 10, 1), review_days=0).status is ResolutionStatus.FOUND
    assert history.resolve("4444", date(2020, 1, 2)).status is ResolutionStatus.FOUND  # 12% -> 12%


def test_lookup_keeps_the_v2_behaviour_of_returning_the_latest_period(history):
    assert history.lookup("11110000").code == "1111"
    assert history.lookup("1111").gst_rate == D("18")
    assert history.lookup("12345678") is None


def test_rate_check_uses_the_historical_rate(history):
    assert _rate_check(history, "1111", "12", date(2018, 5, 1)).status is CheckStatus.PASS
    failed = _rate_check(history, "1111", "18", date(2018, 5, 1))
    assert failed.status is CheckStatus.FAIL
    assert "12" in failed.message
    assert "to 2019-09-30" in failed.expected
    assert _rate_check(history, "1111", "18", date(2021, 5, 1)).status is CheckStatus.PASS


def test_rate_check_near_a_change_goes_to_review_with_the_window_named(history):
    check = _rate_check(history, "1111", "18", date(2019, 10, 5))
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert "within 30 days" in check.message and "RATE_CHANGE_REVIEW_DAYS" in check.explanation


def test_rate_check_messages_for_missing_periods_and_unknown_dates(history):
    gap = _rate_check(history, "4444", "12", date(2019, 6, 1))
    assert gap.status is CheckStatus.MANUAL_REVIEW and "no rate period" in gap.message
    before = _rate_check(history, "111122", "5", date(2020, 6, 1))
    assert before.status is CheckStatus.MANUAL_REVIEW and "effective date" in before.message
    undated = _rate_check(history, "1111", "18", None)
    assert undated.status is CheckStatus.MANUAL_REVIEW and "12%, 18%" in undated.message


# --- decision 3: unverified and conditional entries never give a definitive result ---------------------


@pytest.mark.parametrize("code", ["2222", "3333"])
@pytest.mark.parametrize("rate", ["18", "5"])
def test_unverified_and_conditional_entries_never_pass_or_fail(history, code, rate):
    check = _rate_check(history, code, rate, date(2022, 1, 1))
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert ("not been verified" in check.message) is (code == "2222")
    assert ("conditional" in check.message) is (code == "3333")


def test_production_dataset_never_fails_a_rate(state_codes):
    production = get_hsn_reference()
    for code in production.entries:
        for rate in ("0", "5", "18", "40"):
            check = _rate_check(production, code, rate, date(2025, 12, 1))
            assert check.status is CheckStatus.MANUAL_REVIEW, (code, rate)
    # The same holds through the full engine and its calculation checks.
    engine = RuleEngine(production, state_codes)
    result = engine.run(as_extraction(_invoice("8471", "5", date(2025, 12, 1))), today=TODAY)
    assert checks_by_id(result)["hsn.line1.rate"].status is CheckStatus.MANUAL_REVIEW


def test_unverified_reference_rate_is_not_used_to_estimate_tax(history, state_codes):
    engine = RuleEngine(history, state_codes)
    unverified = engine.run(as_extraction(_invoice("2222", None, date(2022, 1, 1))), today=TODAY)
    assert checks_by_id(unverified)["calc.tax_amount"].status is CheckStatus.MANUAL_REVIEW
    # A verified period is used, and the historical rate (12%) is the one applied.
    invoice = _invoice("1111", None, date(2018, 5, 1)).model_copy(update={"cgst": D("60"), "sgst": D("60")})
    verified = checks_by_id(engine.run(as_extraction(invoice), today=TODAY))
    assert verified["calc.total_tax"].status is CheckStatus.PASS
    assert verified["calc.total_tax"].expected == "₹120.00"


def test_engine_passes_the_review_window_to_both_checks(history, state_codes):
    invoice = _invoice("1111", None, date(2019, 10, 5)).model_copy(update={"cgst": D("90"), "sgst": D("90")})
    near = checks_by_id(RuleEngine(history, state_codes).run(as_extraction(invoice), today=TODAY))
    assert near["calc.tax_amount"].status is CheckStatus.MANUAL_REVIEW
    off = checks_by_id(
        RuleEngine(history, state_codes, rate_change_review_days=0).run(as_extraction(invoice), today=TODAY)
    )
    assert off["calc.total_tax"].status is CheckStatus.PASS


def test_review_window_setting_defaults_to_30_days():
    assert Settings(_env_file=None).rate_change_review_days == 30
    with pytest.raises(ValueError):
        Settings(_env_file=None, rate_change_review_days=-1)


# --- loader validation -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([_row("1111", "12", "2017-07-01", "2019-12-31"), _row("1111", "18", "2019-10-01")], "overlaps"),
        ([_row("1111", "12", "2017-07-01"), _row("1111", "18", "2019-10-01")], "overlaps"),
        ([_row("1111", "12", "2017-06-30")], "before GST began"),
        ([_row("1111", "12", "2019-01-01", "2018-01-01")], "before effective_from"),
        ([_row("1111", "12", None)], "effective_from is required"),
        ([_row("1111", "12", "2019-13-01")], "not an ISO date"),
        ([_row("111", "12", "2019-01-01")], "4, 6 or 8 digits"),
        ([_row("1111", "abc", "2019-01-01")], "not a number"),
        ([_row("1111", "101", "2019-01-01")], "outside 0-100"),
        ([_row("1111", "12", "2019-01-01", status="approved")], "verification_status"),
        ([_row("1111", "12", "2019-01-01", source=None)], "source is required"),
        ([_row("1111", "12", "2019-01-01", notification_ref=None)], "needs notification_ref"),
        ([_row("1111", "12", "2019-01-01", status="conditional", verified_on=None)], "needs notification_ref"),
        ([_row("1111", "12", "2019-01-01", source_url="http://example.invalid/x")], "https source_url"),
    ],
)
def test_loader_rejects_inconsistent_data(tmp_path, entries, message):
    with pytest.raises(ReferenceDataError, match=message):
        load_hsn_reference(_write(tmp_path, entries))


def test_loader_rejects_a_newer_schema(tmp_path):
    with pytest.raises(ReferenceDataError, match="newer"):
        load_hsn_reference(_write(tmp_path, [], schema_version=4))


def test_periods_are_sorted_whatever_the_file_order(tmp_path):
    reference = load_hsn_reference(_write(tmp_path, list(reversed(HISTORY))))
    assert [p.gst_rate for p in reference.periods["1111"]] == [D("12"), D("18")]
    assert reference.entries["1111"].gst_rate == D("18")


def test_test_only_dataset_is_refused_for_real_use(tmp_path):
    with pytest.raises(ReferenceDataError, match="test-only"):
        load_hsn_reference(FIXTURE_FILE)
    # Test-only data may mark entries verified without a notification (for exercising the logic only).
    path = _write(tmp_path, [_row("1111", "12", "2019-01-01", notification_ref=None)], test_only=True)
    assert load_hsn_reference(path, allow_test_only=True).entries["1111"].is_verified


# --- backward compatibility with schema v2 ---------------------------------------------------------


def test_schema_v2_file_still_loads_and_is_never_treated_as_verified(tmp_path):
    v2 = {
        "metadata": {
            "version": "old-v2",
            "effective_from": "2025-09-22",
            "source": "s",
            "legal_status": "NOT LEGALLY AUTHORITATIVE",
        },
        "entries": [
            {"code": "8471", "type": "HSN", "description": "x", "gst_rate": 18, "confidence": "high"},
            {"code": "8415", "type": "HSN", "description": "y", "gst_rate": 18, "confidence": "low"},
            {
                "code": "9403",
                "type": "HSN",
                "description": "z",
                "gst_rate": 18,
                "confidence": "high",
                "notification_ref": "REF-1",
            },
            {
                "code": "3004",
                "type": "HSN",
                "description": "w",
                "gst_rate": 5,
                "confidence": "low",
                "notification_ref": "REF-2",
            },
        ],
    }
    path = tmp_path / "v2.json"
    path.write_text(json.dumps(v2), encoding="utf-8")
    reference = load_hsn_reference(path)
    assert reference.schema_version == 2
    status = {code: entry.status for code, entry in reference.entries.items()}
    assert status == {
        "8471": VerificationStatus.UNVERIFIED,  # "high" without a notification is not verified
        "8415": VerificationStatus.UNVERIFIED,
        "9403": VerificationStatus.VERIFIED,
        "3004": VerificationStatus.CONDITIONAL,
    }
    assert reference.entries["8471"].effective_from == date(2025, 9, 22)  # file-level date applies
    assert reference.entries["8471"].confidence == "low"
    assert reference.entries["9403"].confidence == "high"


# --- integrity of the shipped data ---------------------------------------------------------------------


def test_production_file_is_schema_v3_and_claims_no_verification():
    raw = json.loads(PRODUCTION_FILE.read_text(encoding="utf-8"))
    assert raw["metadata"]["schema_version"] == 3
    assert not raw["metadata"].get("test_only")
    for row in raw["entries"]:
        assert row["verification_status"] == "unverified", row["code"]
        assert row["notification_ref"] is None and row["verified_on"] is None
        assert date.fromisoformat(row["effective_from"]) >= GST_START
    reference = get_hsn_reference()
    assert all(not entry.is_verified for entry in reference.entries.values())


def test_fixture_mirrors_the_production_codes_and_rates():
    """The tests' fixture only changes verification status, never codes, rates or dates."""
    production = get_hsn_reference()
    fixture = load_hsn_reference(FIXTURE_FILE, allow_test_only=True)
    assert fixture.test_only
    simplified = {c: (e.gst_rate, e.effective_from, e.effective_to) for c, e in production.entries.items()}
    assert simplified == {c: (e.gst_rate, e.effective_from, e.effective_to) for c, e in fixture.entries.items()}
