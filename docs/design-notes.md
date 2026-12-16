# Design notes

## Principles

1. **Deterministic rules decide; the LLM only explains.** Every `CheckStatus` and the overall status come from `app/validators`. The agent lets the LLM rewrite only the `explanation` and `suggestion` text, and only for check IDs that already exist.
2. **Never fabricate.** The parser leaves unknown fields as `None`. LLM-proposed extraction values are accepted only when they appear verbatim in the document text (`app/agent/llm_extraction.py::is_grounded`), and they are then marked uncertain.
3. **Uncertainty is a first-class result.** `MANUAL_REVIEW` is used when the tool cannot verify something: a reference rate that is not verified against an official notification, an invoice date outside every listed rate period or close to a rate change, an unknown or special supply type, a stated reverse charge, printed cess or TCS, and uncertain OCR values.
4. **Reference data is versioned and labelled.** Rates, reverse-charge categories and special GSTIN formats live in JSON with a version, source, legal-status note and a verification status per entry, never in code.
5. **Only verified data decides.** A reference entry can produce a PASS or FAIL only when it names the official notification it was checked against. Anything else can only ask a person to look.

## LLM guardrails (`app/agent/invoice_agent.py`)

- Only the findings are sent to the LLM, not the raw document.
- Responses must match a JSON schema (structured output).
- Items with unknown `check_id`s are ignored.
- `guard_text` rejects any explanation that:
  - contains a number not present in that finding's own text (so the LLM cannot invent rates or amounts), or
  - claims the invoice is "compliant", "approved for filing" or "ready to file".
- Rejected text is replaced by the rule-based explanation, and the count of rejections is reported in `llm_note`.
- Any `LLMError` (authentication, rate limit, network, refusal, truncation, invalid JSON) falls back to the rule-based explanations.

## Extraction pipeline

```
bytes → file_service.validate_upload (magic bytes, size, decode)
      → document_reader.read_document
            PDF: per page, PyMuPDF words → lines (column gaps become double spaces)
                 if the page has < 40 chars of text → render at 200 dpi → OCR
            image: OCR (upscaled when small)
      → invoice_parser.InvoiceParser (labels, sections, item table)
      → [optional] llm_extraction.fill_missing_fields (grounded)
      → enforce_value_limits (negative or implausibly large values are dropped and recorded)
      → ExtractionResult (missing_fields, uncertain_fields, rejected_values, field_sources)
```

A new `InvoiceParser` is created for each document because it holds per-document state and extractions run in parallel threads. Dropped values are listed in `rejected_values` and reported as `MANUAL_REVIEW` until someone supplies a value.

## Reference data

Three files in `data/reference/` share the same verification fields (`verification_status`, `notification_ref`, `source_url`, `verified_by`, `verified_on`):

| File | Content | Shipped state |
|---|---|---|
| `hsn_sac_rates.json` (schema v3) | Rate periods per HSN/SAC code | 22 entries, all `unverified` |
| `rcm_categories.json` (schema v1) | Reverse-charge categories by code prefix, with conditions | Empty |
| `gstin_types.json` (schema v1) | Special GSTIN formats (TDS, TCS, UIN, non-resident) and their allowed roles | Empty |

- `verified` and `conditional` entries must carry `notification_ref`, an https `source_url` and `verified_on`. A file that breaks this, has overlapping periods, or starts before 1 July 2017 is refused as a whole (`ReferenceDataError`) instead of being partly trusted.
- Datasets marked `test_only` (such as `tests/fixtures/hsn_sac_rates.test.json`) cannot be loaded by the application.

**How a rate is resolved** (`HSNReference.resolve`): the longest listed prefix of the code is chosen first, then the period covering the invoice date. If that code has no period for the date, a shorter heading is *not* used instead. The outcome is one of:

| Outcome | Rate check |
|---|---|
| `found`, entry `verified` | PASS on a match, FAIL on a mismatch |
| `found`, entry `conditional` or `unverified` | `MANUAL_REVIEW`, whether or not the rates match |
| `not_in_dataset`, `no_period_for_date`, `date_unknown` | `MANUAL_REVIEW` |
| `near_rate_change` (within `RATE_CHANGE_REVIEW_DAYS`, 30 by default) | `MANUAL_REVIEW` |

On an export, SEZ or LUT invoice a mismatch is also `MANUAL_REVIEW`, because the supply may be zero-rated. Since no shipped entry is verified, every rate check currently ends in manual review, so an invoice with HSN/SAC codes cannot reach `VALID`. That is intended.

## GSTIN types

The regular structure (with `Z` in position 14) is built into `app/validators/gstin.py`. Special registrations are recognised only from `gstin_types.json`:

