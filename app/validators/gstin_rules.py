"""Turns GSTIN validation results into report checks."""

from __future__ import annotations

from app.models.invoice import InvoiceData
from app.models.validation import CheckCategory as Cat
from app.models.validation import CheckStatus as St
from app.models.validation import ValidationCheck
from app.services.gstin_types import (
    EMPTY_GSTIN_TYPES,
    TYPE_LABELS,
    GSTINTypeDefinition,
    GSTINTypeReference,
)
from app.validators.base import RuleOutput, make_check
from app.validators.gstin import (
    GSTINError,
    GSTINResult,
    normalize_gstin,
    validate_gstin,
    validate_special_gstin,
)

REGISTRATION_NOT_VERIFIED = (
    "not verified: no authorised live GST portal / GSP integration is configured, "
    "so registration and active status are unknown"
)

# Characters OCR commonly confuses with each other.
_CONFUSABLE = {
    "O": "0",
    "0": "O",
    "I": "1",
    "1": "I",
    "L": "1",
    "S": "5",
    "5": "S",
    "B": "8",
    "8": "B",
    "Z": "2",
    "2": "Z",
    "G": "6",
    "6": "G",
}


def ocr_alternatives(value: str, state_codes: dict[str, str]) -> list[str]:
    """Valid GSTINs that differ from `value` by one commonly confused character (never applied automatically)."""
    value = value.strip().upper()
    if len(value) != 15:
        return []
    found = []
    for i, ch in enumerate(value):
        alt = _CONFUSABLE.get(ch)
        if alt is None:
            continue
        candidate = value[:i] + alt + value[i + 1 :]
        if validate_gstin(candidate, state_codes).is_valid:
            found.append(candidate)
    return found


def _ocr_misread_check(
    prefix: str, title: str, field: str, result: GSTINResult, state_codes: dict[str, str]
) -> RuleOutput | None:
    alternatives = ocr_alternatives(result.gstin or "", state_codes)
    if not alternatives:
        return None
    out = RuleOutput()
    out.add(
        make_check(
            f"{prefix}.ocr_misread",
            Cat.GSTIN,
            f"{title} possible OCR misread",
            St.MANUAL_REVIEW,
            f"'{result.gstin}' fails validation ({result.message}), but it was read by OCR and changing one "
            f"commonly confused character gives a valid GSTIN: {', '.join(alternatives)}. The value was not "
            "changed.",
            field=field,
            actual=result.gstin,
            expected=" or ".join(alternatives),
            explanation="OCR often confuses characters such as O/0, I/1, S/5 and B/8. The printed GSTIN may be "
            "correct and the reading wrong, or the invoice may really carry an invalid GSTIN.",
            suggestion="Compare the GSTIN with the original document and correct the extracted value if it "
            "was misread.",
        )
    )
    return out


def _regular_checks(
    party: str, value: str | None, state_codes: dict[str, str], from_ocr: bool = False
) -> tuple[RuleOutput, GSTINResult]:
    """The built-in regular-GSTIN checks (unchanged from before special types existed)."""
    out = RuleOutput()
    result = validate_gstin(value, state_codes)
    title = f"{party.capitalize()} GSTIN"
    prefix = f"gstin.{party}"
    field = f"{party}_gstin"

    if result.error is GSTINError.MISSING:
        # Missing GSTINs are reported by the field-presence rules.
        return out, result
    if from_ocr and result.error in (GSTINError.FORMAT, GSTINError.STATE_CODE, GSTINError.CHECKSUM):
        misread = _ocr_misread_check(prefix, title, field, result, state_codes)
        if misread is not None:
            return misread, result

    if result.error in (GSTINError.LENGTH, GSTINError.FORMAT):
        out.add(
            make_check(
                f"{prefix}.format",
                Cat.GSTIN,
                f"{title} format",
                St.FAIL,
                f"Format error: {result.message}",
                field=field,
                actual=result.gstin,
                expected="2 digits + PAN (AAAAA9999A) + entity code + 'Z' + checksum",
                explanation="The GSTIN does not have the structure every GSTIN must follow, so it "
                "cannot be a real GSTIN as written.",
                suggestion="Re-check each character against the supplier's registration certificate "
                "or search it on the GST portal.",
            )
        )
        return out, result

    out.add(
        make_check(
            f"{prefix}.format",
            Cat.GSTIN,
            f"{title} format",
            St.PASS,
            "Matches the 15-character GSTIN pattern.",
            field=field,
            actual=result.gstin,
        )
    )

    if result.error is GSTINError.STATE_CODE:
        out.add(
            make_check(
                f"{prefix}.state_code",
                Cat.GSTIN,
                f"{title} state code",
                St.FAIL,
                result.message,
                field=field,
                actual=result.state_code,
                explanation="The first two digits of a GSTIN identify the state or UT of registration; "
                "this code does not exist.",
                suggestion="Verify the first two digits of the GSTIN.",
            )
        )
        return out, result

    out.add(
        make_check(
            f"{prefix}.state_code",
            Cat.GSTIN,
            f"{title} state code",
            St.PASS,
            f"State code {result.state_code} = {result.state_name}.",
            field=field,
            actual=result.state_code,
        )
    )

    assert result.gstin is not None  # set whenever the state code could be read
    if result.error is GSTINError.CHECKSUM:
        out.add(
            make_check(
                f"{prefix}.checksum",
                Cat.GSTIN,
                f"{title} checksum",
                St.FAIL,
                f"Checksum error: {result.message}",
                field=field,
                actual=result.gstin[14],
                expected=result.expected_checksum,
                explanation="The GSTIN looks structurally correct, but its last (check) character does "
                "not match the rest. At least one character is wrong.",
                suggestion="Compare the GSTIN character by character with the supplier's registration "
                "and verify it on the GST portal (Search Taxpayer).",
            )
        )
        return out, result

    out.add(
        make_check(
            f"{prefix}.checksum",
            Cat.GSTIN,
            f"{title} checksum",
            St.PASS,
            "Checksum character is correct, so the GSTIN is well-formed. This does not show "
            f"that it is registered or active (registration status: {REGISTRATION_NOT_VERIFIED}).",
            field=field,
        )
    )
    if result.non_default_z:
        out.add(
            make_check(
                f"{prefix}.z_char",
                Cat.GSTIN,
                f"{title} 14th character",
                St.WARNING,
                f"14th character is '{result.gstin[13]}' instead of the usual 'Z'.",
                field=field,
                explanation="Almost all GSTINs have 'Z' in position 14. Other values are rare.",
                suggestion="Verify this GSTIN on the GST portal.",
            )
        )
    return out, result


