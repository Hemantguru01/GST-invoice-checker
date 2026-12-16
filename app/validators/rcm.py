"""Reverse-charge (RCM) category checks.

The invoice's own statement decides which way the totals are checked (see calculation.py). This module
only compares that statement with the local RCM category dataset:

- Reverse charge is never inferred from an HSN/SAC code. A category match on an invoice that does not state
  reverse charge is a prompt for a person to review, and the supplier-charged GST is still checked as printed.
- A stated reverse charge always goes to manual review. Even when every line falls inside a verified category
  without listed conditions, the category match alone does not establish that reverse charge applies: the
  applicability conditions (supplier, recipient, the supply itself) are not evaluated. (Phase 3C decision 1.)
- Nothing here is ever a pass or a failure on its own; the findings are manual-review prompts.
"""

from __future__ import annotations

from app.models.invoice import InvoiceData
from app.models.validation import CheckCategory as Cat
from app.models.validation import CheckStatus as St
from app.services.rcm_reference import MatchKind, RCMMatch, RCMReference
from app.validators.base import RuleOutput, make_check

_MAX_LISTED = 5


def _confirmed(match: RCMMatch) -> bool:
    return match.kind is MatchKind.DEFINITE and match.category.is_verified and match.category.unconditional


def _describe(matches: list[RCMMatch]) -> str:
    parts = []
    for m in matches[:_MAX_LISTED]:
        note = "" if m.kind is MatchKind.DEFINITE else ", possible match only"
        conditions = f"; conditions: {'; '.join(m.category.conditions)}" if m.category.conditions else ""
        parts.append(f"line {m.line} (code {m.code}): {m.category.label()}{note}{conditions}")
    if len(matches) > _MAX_LISTED:
        parts.append(f"and {len(matches) - _MAX_LISTED} more")
    return "; ".join(parts)


def _uncertainty(matches: list[RCMMatch]) -> str:
    reasons = []
    if any(not m.category.is_verified for m in matches):
        reasons.append("not every matching category is verified against an official notification")
    if any(m.category.conditions for m in matches):
        reasons.append("the category applies only under conditions the tool cannot check")
    if any(m.kind is MatchKind.POSSIBLE for m in matches):
        reasons.append("the invoice code or date is not specific enough for a definite match")
    return "; ".join(reasons)


def check_reverse_charge(invoice: InvoiceData, reference: RCMReference) -> RuleOutput:
    out = RuleOutput()
    matches = [
        m
        for line, item in enumerate(invoice.line_items, start=1)
        for m in reference.matches(line, item.hsn_sac, invoice.invoice_date)
    ]
    if reference.categories and (invoice.reverse_charge or matches):
        out.assumptions.append(
            f"Reverse-charge categories were compared with the local RCM dataset version {reference.version} "
            f"({reference.verified_count} verified categories; not legally authoritative). A category match is "
            "a prompt for review, never proof that reverse charge applies."
        )
    if invoice.reverse_charge:
        _stated(invoice, reference, matches, out)
    elif matches:
        _not_stated(invoice, matches, out)
    return out


def _stated(invoice: InvoiceData, reference: RCMReference, matches: list[RCMMatch], out: RuleOutput) -> None:
    lines = range(1, len(invoice.line_items) + 1)
    confirmed_lines = {m.line for m in matches if _confirmed(m)}
    all_lines_match = bool(invoice.line_items) and all(line in confirmed_lines for line in lines)
    message = (
        "The invoice states that tax is payable on reverse charge. Whether reverse charge applies to this supply "
        "was not verified; the totals were checked on the basis the invoice states."
    )
    explanation = (
        "Under reverse charge the recipient, not the supplier, pays the GST. Whether a supply falls under "
        "reverse charge depends on the goods or services and on the parties; the tool has no verified "
        "reverse-charge data to decide it."
    )
    if all_lines_match:
        confirming = [m for m in matches if _confirmed(m)]
        message += (
            " Every line matches a verified reverse-charge category without listed conditions in the local "
            f"dataset (version {reference.version}): {_describe(confirming)}."
        )
        explanation = (
            "Under reverse charge the recipient, not the supplier, pays the GST. A matching category does not by "
            "itself establish that reverse charge applies: the supplier, the recipient and the other "
            "applicability conditions are not evaluated by the tool, so a person must confirm it."
        )
    elif matches:
        message += f" Reverse-charge categories in the local dataset that may apply: {_describe(matches)}."
        explanation = (
            "Under reverse charge the recipient, not the supplier, pays the GST. The matching categories cannot "
            f"confirm it automatically because {_uncertainty(matches) or 'not every line is covered'}."
        )
        if confirmed_lines:
            uncovered = [str(line) for line in lines if line not in confirmed_lines]
            explanation += f" Lines not covered by a verified category without conditions: {', '.join(uncovered)}."
    elif reference.categories:
        message += f" No category in the local RCM dataset (version {reference.version}) matches the invoice codes."
    out.add(
        make_check(
            "supply.reverse_charge",
            Cat.SUPPLY,
            "Reverse charge",
            St.MANUAL_REVIEW,
            message,
            field="reverse_charge",
            actual="Yes",
            explanation=explanation,
            suggestion="Confirm that reverse charge applies to this supply and that the recipient pays the tax.",
        )
    )


def _not_stated(invoice: InvoiceData, matches: list[RCMMatch], out: RuleOutput) -> None:
    stated = (
        "states that tax is not payable on reverse charge"
        if invoice.reverse_charge is False
        else "does not state whether tax is payable on reverse charge"
    )
    out.add(
        make_check(
            "supply.rcm_category",
            Cat.SUPPLY,
            "Reverse-charge category",
            St.MANUAL_REVIEW,
            f"The local RCM dataset lists reverse-charge categories for codes on this invoice, but the invoice "
            f"{stated}: {_describe(matches)}. Reverse charge was not inferred from the codes; the GST charged by "
            "the supplier was checked as printed.",
            field="reverse_charge",
            actual={True: "Yes", False: "No", None: "Not stated"}[invoice.reverse_charge],
            explanation="Whether reverse charge applies depends on the supplier, the recipient and the conditions "
            "of the category, not only on the HSN/SAC code.",
            suggestion="Confirm whether reverse charge applies to this supply.",
        )
    )
