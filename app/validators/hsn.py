"""HSN/SAC code and GST-rate checks against the local reference dataset."""

from __future__ import annotations

from decimal import Decimal

from app.models.invoice import InvoiceData, LineItem
from app.models.validation import CheckCategory as Cat
from app.models.validation import CheckStatus as St
from app.models.validation import Severity
from app.services.reference_data import (
    GST_START,
    HSNEntry,
    HSNReference,
    RateResolution,
    ResolutionStatus,
    VerificationStatus,
)
from app.validators.base import RuleOutput, make_check

# Place-of-supply codes that mean the supply leaves the domestic intra/inter-state scheme.
SPECIAL_POS_CODES = {"96": "export (other country)", "97": "other territory"}


def is_special_supply(invoice: InvoiceData) -> bool:
    return bool(invoice.supply_indicators) or invoice.place_of_supply_code in SPECIAL_POS_CODES


# Slabs that have existed under GST (including pre-September-2025 slabs and special rates).
KNOWN_SLABS = {Decimal(x) for x in ("0", "0.1", "0.25", "1.5", "3", "5", "6", "12", "18", "28", "40")}


def code_format_problem(code: str) -> str | None:
    if not code.isdigit():
        return "HSN/SAC codes contain digits only."
    if code.startswith("99"):
        if len(code) not in (4, 6):
            return "SAC codes (starting with 99) should have 4 or 6 digits."
        return None
    if len(code) not in (2, 4, 6, 8):
        return "HSN codes should have 2, 4, 6 or 8 digits."
    return None


def applied_rate(item: LineItem, invoice: InvoiceData) -> tuple[Decimal | None, str | None]:
    """Rate printed on the line or, for single-line invoices, derived from the tax amounts."""
    if item.gst_rate is not None:
        return item.gst_rate, "printed on the invoice line"
    if len(invoice.line_items) == 1 and invoice.taxable_value:
        taxes = [t for t in (invoice.cgst, invoice.sgst, invoice.igst) if t is not None]
        if taxes:
            derived = (sum(taxes, Decimal(0)) / invoice.taxable_value * 100).quantize(Decimal("0.01"))
            for slab in KNOWN_SLABS:
                if abs(derived - slab) <= Decimal("0.05"):
                    return slab, "derived from the tax amounts (no rate printed)"
            return derived, "derived from the tax amounts (no rate printed)"
    return None, None


def check_hsn(invoice: InvoiceData, reference: HSNReference, review_days: int = 30) -> RuleOutput:
    out = RuleOutput()
    out.assumptions.append(
        f"GST rates are compared with the local reference dataset version {reference.version} "
        f"(effective {reference.effective_from.isoformat()}), which is not legally authoritative."
    )

    for index, item in enumerate(invoice.line_items, start=1):
        prefix = f"hsn.line{index}"
        name = f"Line {index}"
        desc = item.description or "item"

        if not item.hsn_sac:
            out.add(
                make_check(
                    f"{prefix}.code",
                    Cat.HSN,
                    f"{name} HSN/SAC code",
                    St.MISSING,
                    f"No HSN/SAC code found for line {index} ({desc}).",
                    severity=Severity.WARNING,
                    field="line_items.hsn_sac",
                    explanation="HSN/SAC codes are mandatory on B2B invoices (4 digits up to ₹5 crore "
                    "turnover, 6 digits above). They may be optional on some B2C invoices.",
                    suggestion="Add the correct HSN (goods) or SAC (services) code for this item.",
                )
            )
            continue

        code = item.hsn_sac.strip()
        problem = code_format_problem(code)
        if problem:
            out.add(
                make_check(
                    f"{prefix}.code",
                    Cat.HSN,
                    f"{name} HSN/SAC code",
                    St.FAIL,
                    f"'{code}' is not a valid HSN/SAC code: {problem}",
                    field="line_items.hsn_sac",
                    actual=code,
                    explanation="The code does not follow the HSN/SAC numbering structure.",
                    suggestion="Look up the correct code in the CBIC HSN/SAC directory.",
                )
            )
            continue

        resolution = reference.resolve(code, invoice.invoice_date, review_days)
        entry = resolution.entry
        if resolution.status is ResolutionStatus.NOT_IN_DATASET or entry is None:
            out.add(
                make_check(
                    f"{prefix}.code",
                    Cat.HSN,
                    f"{name} HSN/SAC code",
                    St.MANUAL_REVIEW,
                    f"Code {code} is not in the local reference dataset; its GST rate was not verified.",
                    field="line_items.hsn_sac",
                    actual=code,
                    explanation="The tool only knows the codes in its reference file. An unknown code is "
                    "not necessarily wrong, but its GST rate was not verified.",
                    suggestion="Verify the code and its rate on the CBIC website, and add it to "
                    "data/reference/hsn_sac_rates.json after verification.",
                )
            )
            continue

        out.add(
            make_check(
                f"{prefix}.code",
                Cat.HSN,
                f"{name} HSN/SAC code",
                St.PASS,
                f"{code} found in reference data ({entry.code}: {entry.description}).",
                field="line_items.hsn_sac",
                actual=code,
            )
        )
        out.extend(_rate_check(prefix, name, item, invoice, resolution, entry, reference, review_days))
    return out


