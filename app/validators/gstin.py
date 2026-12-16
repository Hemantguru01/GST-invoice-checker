"""GSTIN validation: presence, format, state code and checksum.

GSTIN layout (15 characters):
    1-2   state code (numeric)
    3-12  PAN of the taxpayer (5 letters, 4 digits, 1 letter)
    13    entity number for the same PAN in the state (1-9, A-Z)
    14    'Z' by default
    15    checksum character (base-36 Luhn mod N)

Only this regular structure is built in. Special registrations (TDS, e-commerce TCS, UIN, non-resident) are
recognised only through verified definitions in data/reference/gstin_types.json (see validate_special_gstin).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from app.services.gstin_types import GSTINType, GSTINTypeDefinition

CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_FORMAT_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z][0-9A-Z][0-9A-Z]$")


class GSTINError(str, Enum):
    MISSING = "missing"
    LENGTH = "length"
    FORMAT = "format"
    STATE_CODE = "state_code"
    CHECKSUM = "checksum"


@dataclass
class GSTINResult:
    gstin: str | None
    is_valid: bool
    error: GSTINError | None = None
    message: str = ""
    state_code: str | None = None
    state_name: str | None = None
    pan: str | None = None
    expected_checksum: str | None = None
    non_default_z: bool = False
    # REGULAR only for the standard structure with 'Z' in position 14; a special type only when a verified
    # definition matched; UNKNOWN otherwise (including the regular structure with another 14th character).
    gstin_type: GSTINType = GSTINType.UNKNOWN
    type_definition: GSTINTypeDefinition | None = None


def normalize_gstin(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"[\s\-]", "", value).upper()
    return cleaned or None


def compute_checksum(first_14: str) -> str:
    """Checksum character for the first 14 characters of a GSTIN."""
    total = 0
    for index, char in enumerate(first_14):
        value = CHARSET.index(char)
        product = value * (2 if index % 2 else 1)
        total += product // 36 + product % 36
    return CHARSET[(36 - total % 36) % 36]


def validate_gstin(value: str | None, state_codes: dict[str, str]) -> GSTINResult:
    gstin = normalize_gstin(value)
    if not gstin:
        return GSTINResult(None, False, GSTINError.MISSING, "GSTIN is missing.")
    if len(gstin) != 15:
        return GSTINResult(gstin, False, GSTINError.LENGTH, f"GSTIN must be 15 characters; found {len(gstin)}.")
    if not _FORMAT_RE.match(gstin):
        return GSTINResult(gstin, False, GSTINError.FORMAT, _describe_format_problem(gstin))

    state_code = gstin[:2]
    state_name = state_codes.get(state_code)
    if state_name is None:
        return GSTINResult(
            gstin,
            False,
            GSTINError.STATE_CODE,
            f"State code '{state_code}' is not a recognised GST state/UT code.",
            state_code=state_code,
            pan=gstin[2:12],
        )

    expected = compute_checksum(gstin[:14])
    if expected != gstin[14]:
        return GSTINResult(
            gstin,
            False,
            GSTINError.CHECKSUM,
            f"Checksum mismatch: the last character is '{gstin[14]}' but the first 14 "
            f"characters produce '{expected}'. The format is correct, so this usually means "
            "a typing or OCR error in one of the characters.",
            state_code=state_code,
            state_name=state_name,
            pan=gstin[2:12],
            expected_checksum=expected,
        )

    return GSTINResult(
        gstin,
        True,
        message=f"Valid format, state code ({state_code} - {state_name}) and checksum.",
        state_code=state_code,
        state_name=state_name,
        pan=gstin[2:12],
        non_default_z=gstin[13] != "Z",
        gstin_type=GSTINType.REGULAR if gstin[13] == "Z" else GSTINType.UNKNOWN,
    )


def validate_special_gstin(gstin: str, definition: GSTINTypeDefinition, state_codes: dict[str, str]) -> GSTINResult:
    """Validate a value that matched a special type definition, applying only the checks the definition
    requires (state code and/or checksum). The caller decides whether the definition may be relied on."""
    state_code = gstin[:2] if definition.state_code_check else None
    state_name = None
    if definition.state_code_check:
        state_name = state_codes.get(gstin[:2])
        if state_name is None:
            return GSTINResult(
                gstin,
                False,
                GSTINError.STATE_CODE,
                f"State code '{gstin[:2]}' is not a recognised GST state/UT code.",
                state_code=state_code,
                gstin_type=definition.category,
                type_definition=definition,
            )
    if definition.checksum_check:
        if not gstin.isalnum():
            return GSTINResult(
                gstin,
                False,
                GSTINError.FORMAT,
                "GSTIN contains characters other than letters and digits.",
                gstin_type=definition.category,
                type_definition=definition,
            )
        expected = compute_checksum(gstin[:14])
        if expected != gstin[14]:
            return GSTINResult(
                gstin,
                False,
                GSTINError.CHECKSUM,
                f"Checksum mismatch: the last character is '{gstin[14]}' but the first 14 characters produce "
                f"'{expected}'.",
                state_code=state_code,
                state_name=state_name,
                expected_checksum=expected,
                gstin_type=definition.category,
                type_definition=definition,
            )
    checks = [
        c for c, on in (("state code", definition.state_code_check), ("checksum", definition.checksum_check)) if on
    ]
    return GSTINResult(
        gstin,
        True,
        message=f"Matches the verified {definition.label} format ({definition.id})"
        + (f"; {' and '.join(checks)} correct." if checks else "."),
        state_code=state_code,
        state_name=state_name,
        gstin_type=definition.category,
        type_definition=definition,
    )


def _describe_format_problem(gstin: str) -> str:
    if not gstin.isalnum():
        return "GSTIN contains characters other than letters and digits."
    if not gstin[:2].isdigit():
        return "First two characters (state code) must be digits."
    pan = gstin[2:12]
    if not re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", pan):
        return f"Characters 3-12 ('{pan}') do not follow the PAN pattern AAAAA9999A."
    if gstin[12] == "0":
        return "13th character (entity number) cannot be 0."
    return "GSTIN does not match the standard 15-character pattern."