def _party_checks(
    party: str,
    value: str | None,
    state_codes: dict[str, str],
    from_ocr: bool = False,
    types: GSTINTypeReference = EMPTY_GSTIN_TYPES,
) -> tuple[RuleOutput, GSTINResult]:
    """Classify the GSTIN and validate it for its role.

    - A verified special-type definition that matches decides the checks (exactly one may match).
    - Otherwise the built-in regular checks run unchanged.
    - A match with only unverified or conditional definitions never makes a GSTIN valid: it adds a manual-review
      finding, and turns a regular-structure format failure into manual review (the value may be a special
      registration whose format has not been verified).
    """
    title = f"{party.capitalize()} GSTIN"
    prefix = f"gstin.{party}"
    field = f"{party}_gstin"
    normalized = normalize_gstin(value)
    matches = types.matching(normalized)
    verified = [t for t in matches if t.is_verified]
    if normalized and len(verified) > 1:
        return _ambiguous(prefix, title, field, normalized, verified)
    if normalized and verified:
        return _special_checks(party, prefix, title, field, normalized, verified[0], state_codes)

    out, result = _regular_checks(party, value, state_codes, from_ocr)
    if matches and result.gstin:
        if result.error is GSTINError.FORMAT:
            out.checks = [c for c in out.checks if c.check_id != f"{prefix}.format"]
            out.add(
                make_check(
                    f"{prefix}.format",
                    Cat.GSTIN,
                    f"{title} format",
                    St.MANUAL_REVIEW,
                    f"'{result.gstin}' does not follow the regular GSTIN structure ({result.message}), but it matches "
                    "an unverified special-GSTIN definition, so it was not rejected or accepted automatically.",
                    field=field,
                    actual=result.gstin,
                    explanation="Some registrations (for example TDS deductors, e-commerce operators, UIN holders and "
                    "non-resident taxable persons) may use a different structure. The local definition that "
                    "matched has not been verified against official evidence.",
                    suggestion="Verify this GSTIN on the GST portal (Search Taxpayer) and confirm its "
                    "registration type.",
                )
            )
        out.add(_type_review(prefix, title, field, result.gstin, matches))
    return out, result


def _type_review(
    prefix: str, title: str, field: str, gstin: str, matches: list[GSTINTypeDefinition]
) -> ValidationCheck:
    return make_check(
        f"{prefix}.type",
        Cat.GSTIN,
        f"{title} registration type",
        St.MANUAL_REVIEW,
        f"'{gstin}' matches special-GSTIN definition(s) that are not verified: "
        f"{'; '.join(t.describe() for t in matches)}. Its registration type was not decided.",
        field=field,
        actual=gstin,
        explanation="A registration type is only recognised from a definition verified against official evidence.",
        suggestion="Confirm the registration type of this GSTIN on the GST portal.",
    )


def _ambiguous(
    prefix: str, title: str, field: str, gstin: str, verified: list[GSTINTypeDefinition]
) -> tuple[RuleOutput, GSTINResult]:
    out = RuleOutput()
    message = f"matches several verified special-GSTIN definitions ({'; '.join(t.describe() for t in verified)})"
    out.add(
        make_check(
            f"{prefix}.format",
            Cat.GSTIN,
            f"{title} format",
            St.MANUAL_REVIEW,
            f"'{gstin}' {message}, so its registration type cannot be decided automatically.",
            field=field,
            actual=gstin,
            explanation="Overlapping definitions in the GSTIN type reference make the classification ambiguous.",
            suggestion="Confirm the registration type on the GST portal and correct the overlapping definitions.",
        )
    )
    return out, GSTINResult(gstin, False, GSTINError.FORMAT, f"GSTIN {message}.")