def _expected_text(entry: HSNEntry, reference: HSNReference) -> str:
    effective = entry.effective_from or reference.effective_from
    period = f"effective {effective.isoformat()}"
    if entry.effective_to is not None:
        period += f" to {entry.effective_to.isoformat()}"
    return (
        f"{entry.gst_rate}% (reference {entry.code}, verification: {entry.status.value}, {period}, "
        f"notification: {entry.notification_ref or 'not linked'})"
    )


def _date_problem(
    resolution: RateResolution, entry: HSNEntry, invoice: InvoiceData, review_days: int
) -> tuple[str, str] | None:
    """Message and explanation when the reference cannot give one rate for the invoice date."""
    if resolution.status is ResolutionStatus.NO_PERIOD_FOR_DATE:
        first = resolution.periods[0].effective_from if resolution.periods else entry.effective_from
        assert invoice.invoice_date is not None  # NO_PERIOD_FOR_DATE is only returned for a known date
        if first is not None and invoice.invoice_date < first:
            message = (
                f"Invoice is dated before this reference entry's effective date ({first.isoformat()}); "
                "the applicable rate may differ."
            )
        else:
            message = (
                f"The reference data has no rate period for {resolution.code} that covers the invoice date "
                f"({invoice.invoice_date.isoformat()}); the applicable rate was not checked."
            )
        return message, (
            "GST rates changed over time (notably on 22 September 2025). The reference data only describes "
            "the rate periods it lists, and a shorter heading is not used as a substitute."
        )
    if resolution.status is ResolutionStatus.DATE_UNKNOWN:
        rates = ", ".join(sorted({f"{p.gst_rate}%" for p in resolution.periods}))
        return (
            f"The invoice date is not known and the reference data lists different rates over time for "
            f"{resolution.code} ({rates}); the applicable rate was not checked.",
            "Which rate applies depends on the date of the supply.",
        )
    if resolution.status is ResolutionStatus.NEAR_RATE_CHANGE and resolution.neighbour is not None:
        other = resolution.neighbour
        change = max(p.effective_from or GST_START for p in (entry, other))
        return (
            f"The invoice date is within {review_days} days of a rate change for {resolution.code} in the "
            f"reference data ({other.gst_rate}% and {entry.gst_rate}%, change on {change}); the applicable rate "
            "was not decided automatically.",
            "When a rate changes, the rate that applies can depend on when the goods or services were "
            "supplied, invoiced and paid for, not only on the invoice date. The review window is a setting "
            "of this tool (RATE_CHANGE_REVIEW_DAYS), not a legal period.",
        )
    return None