- **One verified definition matches:** that definition decides whether the state code and checksum apply, and whether the registration fits the party's role. An unexpected role goes to manual review.
- **Several verified definitions match:** ambiguous, so manual review.
- **Only unverified definitions match:** never accepted. A format failure becomes manual review.
- **Nothing matches:** the regular checks apply unchanged.

A GSTIN read by OCR that fails, but would be valid with one commonly confused character changed (O/0, I/1, S/5, B/8, Z/2, G/6), goes to manual review with the alternative shown. The value is never changed automatically. Registration status is always reported as not verified.

## Supply type

`supplier GSTIN state code == place-of-supply state code` → intra-state (CGST + SGST); otherwise inter-state (IGST). If either side is unknown, the tool infers the supply type from the taxes charged, reports it as `MANUAL_REVIEW`, and records the inference under assumptions.

Exports (place of supply 96), other territory (97), and SEZ, deemed-export, LUT or bond wording are classified as *special*. The tax type and amounts are then not checked, and the supply goes to manual review. A recipient registered in a different state from the place of supply also goes to manual review.

## Reverse charge

The invoice's own statement decides how totals are checked (`app/validators/rcm.py`, `_reverse_charge_total`). Reverse charge is never inferred from an HSN/SAC code.

- **Stated:** always `MANUAL_REVIEW`. A matching category, even a verified one covering every line, does not prove that reverse charge applies, because conditions about the parties and the supply are not evaluated.
- **Not stated, but a category matches:** a prompt for review only. The GST charged is still checked as printed.
- **Totals:** when reverse charge is stated, the total is expected to exclude GST. A total that includes the GST is a WARNING. A total that fits neither reading is a FAIL.

## Tax amount and invoice total checks

All tax and total checks use one set of recomputed figures (`ExpectedAmounts` in `app/validators/calculation.py`), so the expected values and differences in a report always come from the same source.

- Taxable base = Σ line taxable values as printed (less an invoice-level discount, if any). Quantity × price errors are reported by their own check and are not corrected here.
- Line rate = the rate printed on the line. If none is printed, a reference rate is used only from a **verified** entry that is clearly in force on the invoice date, and this is recorded as an assumption. The rate is **never derived from the tax charged**: comparing the tax with a rate worked back from that same tax would always pass. Without a usable rate, or with one invoice-level discount across lines at different rates, the tax check goes to manual review.
- Expected CGST = expected SGST = round(Σ taxable × rate ÷ 2), and expected total GST = CGST + SGST. For inter-state supplies, IGST = round(Σ taxable × rate).
- Two invoice-total checks, each labelled with its formula:
  - `calc.invoice_total` (*vs printed components*): printed taxable value + printed CGST/SGST/IGST + printed cess and TCS + round-off.
  - `calc.invoice_total_expected` (*vs expected GST*): taxable base + expected GST + printed cess and TCS + round-off.
- Cess and TCS are added as printed and reported as `MANUAL_REVIEW`. They are never recomputed, because there is no verified cess schedule.

  Example (the audited sample): taxable ₹1,07,000; expected CGST and SGST ₹6,780 each; printed SGST ₹6,700. The printed components add up to ₹1,20,480 and the expected total is ₹1,20,560, so both checks fail against the printed total of ₹1,25,000, each with its own difference.

Differences up to `ROUNDING_TOLERANCE` (₹1 by default) pass and are labelled as rounding. Special supplies (exports, SEZ, LUT) skip the domestic tax checks and go to manual review.

## Invoice numbers

`app/utils/invoice_number.py` keeps three forms apart:

- **raw**: exactly as printed; stored for audit and never changed.
- **display**: whitespace tidied around `/` and `-`.
- **key**: upper case, spaces removed, dash variants turned into `-`, and `/` and `-` kept.

The key is used for the Rule 46 format check and for duplicate detection: same supplier GSTIN, same key, and the same financial year (or an unknown one). An invoice counts from the moment it is uploaded. A match is a WARNING; records are never merged. OCR word-space restoration skips tokens containing digits or separators, and the parser reads the invoice number from the unmodified OCR text.

## Corrections and audit trail

A correction sent to `POST /invoices/{id}/validate` is merged with the stored data: fields the client sends win, including explicit nulls, and fields it leaves out keep their values. Changed fields are marked as user-supplied. Corrections that are negative (round-off excepted), too large or over-precise are refused with **422** instead of being clipped.

The extraction made at upload is stored once and never updated, and each correction is saved as a field-by-field list of old and new values. The trail records what changed and when, not who, because there are no user accounts. Deleting an invoice, or its retention period ending, also removes its correction history.

## Untrusted text in the dashboard

Findings and explanations can contain words from an uploaded invoice or from the LLM, so `frontend/safe_text.py` escapes them before they reach Markdown or HTML. The dashboard sends the API key only to the server named by `API_BASE_URL` (same scheme, host and port) and does not follow redirects.
