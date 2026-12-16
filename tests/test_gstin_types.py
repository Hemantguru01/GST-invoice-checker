"""Phase 3D: GSTIN classification and role-sensitive validation.

Every special-type definition below is SYNTHETIC test-only data. The patterns use invented marker characters
(X, Y, W in position 14, and a made-up UIN layout) so they cannot be mistaken for real official formats.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.core.config import PROJECT_ROOT
from app.models.validation import CheckStatus, OverallStatus
from app.services.gstin_types import EMPTY_GSTIN_TYPES, GSTINType, get_gstin_types, load_gstin_types
from app.services.reference_data import ReferenceDataError
from app.utils.sample_invoice import RECIPIENT_KA, SUPPLIER_KA
from app.validators.engine import RuleEngine
from app.validators.gstin import compute_checksum, validate_gstin
from app.validators.gstin_rules import check_gstins
from tests.conftest import TODAY, as_extraction, checks_by_id, intra_state_invoice

PRODUCTION_FILE = PROJECT_ROOT / "data" / "reference" / "gstin_types.json"
VERIFIED = {
    "notification_ref": "TEST-GSTIN-REF",
    "source_url": "https://example.invalid/test-gstin",
    "verified_by": "test",
    "verified_on": "2026-01-01",
}
# Synthetic structures (not real formats).
TDS_LIKE = r"[0-9]{2}[A-Z]{4}[0-9]{5}[A-Z][1-9A-Z]X[0-9A-Z]"
TCS_LIKE = r"[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Y[0-9A-Z]"  # overlaps the regular structure
NR_LIKE = r"[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]W[0-9A-Z]"
UIN_LIKE = r"[0-9]{4}[A-Z]{3}[0-9]{5}[A-Z]{3}"


def _with_checksum(first_14: str) -> str:
    return first_14 + compute_checksum(first_14)


TDS_VALUE = _with_checksum("29ABCD12345E1X")
TCS_VALUE = _with_checksum("29ABCDE1234F1Y")
NR_VALUE = _with_checksum("29ABCDE1234F1W")
UIN_VALUE = "1234ABC12345DEF"
TAN_D_VALUE = _with_checksum("29BLRA12345B1D")  # the structure found in the Phase 3 probe
PAN_C_VALUE = _with_checksum("29AAQCS4821K1C")


def _type(
    tid, category, pattern, status="verified", roles=("supplier", "recipient"), state=True, checksum=True, **extra
):
    row: dict[str, Any] = {
        "id": tid,
        "category": category,
        "description": f"Synthetic {category} definition (TEST ONLY)",
        "pattern": pattern,
        "state_code_check": state,
        "checksum_check": checksum,
        "allowed_roles": list(roles),
        "verification_status": status,
        "source": "TEST synthetic",
    }
    if status != "unverified":
        row.update(VERIFIED)
    row.update(extra)
    return row


def _write(tmp_path: Path, types: list[dict], **meta: Any) -> Path:
    metadata = {
        "schema_version": 1,
        "version": "synthetic-gstin-1",
        "source": "TEST synthetic",
        "legal_status": "NOT LEGALLY AUTHORITATIVE. Test data.",
        "test_only": True,
    }
    metadata.update(meta)
    path = tmp_path / "gstin_types.json"
    path.write_text(json.dumps({"metadata": metadata, "types": types}), encoding="utf-8")
    return path


VERIFIED_SET = [
    _type("TEST-TDS", "tds", TDS_LIKE, roles=["recipient"]),
    _type("TEST-TCS", "tcs_ecommerce", TCS_LIKE, roles=["supplier"]),
    _type("TEST-NR", "non_resident", NR_LIKE, roles=["supplier"]),
    _type("TEST-UIN", "uin", UIN_LIKE, roles=["recipient"], state=False, checksum=False),
]


@pytest.fixture
def verified_types(tmp_path):
    return load_gstin_types(_write(tmp_path, VERIFIED_SET), allow_test_only=True)


def _run(hsn_ref, state_codes, types, **invoice):
    engine = RuleEngine(hsn_ref, state_codes, rounding_tolerance=1.0, gstin_types=types)
    result = engine.run(as_extraction(intra_state_invoice(**invoice)), today=TODAY)
    return result, checks_by_id(result)


def _gstin(state_codes, types, **invoice):
    out, supplier, recipient = check_gstins(intra_state_invoice(**invoice), state_codes.codes, gstin_types=types)
    return checks_by_id(out), supplier, recipient


# --- production: nothing special is accepted ------------------------------------------------------------


def test_production_type_file_is_empty_and_claims_nothing():
    raw = json.loads(PRODUCTION_FILE.read_text(encoding="utf-8"))
    assert raw["types"] == []
    assert "NOT LEGALLY AUTHORITATIVE" in raw["metadata"]["legal_status"]
    reference = get_gstin_types()
    assert reference.types == () and not reference.test_only


def test_regular_gstin_is_classified_regular(state_codes):
    result = validate_gstin(SUPPLIER_KA, state_codes.codes)
    assert result.is_valid and result.gstin_type is GSTINType.REGULAR


def test_unrecognised_structure_is_still_a_format_error_in_production(hsn_ref, state_codes):
    result, checks = _run(hsn_ref, state_codes, get_gstin_types(), recipient_gstin=TAN_D_VALUE)
    assert checks["gstin.recipient.format"].status is CheckStatus.FAIL
    assert "gstin.recipient.type" not in checks
    assert result.overall_status is OverallStatus.INVALID


def test_regular_structure_with_unusual_14th_character_stays_under_review(hsn_ref, state_codes):
    result, checks = _run(hsn_ref, state_codes, get_gstin_types(), recipient_gstin=PAN_C_VALUE)
    assert checks["gstin.recipient.z_char"].status is CheckStatus.WARNING  # unchanged behaviour
    assert validate_gstin(PAN_C_VALUE, state_codes.codes).gstin_type is GSTINType.UNKNOWN
    assert result.overall_status is not OverallStatus.VALID


def test_production_types_change_nothing_for_existing_invoices(hsn_ref, state_codes):
    for overrides in ({}, {"supplier_gstin": TAN_D_VALUE}, {"recipient_gstin": PAN_C_VALUE}, {"recipient_gstin": None}):
        empty, _ = _run(hsn_ref, state_codes, EMPTY_GSTIN_TYPES, **overrides)
        production, _ = _run(hsn_ref, state_codes, get_gstin_types(), **overrides)
        assert [(c.check_id, c.status, c.message) for c in production.checks] == [
            (c.check_id, c.status, c.message) for c in empty.checks
        ]


# --- verified definitions: classification ------------------------------------------------------------


def test_verified_tds_type_as_recipient(state_codes, verified_types):
    checks, _, recipient = _gstin(state_codes, verified_types, recipient_gstin=TDS_VALUE)
    assert recipient.is_valid and recipient.gstin_type is GSTINType.TDS
    for name in ("format", "state_code", "checksum", "type"):
        assert checks[f"gstin.recipient.{name}"].status is CheckStatus.PASS, name
    assert "TDS deductor" in checks["gstin.recipient.type"].message
    assert "not verified" in checks["gstin.recipient.type"].message  # registration status never claimed


def test_verified_tcs_type_takes_precedence_over_the_regular_structure(state_codes, verified_types):
    checks, supplier, _ = _gstin(state_codes, verified_types, supplier_gstin=TCS_VALUE)
    assert supplier.gstin_type is GSTINType.TCS_ECOMMERCE and supplier.is_valid
    assert checks["gstin.supplier.type"].status is CheckStatus.PASS
    assert "gstin.supplier.z_char" not in checks  # the 14th character is explained by the verified type


def test_verified_non_resident_type_as_supplier(state_codes, verified_types):
    checks, supplier, _ = _gstin(state_codes, verified_types, supplier_gstin=NR_VALUE)
    assert supplier.gstin_type is GSTINType.NON_RESIDENT
    assert checks["gstin.supplier.type"].status is CheckStatus.PASS


def test_verified_uin_type_without_state_code_or_checksum(state_codes, verified_types):
    checks, _, recipient = _gstin(state_codes, verified_types, recipient_gstin=UIN_VALUE)
    assert recipient.is_valid and recipient.gstin_type is GSTINType.UIN
    assert recipient.state_code is None and recipient.state_name is None
    assert "gstin.recipient.state_code" not in checks and "gstin.recipient.checksum" not in checks
    assert checks["gstin.recipient.type"].status is CheckStatus.PASS


def test_regular_gstins_are_unaffected_by_loaded_definitions(hsn_ref, state_codes, verified_types):
    with_types, _ = _run(hsn_ref, state_codes, verified_types)
    without, _ = _run(hsn_ref, state_codes, EMPTY_GSTIN_TYPES)
    assert [(c.check_id, c.status) for c in with_types.checks] == [(c.check_id, c.status) for c in without.checks]
    assert with_types.overall_status is OverallStatus.VALID


# --- verified definitions: role-sensitive validation ------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "value"),
    [("supplier", TDS_VALUE), ("recipient", TCS_VALUE), ("recipient", NR_VALUE), ("supplier", UIN_VALUE)],
)
def test_special_type_in_an_unexpected_role_needs_review(hsn_ref, state_codes, verified_types, role, value):
    result, checks = _run(hsn_ref, state_codes, verified_types, **{f"{role}_gstin": value})
    check = checks[f"gstin.{role}.type"]
    assert check.status is CheckStatus.MANUAL_REVIEW
    assert f"printed as the {role}" in check.message
    assert result.overall_status is not OverallStatus.VALID


def test_supplier_without_a_state_code_leaves_the_supply_type_undecided(hsn_ref, state_codes, verified_types):
    _, checks = _run(hsn_ref, state_codes, verified_types, supplier_gstin=UIN_VALUE)
    assert checks["supply.type"].status is CheckStatus.MANUAL_REVIEW  # no state from the GSTIN to compare


def test_recipient_without_a_state_code_skips_the_recipient_state_comparison(hsn_ref, state_codes, verified_types):
    _, checks = _run(hsn_ref, state_codes, verified_types, recipient_gstin=UIN_VALUE)
    assert checks["supply.type"].status is CheckStatus.PASS
    assert "supply.pos_rule" not in checks


@pytest.mark.parametrize(
    ("value", "failing"),
    [
        (TDS_VALUE[:14] + ("0" if TDS_VALUE[14] != "0" else "1"), "checksum"),
        (_with_checksum("00ABCD12345E1X"), "state_code"),
    ],
)
def test_verified_special_type_still_fails_on_checksum_and_state_code(
    hsn_ref, state_codes, verified_types, value, failing
):
    result, checks = _run(hsn_ref, state_codes, verified_types, recipient_gstin=value)
    assert checks[f"gstin.recipient.{failing}"].status is CheckStatus.FAIL
    assert "gstin.recipient.type" not in checks
    assert result.overall_status is OverallStatus.INVALID


# --- unverified, conditional and ambiguous definitions -------------------------------------------------


@pytest.mark.parametrize("status", ["unverified", "conditional"])
def test_unverified_definition_turns_a_format_failure_into_review_never_acceptance(
    tmp_path, hsn_ref, state_codes, status
):
    types = load_gstin_types(_write(tmp_path, [_type("T", "tds", TDS_LIKE, status=status)]), allow_test_only=True)
    result, checks = _run(hsn_ref, state_codes, types, recipient_gstin=TDS_VALUE)
    assert checks["gstin.recipient.format"].status is CheckStatus.MANUAL_REVIEW
    assert checks["gstin.recipient.type"].status is CheckStatus.MANUAL_REVIEW
    assert "not verified" in checks["gstin.recipient.type"].message
    _, _, recipient = check_gstins(intra_state_invoice(recipient_gstin=TDS_VALUE), state_codes.codes, gstin_types=types)
    assert not recipient.is_valid and recipient.gstin_type is GSTINType.UNKNOWN
    assert result.overall_status is OverallStatus.NEEDS_REVIEW
    assert any("special-GSTIN type dataset" in a for a in result.assumptions)


def test_unverified_definition_overlapping_the_regular_structure_keeps_the_regular_checks(tmp_path, state_codes):
    types = load_gstin_types(
        _write(tmp_path, [_type("T", "tcs_ecommerce", TCS_LIKE, status="unverified")]), allow_test_only=True
    )
    checks, supplier, _ = _gstin(state_codes, types, supplier_gstin=TCS_VALUE)
    assert checks["gstin.supplier.checksum"].status is CheckStatus.PASS
    assert checks["gstin.supplier.z_char"].status is CheckStatus.WARNING
    assert checks["gstin.supplier.type"].status is CheckStatus.MANUAL_REVIEW
    assert supplier.gstin_type is GSTINType.UNKNOWN
    bad = TCS_VALUE[:14] + ("0" if TCS_VALUE[14] != "0" else "1")
    checks, _, _ = _gstin(state_codes, types, supplier_gstin=bad)
    assert checks["gstin.supplier.checksum"].status is CheckStatus.FAIL  # regular failure is not softened


def test_two_matching_verified_definitions_are_ambiguous(tmp_path, hsn_ref, state_codes):
    types = load_gstin_types(
        _write(tmp_path, [_type("A", "tds", TDS_LIKE), _type("B", "uin", r"[0-9A-Z]{15}")]), allow_test_only=True
    )
    result, checks = _run(hsn_ref, state_codes, types, recipient_gstin=TDS_VALUE)
    assert checks["gstin.recipient.format"].status is CheckStatus.MANUAL_REVIEW
    assert "several verified" in checks["gstin.recipient.format"].message
    assert result.overall_status is OverallStatus.NEEDS_REVIEW


def test_value_matching_no_definition_is_still_a_format_error(hsn_ref, state_codes, verified_types):
    result, checks = _run(hsn_ref, state_codes, verified_types, recipient_gstin=TAN_D_VALUE)
    assert checks["gstin.recipient.format"].status is CheckStatus.FAIL
    assert result.overall_status is OverallStatus.INVALID


# --- loader validation -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (_type("bad id!", "tds", TDS_LIKE), "id must be"),
        (_type("A", "regular", TDS_LIKE), "built in"),
        (_type("A", "unknown", TDS_LIKE), "built in"),
        (_type("A", "embassy", TDS_LIKE), "category must be"),
        (_type("A", "tds", "[0-9"), "not a valid regular expression"),
        (_type("A", "tds", ".*"), "must not match an empty value"),
        (_type("A", "tds", TDS_LIKE, roles=[]), "allowed_roles"),
        (_type("A", "tds", TDS_LIKE, roles=["buyer"]), "allowed_roles"),
        (_type("A", "tds", TDS_LIKE, state="yes"), "state_code_check"),
        (_type("A", "tds", TDS_LIKE, status="likely"), "verification_status"),
        (_type("A", "tds", TDS_LIKE, description=""), "description and source"),
        (_type("A", "tds", TDS_LIKE, examples_must_match=["29ABCDE1234F1ZX"]), "does not match its own example"),
        (_type("A", "tds", TDS_LIKE, notification_ref=None), "needs notification_ref"),
        (_type("A", "tds", TDS_LIKE, source_url="http://example.invalid"), "https source_url"),
    ],
)
def test_loader_rejects_inconsistent_definitions(tmp_path, row, message):
    with pytest.raises(ReferenceDataError, match=message):
        load_gstin_types(_write(tmp_path, [row], test_only=False))


def test_loader_rejects_duplicates_unknown_schema_and_test_data(tmp_path):
    with pytest.raises(ReferenceDataError, match="unique"):
        load_gstin_types(
            _write(tmp_path, [_type("A", "tds", TDS_LIKE), _type("A", "uin", UIN_LIKE)]), allow_test_only=True
        )
    with pytest.raises(ReferenceDataError, match="schema_version"):
        load_gstin_types(_write(tmp_path, [], schema_version=2), allow_test_only=True)
    with pytest.raises(ReferenceDataError, match="test-only"):
        load_gstin_types(_write(tmp_path, []))


def test_examples_that_match_are_accepted(tmp_path):
    types = load_gstin_types(
        _write(tmp_path, [_type("A", "tds", TDS_LIKE, examples_must_match=[TDS_VALUE])]), allow_test_only=True
    )
    assert [t.id for t in types.matching(TDS_VALUE)] == ["A"]
    assert types.matching(None) == [] and types.matching("SHORT") == []


def test_existing_regular_checks_are_byte_for_byte_unchanged(state_codes, verified_types):
    """Role-sensitive validation must not weaken the regular checks (recipient KA, supplier KA)."""
    with_types, _, _ = _gstin(state_codes, verified_types, recipient_gstin=RECIPIENT_KA)
    without, _, _ = _gstin(state_codes, EMPTY_GSTIN_TYPES, recipient_gstin=RECIPIENT_KA)
    assert {k: (v.status, v.message) for k, v in with_types.items()} == {
        k: (v.status, v.message) for k, v in without.items()
    }