def _rate_check(
    prefix: str,
    name: str,
    item: LineItem,
    invoice: InvoiceData,
    resolution: RateResolution,
    entry: HSNEntry,
    reference: HSNReference,
    review_days: int,
) -> RuleOutput:
    out = RuleOutput()
    rate, rate_source = applied_rate(item, invoice)
    check_id = f"{prefix}.rate"
    title = f"{name} GST rate"
    expected = _expected_text(entry, reference)

    if rate is None:
        out.add(
            make_check(
                check_id,
                Cat.HSN,
                title,
                St.MANUAL_REVIEW,
                "No GST rate is printed for this line and it cannot be derived reliably.",
                field="line_items.gst_rate",
                expected=expected,
                explanation="Without a per-line rate the applied rate cannot be compared with the reference.",
                suggestion="Confirm the rate charged on this line.",
            )
        )
        return out
    if rate not in KNOWN_SLABS:
        out.add(
            make_check(
                f"{prefix}.slab",
                Cat.HSN,
                f"{name} rate slab",
                St.WARNING,
                f"Rate {rate}% ({rate_source}) is not a standard GST slab.",
                field="line_items.gst_rate",
                actual=f"{rate}%",
                explanation="GST is levied at fixed slab rates. An unusual rate often means a calculation "
                "or reading error.",
                suggestion="Check the rate and tax amounts on the invoice.",
            )
        )

    problem = _date_problem(resolution, entry, invoice, review_days)
    if problem is not None:
        message, explanation = problem
        out.add(
            make_check(
                check_id,
                Cat.HSN,
                title,
                St.MANUAL_REVIEW,
                message,
                field="line_items.gst_rate",
                expected=expected,
                actual=f"{rate}%",
                explanation=explanation,
                suggestion="Check the rate that applied on the invoice date in the relevant CBIC notification.",
            )
        )
        return out

    matches = rate == entry.gst_rate
    if is_special_supply(invoice) and not matches:
        out.add(
            make_check(
                check_id,
                Cat.HSN,
                title,
                St.MANUAL_REVIEW,
                f"Applied rate {rate}% ({rate_source}) differs from the domestic reference rate {entry.gst_rate}%, "
                "but the invoice is marked as an export / SEZ / LUT supply, which may be zero-rated.",
                field="line_items.gst_rate",
                expected=expected,
                actual=f"{rate}%",
                explanation="Zero-rated supplies (exports, supplies to SEZ units) can legitimately show 0% or "
                "be made without payment of tax under a LUT or bond. The domestic rate does not apply "
                "automatically.",
                suggestion="Confirm the zero-rating conditions (LUT/bond, SEZ authorisation, proof of export).",
            )
        )
        return out
    if not entry.is_verified:
        # Only an entry checked against a named official notification may decide PASS or FAIL.
        why = (
            "is marked conditional (low-confidence): the rate depends on conditions the tool cannot see"
            if entry.status is VerificationStatus.CONDITIONAL
            else "has not been verified against an official notification"
        )
        note = f" Note: {entry.notes}" if entry.notes else ""
        out.add(
            make_check(
                check_id,
                Cat.HSN,
                title,
                St.MANUAL_REVIEW,
                f"Applied rate {rate}% ({rate_source}) {'matches' if matches else 'differs from'} the "
                f"reference rate {entry.gst_rate}%, but this reference entry {why}.{note}",
                field="line_items.gst_rate",
                expected=expected,
                actual=f"{rate}%",
                explanation="The tool decides a rate automatically only from reference entries verified "
                "against an official CBIC / Gazette notification. This one is not, so the result is "
                "not treated as a pass or a failure.",
                suggestion="Confirm the applicable rate in the CBIC rate notification for this code.",
            )
        )
    elif matches:
        out.add(
            make_check(
                check_id,
                Cat.HSN,
                title,
                St.PASS,
                f"Applied rate {rate}% ({rate_source}) matches the local reference rate "
                f"(dataset {reference.version}, not legally authoritative).",
                field="line_items.gst_rate",
                expected=expected,
                actual=f"{rate}%",
            )
        )
    else:
        out.add(
            make_check(
                check_id,
                Cat.HSN,
                title,
                St.FAIL,
                f"Applied rate {rate}% ({rate_source}) does not match the reference rate {entry.gst_rate}% "
                f"for {entry.code} ({entry.description}).",
                field="line_items.gst_rate",
                expected=expected,
                actual=f"{rate}%",
                explanation="Charging the wrong rate leads to short or excess payment of tax, and the "
                "buyer's input tax credit may be disputed. A specific exemption or "
                "notification could justify a different rate.",
                suggestion=f"Confirm whether {entry.gst_rate}% applies; if so, ask the supplier for a "
                "corrected invoice or credit/debit note. If an exemption applies, document it.",
            )
        )
    return out