def _special_checks(
    party: str,
    prefix: str,
    title: str,
    field: str,
    gstin: str,
    definition: GSTINTypeDefinition,
    state_codes: dict[str, str],
) -> tuple[RuleOutput, GSTINResult]:
    out = RuleOutput()
    result = validate_special_gstin(gstin, definition, state_codes)
    out.add(
        make_check(
            f"{prefix}.format",
            Cat.GSTIN,
            f"{title} format",
            St.PASS if result.error is not GSTINError.FORMAT else St.FAIL,
            f"Matches the verified {definition.label} GSTIN format ({definition.describe()})."
            if result.error is not GSTINError.FORMAT
            else f"Format error: {result.message}",
            field=field,
            actual=gstin,
        )
    )
    if result.error is GSTINError.FORMAT:
        return out, result
    if definition.state_code_check:
        ok = result.error is not GSTINError.STATE_CODE
        out.add(
            make_check(
                f"{prefix}.state_code",
                Cat.GSTIN,
                f"{title} state code",
                St.PASS if ok else St.FAIL,
                f"State code {result.state_code} = {result.state_name}." if ok else result.message,
                field=field,
                actual=result.state_code,
                explanation=None
                if ok
                else "The verified definition of this registration type requires a state/UT "
                "code in the first two characters; this code does not exist.",
                suggestion=None if ok else "Verify the first two characters of the GSTIN.",
            )
        )
        if not ok:
            return out, result
    if definition.checksum_check:
        ok = result.error is not GSTINError.CHECKSUM
        out.add(
            make_check(
                f"{prefix}.checksum",
                Cat.GSTIN,
                f"{title} checksum",
                St.PASS if ok else St.FAIL,
                "Checksum character is correct. This does not show that the registration exists or is active "
                f"(registration status: {REGISTRATION_NOT_VERIFIED})."
                if ok
                else f"Checksum error: {result.message}",
                field=field,
                expected=None if ok else result.expected_checksum,
                explanation=None if ok else "The last (check) character does not match the rest of the GSTIN.",
                suggestion=None if ok else "Compare the GSTIN character by character with the registration.",
            )
        )
        if not ok:
            return out, result
    roles = " or ".join(sorted(definition.allowed_roles))
    if party in definition.allowed_roles:
        out.add(
            make_check(
                f"{prefix}.type",
                Cat.GSTIN,
                f"{title} registration type",
                St.PASS,
                f"Recognised as a {definition.label} registration from a verified definition "
                f"({definition.describe()}); expected as the {roles}. "
                f"Registration status: {REGISTRATION_NOT_VERIFIED}.",
                field=field,
                actual=TYPE_LABELS[definition.category],
            )
        )
    else:
        out.add(
            make_check(
                f"{prefix}.type",
                Cat.GSTIN,
                f"{title} registration type",
                St.MANUAL_REVIEW,
                f"This is a {definition.label} GSTIN ({definition.describe()}), which the verified definition "
                f"expects only as the {roles}, but it is printed as the {party}.",
                field=field,
                actual=TYPE_LABELS[definition.category],
                explanation="The kind of registration does not fit the role this GSTIN has on the invoice. It may be "
                "a mistake on the invoice, or the parties may have been read the wrong way round.",
                suggestion=f"Confirm the {party}'s GSTIN and which registration it belongs to.",
            )
        )
    return out, result


def check_gstins(
    invoice: InvoiceData,
    state_codes: dict[str, str],
    ocr_fields: set[str] | frozenset[str] = frozenset(),
    gstin_types: GSTINTypeReference = EMPTY_GSTIN_TYPES,
) -> tuple[RuleOutput, GSTINResult, GSTINResult]:
    out = RuleOutput()
    supplier_out, supplier = _party_checks(
        "supplier", invoice.supplier_gstin, state_codes, "supplier_gstin" in ocr_fields, gstin_types
    )
    recipient_out, recipient = _party_checks(
        "recipient", invoice.recipient_gstin, state_codes, "recipient_gstin" in ocr_fields, gstin_types
    )
    if any(r.type_definition is not None or gstin_types.matching(r.gstin) for r in (supplier, recipient)):
        out.assumptions.append(
            f"GSTINs were compared with the local special-GSTIN type dataset version {gstin_types.version} "
            "(not legally authoritative). Only verified definitions can make a special GSTIN valid."
        )
    out.extend(supplier_out)
    out.extend(recipient_out)

    if supplier.gstin and recipient.gstin and supplier.gstin == recipient.gstin:
        out.add(
            make_check(
                "gstin.same_party",
                Cat.GSTIN,
                "Supplier and recipient differ",
                St.WARNING,
                "Supplier and recipient have the same GSTIN.",
                explanation="An invoice is normally issued to a different registered person. "
                "This can indicate an extraction error or a copy-paste mistake.",
                suggestion="Confirm which GSTIN belongs to the supplier and which to the recipient.",
            )
        )
    return out, supplier, recipient
