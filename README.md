# GST Invoice Checker Agent

An AI-assisted validation tool for Indian GST invoices. Upload a PDF or image invoice; the system extracts its fields with OCR, runs deterministic GST checks (GSTIN, HSN/SAC rates, tax arithmetic, place of supply), and produces a structured report with plain-language explanations and suggested corrections.

> **Disclaimer.** This is an assistance tool, not a substitute for review by a qualified GST practitioner or chartered accountant. A `VALID` result means *all automated checks passed*. It does **not** certify that an invoice is GST-compliant or approved for filing. GST rates come from a local sample dataset that is **not legally authoritative**.

> **Project status.** The checks in this repository are deterministic and run on synthetic test data. **No GST rate, exemption, nil-rated treatment, reverse-charge category or special GSTIN type is verified.** Every one of the 22 sample rate rows is `unverified`, and the reverse-charge and special-GSTIN files ship empty, so every rate check ends in manual review. The Phase 3E research plan and the Phase 3F data-model design are **unapproved research and design drafts**. They are **excluded from this release**. They are not implemented, no CA has signed them off, and nothing in them is legal advice or approved data. This project has not been deployed. The CI workflow, which also builds and smoke-tests the Docker image, first passed on GitHub on 16 December 2026; see [the latest runs](https://github.com/Hemantguru01/GST-invoice-checker/actions) for the current state. A passing build shows that the software works as tested, not that any GST rate or rule is verified.

---

## Problem statement

Small businesses in India receive many purchase invoices and need them to be correct before claiming input tax credit (ITC). Common problems include:

- GSTINs with typos or OCR errors, which make the ITC claim fail.
- The wrong GST rate for an HSN/SAC code.
- IGST charged on an intra-state supply, or CGST/SGST on an inter-state one.
- Arithmetic errors in line totals, tax amounts or the invoice total.
- Mandatory fields that are missing, such as the invoice number, HSN code or place of supply.

Checking all of this by hand is slow and easy to get wrong. This project automates the mechanical checks and explains the results in simple language. It also says clearly which items still need a human to verify them.

## Features

| Area | What it does |
|---|---|
| **Upload** | PDF, PNG and JPG files up to 10 MB. Files are checked by their magic bytes (not the extension), corrupted or password-protected files are rejected, and every file is stored under a server-generated UUID name. |
| **Extraction** | Uses the PDF text layer when it exists and falls back to OCR for scans and images. Every result states which one was used (`method_label`, `ocr_used`, `ocr_pages`), so digital text is never presented as OCR or the reverse. The parser maps item-table columns from the table header (quantity, price, discount, taxable value, GST %), follows tables across pages, adds up per-rate CGST/SGST/IGST and cess rows, and reads invoice-level discounts, cess, TCS and an explicit reverse-charge statement (`Reverse Charge (Y/N): N`, `Tax payable on reverse charge: Yes`; a bare mention or a contradiction is left blank). Fields it cannot find stay **missing** and are never guessed. Low-confidence OCR values and rows that do not match the header are marked **uncertain** and go to manual review. |
| **Invoice numbers** | Numbers with spaces, slashes and hyphens (`INV / 2026 / 001`, `GST 001`) are read in full. The original is kept as printed (`invoice_number_raw`); only spacing around separators is tidied for display (`INV/2026/001`). A comparison key (upper case, spaces removed, `/` and `-` kept) is used to flag **possible duplicates** from the same supplier in the same financial year. Records are never merged. |
| **AI-assisted extraction (optional)** | An LLM may fill fields the parser missed. Each value must appear **verbatim in the document text** or it is discarded, so the LLM cannot introduce data. Accepted values are marked uncertain and sent to manual review. |
| **GSTIN validation** | Checks presence, length/format (state code + PAN + entity code + `Z` + checksum), the state/UT code, and the base-36 checksum. **Format errors and checksum errors are reported as separate checks.** **Classification:** a GSTIN with the regular structure and `Z` in position 14 is *regular*. Special registrations (TDS deductor, e-commerce operator (TCS), UIN holder, non-resident taxable person) are recognised **only** from verified definitions in `data/reference/gstin_types.json`, which also say which checks apply (state code, checksum) and in which role (supplier or recipient) the registration is expected; a special GSTIN in an unexpected role goes to manual review. A value matching only an unverified definition goes to manual review and is never accepted; two matching verified definitions are ambiguous and go to manual review; anything else keeps the existing format error. The shipped definitions file is empty, so today only regular GSTINs are accepted, exactly as before. |
| **HSN/SAC & rates** | Looks up codes against a versioned reference file (schema v3: rate periods per code, each with a verification status) using longest-prefix matching, and picks the rate period in force on the invoice date. It flags missing, malformed and unknown codes. **Only entries verified against a named official notification can make a rate check PASS or FAIL**; unverified and conditional entries, dates outside every rate period, unknown dates when the rate changed, and dates near a rate change all go to **manual review**. |
| **Tax calculations** | Checks quantity × price (less any line discount), the sum of line values (less any invoice discount), the supply type, the tax head charged, CGST = SGST, the expected CGST/SGST/IGST, total tax and round-off. The invoice total is checked **twice, as two separately labelled checks**: *Invoice total vs printed components* (does the printed total equal the printed taxable value + printed GST?) and *Invoice total vs expected GST* (does it equal the taxable value + GST recomputed from line values and rates, the same figures the CGST/SGST/IGST checks use?). A rate is never worked back from the tax charged, because that check would always agree with itself. Printed cess and TCS are included in both totals as printed and sent to manual review (they are not recomputed). When the invoice states that tax is payable on reverse charge, the total is expected to exclude the GST: a total that includes it is a **warning**, never an automatic failure. |
| **Reverse-charge categories** | The invoice's own statement decides how the totals are checked. A local RCM category dataset (`data/reference/rcm_categories.json`) is compared with it. A stated reverse charge **always goes to manual review**: even a verified category covering every line does not by itself establish that reverse charge applies, because the applicability conditions (supplier, recipient, the supply) are not evaluated. The review lists the matching categories and their conditions. Reverse charge is **never inferred from an HSN/SAC code**: on an invoice that does not state it, a category match only asks for a review, and the GST charged by the supplier is still checked as printed. No RCM check is ever an error. |
| **Place of supply** | Intra- vs inter-state is decided from the supplier's GSTIN state and the place of supply. Exports (place of supply 96), SEZ supplies, deemed exports and LUT/bond wording are **not classified automatically**; they go to manual review and the domestic tax checks are skipped. A recipient registered in a different state from the place of supply (bill-to/ship-to or special service rules) is also sent to manual review. |
| **Agent** | A 6-step workflow: receive → run deterministic rules → collect findings → explain (LLM or templates) → suggest corrections → build the report. The LLM **cannot change any status**. |
| **Report** | Overall `VALID` / `INVALID` / `NEEDS REVIEW` status, counts, extracted data, every check, explanations, corrections, manual-verification items, assumptions and the agent trace. Exports to JSON, Markdown and HTML. |
| **Dashboard** | Streamlit UI with upload, invoice preview, extracted fields, a form to correct values and re-validate, the issues list, a table of all checks, report downloads and processing history (SQLite). |

### Status semantics

| Check status | Meaning |
|---|---|
| `PASS` | Valid information |
| `FAIL` | Invalid information (error) |
| `MISSING` | Information not found on the invoice |
| `WARNING` | Suspicious or inconsistent information |
| `MANUAL_REVIEW` | Cannot be verified automatically (for example, an unverified or unknown rate, a special supply, or an uncertain OCR value) |

Overall status: any **error** gives `INVALID`. Otherwise, any warning, missing item or manual-review item gives `NEEDS REVIEW`. If every check passed, the status is `VALID`.

`VALID` means **every automated check passed**; it never means "nothing left for a person to do". Reports count two kinds of human work separately:

- **Manual-review findings**: automated checks that could not be verified (status `MANUAL_REVIEW`). These make the status `NEEDS REVIEW`.
- **Standing verification reminders**: things the tool can never verify, listed on every report. They cover each GSTIN's registration and active status (there is no authorised live GST portal / GSP integration, so a GSTIN is never reported as active), e-invoicing, reverse charge, confirming rates against CBIC notifications, and re-checking OCR values when OCR was used.

The dashboard, JSON, Markdown and HTML reports all show both counts and their total, so the manual-review figure is never a bare zero.

## Architecture

```mermaid
flowchart LR
    U[User] --> FE[Streamlit dashboard<br/>frontend/streamlit_app.py]
    FE -- HTTP/JSON --> API[FastAPI<br/>app/api/routes.py]

    subgraph Backend
        API --> SVC[InvoiceService]
        SVC --> FV[File validation & storage<br/>magic bytes, size, UUID paths]
        SVC --> EX[ExtractionService]
        EX --> DR[Document reader<br/>PyMuPDF text layer]
        DR -- scanned pages / images --> OCR[OCR engine<br/>RapidOCR or Tesseract]
        EX --> PAR[Rule-based invoice parser]
        EX -. missing fields only .-> LX[LLM-assisted extraction<br/>verbatim-grounded]
        SVC --> AG[InvoiceCheckerAgent]
        AG --> RE[Deterministic rule engine]
        RE --> V1[GSTIN validator]
        RE --> V2[HSN/SAC & rate validator]
        RE --> V3[Calculation validator]
        RE --> V4[Field validator]
        V2 --> REF[(Versioned reference data<br/>data/reference/*.json)]
        AG -. explanations only, guarded .-> LLM[Claude via Anthropic SDK<br/>optional]
        SVC --> DB[(SQLite history<br/>data/invoices.db)]
        SVC --> RP[Report renderer<br/>JSON / Markdown / HTML]
    end
```

### Agent workflow and guardrails

```mermaid
sequenceDiagram
    participant S as InvoiceService
    participant A as Agent
    participant R as Rule engine
    participant L as LLM (optional)
    S->>A: extracted invoice data
    A->>R: run all checks
    R-->>A: checks + statuses (final)
    alt issues found and LLM configured
        A->>L: findings only (no raw document)
        L-->>A: explanation/suggestion per check_id
        A->>A: guardrails: known check_ids only, no new numbers/rates,<br/>no "compliant/approved" claims → else keep rule text
    else no LLM / LLM error
        A->>A: use rule-based explanations
    end
    A-->>S: ValidationReport (status from rules only)
```

## Technology stack and library choices

| Component | Choice | Why |
|---|---|---|
| API | **FastAPI** + Uvicorn | Typed request and response models, automatic OpenAPI docs at `/docs`, and simple dependency injection. |
| Schemas | **Pydantic v2**, pydantic-settings | Structured invoice and report models. Settings come from environment variables or `.env`. |
| PDF | **PyMuPDF** (`pymupdf`) | Fast and has no external binaries. It gives word-level coordinates (used to rebuild table columns), renders scanned pages for OCR, and detects corrupted or encrypted PDFs. |
| Images | **Pillow** | Decodes and verifies uploads, with a decompression-bomb guard. |
| OCR | **RapidOCR** (`rapidocr_onnxruntime`), with **Tesseract** as a fallback | RapidOCR installs with `pip` (ONNX models included) and needs no system install, which matters on Windows. It was accurate on the sample scans (line confidence 0.95–1.0). Tesseract is used automatically if RapidOCR is unavailable and the binary is installed. |
| LLM | **Claude** (`claude-opus-5-5`) through the official **Anthropic Python SDK** | Uses structured JSON output (`output_config.format`), low effort for short explanations, and server-side refusal fallback. It is fully optional. |
| Storage | **SQLite** (standard library) | No extra service is needed for processing history. |
| Frontend | **Streamlit** | A clean data UI built quickly in Python. It talks to the backend only over HTTP. |
| Tests | **pytest** (+ pytest-cov), FastAPI `TestClient`, Streamlit `AppTest` | 474 tests covering units, integration, the API and the dashboard. |
| Quality | **Ruff** (lint and format), **mypy**, GitHub Actions | The same commands run locally and in CI. |

## Folder structure

```
GST-invoice-checker/
├── app/
│   ├── main.py                 # FastAPI app factory + error handlers
│   ├── api/                    # routes.py (endpoints), dependencies.py (service wiring)
│   ├── core/                   # config.py (settings), logging.py (PII redaction), exceptions.py,
│   │                           # security.py (API key, rate limit, body limit, headers)
│   ├── models/                 # invoice.py, validation.py (report), api.py (HTTP schemas)
│   ├── services/               # file_service, document_reader, ocr_service, invoice_parser,
│   │                           # extraction_service, reference_data, rcm_reference, gstin_types,
│   │                           # storage, report_service, invoice_service (orchestration)
│   ├── validators/             # gstin, gstin_rules, hsn, rcm, calculation, fields, engine, base
│   ├── agent/                  # invoice_agent (workflow + guardrails), llm_client,
│   │                           # llm_extraction (grounded), prompts
│   └── utils/                  # money (Decimal/₹ helpers), invoice_number (normalisation),
│                               # sample_invoice (synthetic renderer)
├── frontend/
│   ├── streamlit_app.py        # dashboard
│   ├── api_client.py           # HTTP client for the backend
│   └── safe_text.py            # escaping for untrusted text
├── data/
│   ├── reference/              # hsn_sac_rates.json, state_codes.json, rcm_categories.json,
│   │                           # gstin_types.json (versioned; none of it verified)
│   ├── sample_invoices/        # synthetic PDFs/PNG for demos
│   └── uploads/                # stored uploads (git-ignored)
├── scripts/
│   ├── generate_sample_invoices.py
│   └── demo_workflow.py        # end-to-end demo against the running API
├── tests/                      # pytest suite
│   └── fixtures/               # TEST-ONLY rate file (never loaded for real invoices)
├── reports/                    # generated JSON/Markdown reports (git-ignored)
├── docs/
│   └── design-notes.md         # principles and decisions of the implemented application
├── LICENSE                     # GNU AGPL-3.0 (unmodified official text)
├── .gitattributes              # LF line endings; binary file types
├── .gitignore
├── .github/workflows/ci.yml    # lint, type check, tests, Docker build
├── .streamlit/config.toml
├── .env.example
├── Dockerfile, .dockerignore
├── requirements.txt            # runtime dependencies
├── requirements-dev.txt        # test, lint and type-check tools
├── constraints.txt             # exact versions the tests were run with
├── pyproject.toml              # Ruff, mypy and coverage settings
└── README.md
```

## Installation

Requirements: **Python 3.12**. The OCR engine does not support 3.13 yet, and the pinned NumPy needs at least 3.12. Developed and tested on Windows 11.

```bash
python -m venv .venv
```

```bash
# Windows (Git Bash / PowerShell)
.venv/Scripts/activate
# macOS / Linux
source .venv/bin/activate
```

```bash
pip install -r requirements.txt -c constraints.txt          # to run the app
pip install -r requirements-dev.txt -c constraints.txt      # to also test and lint
```

The first OCR call loads the RapidOCR models, which takes a few seconds. Later calls are faster.

## Environment configuration

Copy `.env.example` to `.env` and adjust as needed. Every setting has a working default, so `.env` is optional. **Only the backend reads `.env`.** The dashboard takes `API_BASE_URL`, `API_KEY` and `ENVIRONMENT` from the environment of the shell that starts it.

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | *(empty)* | Turns on LLM explanations and AI-assisted extraction. If it is empty, the app runs on rules only. |
| `LLM_PROVIDER` | `anthropic` | Set to `none` to turn off the LLM even when a key is present. |
| `LLM_MODEL` | `claude-opus-5-5` | Claude model ID. |
| `LLM_ASSISTED_EXTRACTION` | `true` | Lets the LLM fill fields the parser missed (grounded values only). |
| `LLM_TIMEOUT_SECONDS` | `60` | Time limit for one Claude API call. |
| `OCR_ENGINE` | `auto` | `auto`, `rapidocr` or `tesseract`. |
| `OCR_RENDER_DPI` | `200` | Resolution used to render scanned PDF pages. |
| `TESSERACT_CMD` | — | Path to `tesseract.exe` if it is not on `PATH`. |
| `MAX_UPLOAD_MB` | `10` | Upload size limit. |
| `MAX_PDF_PAGES` | `10` | Maximum number of PDF pages processed. |
| `ROUNDING_TOLERANCE` | `1.0` | Differences up to this amount in rupees are treated as rounding. |
| `RATE_CHANGE_REVIEW_DAYS` | `30` | Invoices dated this many days either side of a rate change in the reference data go to manual review. A project setting, not a legal period; `0` turns it off. |
| `API_BASE_URL` | `http://127.0.0.1:8000` | Backend URL used by the Streamlit app. |
| `ENVIRONMENT` | `development` | `production` refuses to start without `API_KEY` or with one shorter than 32 characters, hides `/docs` and locks the dashboard's backend URL. Development accepts any key. |
| `API_KEY` | *(empty)* | When set, every `/invoices` endpoint requires the `X-API-Key` header. In production it must be at least 32 characters (for example `python -c "import secrets; print(secrets.token_urlsafe(32))"`). The dashboard sends the `API_KEY` from its environment, and only to the server named by `API_BASE_URL`. |
| `ENABLE_DOCS` | on in development | Interactive API docs at `/docs`. |
| `RATE_LIMIT_PER_MINUTE` | `30` | Uploads + validations per client address per minute (`0` turns it off). |
| `MAX_CONCURRENT_EXTRACTIONS` | `2` | OCR jobs allowed at once; extra requests wait up to `EXTRACTION_WAIT_SECONDS`, then get **503**. |
| `MAX_RENDER_MEGAPIXELS` | `40` | Upper bound on the bitmap rendered from one PDF page for OCR. |
| `RETENTION_DAYS` | `30` | Uploaded files, extracted data and reports older than this are deleted (at start-up and on each upload). `0` keeps them until deleted. |
| `DATABASE_PATH`, `UPLOAD_DIR`, `REPORTS_DIR`, `DATA_DIR` | inside the project | Where private data is stored. |
| `LOG_LEVEL` | `INFO` | Python log level. |

Secrets are read only from the environment. Never commit `.env`; it is already in `.gitignore`.

## Running the application

**1. Start the FastAPI backend**

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Interactive API docs: http://127.0.0.1:8000/docs

**2. Start the Streamlit frontend** (in a second terminal)

```bash
streamlit run frontend/streamlit_app.py
```

If the backend has an `API_KEY`, give the dashboard the same one in its shell before starting it:

```bash
export API_KEY=your-random-key-of-at-least-32-characters        # macOS / Linux / Git Bash
```

```powershell
$env:API_KEY = "your-random-key-of-at-least-32-characters"      # Windows PowerShell
```

The key is sent only to the configured backend (same scheme, host and port as `API_BASE_URL`), and redirects are not followed. While a key is configured, or with `ENVIRONMENT=production`, the backend URL in the sidebar is read-only.

Open http://localhost:8501, upload one of the files from `data/sample_invoices/`, and click **Validate invoice**.

**3. (Optional) Run the command-line demo** against the running backend

```bash
python scripts/demo_workflow.py data/sample_invoices/invalid_gst_errors.pdf
```

(Use `--api` for a backend on another address. With `API_KEY` set, the script sends it to that address.)

## Running with Docker

One image runs both services. It starts the API in production mode, so it will not start without an `API_KEY` of at least 32 characters. Private data is kept in the `/app/var` volume.

```bash
docker build -t gst-invoice-checker .
docker network create gst

export API_KEY=your-random-key-of-at-least-32-characters

docker run -d --name gst-api --network gst -p 127.0.0.1:8000:8000 \
  -e API_KEY -v gst-data:/app/var gst-invoice-checker

docker run -d --name gst-ui --network gst -p 127.0.0.1:8501:8501 \
  -e API_KEY -e API_BASE_URL=http://gst-api:8000 \
  -e HEALTHCHECK_URL=http://127.0.0.1:8501/_stcore/health \
  gst-invoice-checker \
  streamlit run frontend/streamlit_app.py --server.address 0.0.0.0 --server.port 8501 --server.headless true
```

Add other settings with `-e NAME=value` or `--env-file .env` (for example `ANTHROPIC_API_KEY`). The image contains no secrets and no invoice data.

**The dashboard has no login of its own:** anyone who can open it can use the API key through it. Keep both ports bound to `127.0.0.1`, or put them behind a reverse proxy that authenticates users and terminates TLS.

## API endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Service status, OCR engine, whether the LLM is configured, the reference-data version and the database state (`database`: `ok` or `unavailable`). Returns **503** with `status: degraded` when the database is corrupt, missing its table or cannot be opened; the response never contains a path or a database error message. |
| `POST` | `/invoices/upload` | Multipart `file`. Validates and stores the file, runs extraction, and returns `invoice_id` and the extraction result. **201** |
| `POST` | `/invoices/{invoice_id}/validate` | Runs the agent. The optional JSON body `{"invoice": {...corrected data...}, "use_llm": true}` re-validates with user corrections. Fields you send replace the current values (`null` clears one); fields you leave out are kept. Negative (except round-off), implausibly large or over-precise amounts, rates and quantities are rejected with **422**. Size limits: 1,000 line items, 1,000 characters for names and descriptions, 100 for other values, and a 2 MB request body. |
| `GET` | `/invoices/{invoice_id}` | Invoice record with its current extraction, the original extraction, the correction audit trail and the latest status. |
| `GET` | `/invoices/{invoice_id}/report?format=json\|markdown\|html` | The validation report. Returns **404** until the invoice has been validated. |
| `GET` | `/invoices/{invoice_id}/file` | The originally uploaded file (used for preview). |
| `GET` | `/invoices?limit=50` | Processing history. |
| `DELETE` | `/invoices/{invoice_id}` | Deletes the uploaded file, extracted data and saved reports. **204** |

Invoice IDs must be server-generated UUIDs; anything else is rejected with **422** before it reaches storage. When `API_KEY` is set, every `/invoices` endpoint needs the `X-API-Key` header (`/health` stays open for probes).

Errors use a consistent shape that never echoes invoice data:

```json
{"error": "unsupported_file_type", "detail": "Unsupported file type '.exe'. Upload a PDF, PNG or JPG invoice."}
```

| Code | When |
|---|---|
| 400 | Empty, corrupted, mislabelled or password-protected file |
| 401 | Missing or wrong `X-API-Key` (only when `API_KEY` is configured) |
| 404 | Unknown invoice, or report not generated yet |
| 413 | File or request body too large (refused before it is buffered) |
| 415 | Unsupported extension |
| 422 | Malformed request or invoice ID, or corrections with invalid or oversized values |
| 429 | Rate limit exceeded |
| 503 | Too many OCR jobs running (try again), or `/health` reports the database as unavailable |

Example:

```bash
curl -F "file=@data/sample_invoices/valid_intra_state.pdf" http://127.0.0.1:8000/invoices/upload
```

```bash
curl -X POST http://127.0.0.1:8000/invoices/<invoice_id>/validate
```

```bash
curl "http://127.0.0.1:8000/invoices/<invoice_id>/report?format=markdown"
```

## Testing and code quality

```bash
pytest                                   # tests
pytest --cov --cov-report=term-missing   # tests with line and branch coverage
ruff check .                             # lint
ruff format --check .                    # formatting (drop --check to apply)
mypy                                     # type check app/, frontend/ and scripts/
```

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs all of these on every push to `main` and every pull request, then builds the Docker image and smoke-tests it. It fails if coverage drops below the baseline in `pyproject.toml`. It first passed on 16 December 2026 ([runs](https://github.com/Hemantguru01/GST-invoice-checker/actions)). The smoke test checks that the API container starts, refuses requests without a key and reads a scanned sample with OCR, and that the dashboard container starts. It does not test the two containers working together.

The suite has 474 tests and runs in about one minute, including real OCR on rendered invoice images. It covers:

| Area | File |
|---|---|
| Valid / invalid / missing GSTIN; format vs checksum vs state-code errors | `tests/test_gstin.py` |
| Incorrect, unknown, malformed and missing HSN/SAC; rate mismatch; unverified entries; effective date | `tests/test_hsn.py` |
| CGST/SGST and IGST calculations, wrong tax head, incorrect totals, rounding, round-off, line arithmetic | `tests/test_calculation.py` |
| Missing invoice fields, future dates, uncertain fields, failed extraction | `tests/test_fields.py` |
| PDF text and OCR extraction, scanned PDFs, OCR unavailable or crashing, blank images, grounded LLM extraction | `tests/test_extraction.py` |
| Invalid / corrupted / oversized / mislabelled uploads, path traversal in file names | `tests/test_file_validation.py` |
| LLM unavailable fallback, LLM failure, guardrails (no status override, no invented rates, no compliance claims) | `tests/test_agent.py` |
| End-to-end API workflow, corrections, error codes | `tests/test_api.py` |
| Corrections keeping export detection, state codes, value limits, correction audit trail, dashboard escaping | `tests/test_regressions_corrections.py` |
| The audited ₹1,07,000 example (expected CGST/SGST ₹6,780 each, expected total ₹1,20,560), printed-vs-expected totals, no circular rate derivation, discounts, de-duplication | `tests/test_regressions_calculation.py` |
| Manual-review vs standing reminders, GSTIN registration never "active", OCR-misread GSTINs, HSN metadata, unknown/unverified rates, exports/SEZ/place-of-supply rules | `tests/test_regressions_review.py` |
| Multi-page and multi-rate invoices, discounts, header-mapped columns, unusual labels, PDF-text vs OCR labelling, render cap | `tests/test_extraction_layouts.py` |
| Invoice number formats (`INV/2026/001`, `INV / 2026 / 001`, `INV-2026-001`, `GST 001`, `GST001`), OCR not altering numbers, duplicate detection, DB migration | `tests/test_invoice_number.py` |
| API key, production start-up guard, rate limit, body-size limit, busy limit, security headers, deletion, retention | `tests/test_security.py` |
| API key destination (including redirects and URL tricks), request size limits, Docker build context | `tests/test_security_limits.py` |
| Dashboard smoke tests: load, unreachable backend, validate, correct, delete, locked URL | `tests/test_frontend_smoke.py` |
| Production API-key length (32 characters), development unchanged, database health reporting (corrupt, missing table, inaccessible) without leaking internals | `tests/test_release_hardening.py` |
| Reference schema v3: rate periods, date-aware lookup, no fallback to a shorter heading, near-change review, loader validation, v2 compatibility, unverified entries never FAIL | `tests/test_reference_data_v3.py` |
| Cess, reverse charge and TCS: the three former false `INVALID` results, reverse-charge totals (warning, never failure, when tax is added), parsing, stored-data compatibility, reports | `tests/test_regressions_levies.py` |
| RCM categories: loader validation, code-prefix and date matching, a verified match never confirms reverse charge on its own, no inference from codes, always manual review | `tests/test_rcm_categories.py` |
| GSTIN classification: regular / TDS / e-commerce TCS / UIN / non-resident / unknown, verified vs unverified vs ambiguous definitions, role-sensitive checks, regular checks unchanged, loader validation | `tests/test_gstin_types.py` |
| JSON / Markdown / HTML agreement on statuses, totals and counts; Claude vs rule-based fallback labelling | `tests/test_report_consistency.py` |

All test data is synthetic. The GSTINs are generated from made-up PANs with a valid checksum, and none of it is used as GST reference data. The tests check rates against `tests/fixtures/hsn_sac_rates.test.json`, a TEST-ONLY copy of the sample rates in which some entries are marked verified so the PASS / FAIL logic can be exercised. The program refuses to load a test-only file for real invoices.

## Sample invoice workflow

Regenerate the samples at any time with `python scripts/generate_sample_invoices.py`.

| File | Scenario | Result |
|---|---|---|
| `valid_intra_state.pdf` | Karnataka → Karnataka, CGST + SGST at 18% | `NEEDS REVIEW` (28/30 checks; only the two rate checks need review) |
| `valid_inter_state.pdf` | Maharashtra → Gujarat, IGST at 18%, round-off ₹0.10 | `NEEDS REVIEW` (26/28; rate checks) |
| `invalid_gst_errors.pdf` | Bad GSTIN checksum, 12% on a laptop, line arithmetic error, CGST ≠ SGST, wrong total | `INVALID` (7 errors; the 12% rate goes to manual review) |
| `missing_fields.pdf` | No invoice number, no place of supply, no recipient GSTIN, one line without an HSN code | `INVALID` (missing invoice number) |
| `scanned_intra_state.png` / `.pdf` | Image-only versions of the valid invoice, read through OCR | `NEEDS REVIEW` (28/30; rate checks) |
| `multi_rate_multipage.pdf` | Two pages, 18% and 5% lines | `NEEDS REVIEW` |
| `discount_inter_state.pdf` | Invoice-level discount, IGST | `NEEDS REVIEW` (26/28; rate checks) |
| `export_under_lut.pdf` | Export of services under LUT | `NEEDS REVIEW` (never auto-classified) |

These results use the shipped reference file, in which **no entry is verified** against an official notification yet, so every rate check goes to manual review and no invoice can be `VALID` on its rates alone. With verified entries the valid samples pass every check (this is what the tests exercise with the test-only fixture).

**Repeated uploads.** The invoice-number check compares each upload with every invoice this instance has already stored. If you upload the same sample twice, or two files with the same supplier and invoice number in the same financial year, the second one gets a `fields.invoice_number.duplicate` **warning** (and its overall status becomes at least `NEEDS REVIEW`). That is intended: it flags a *possible* duplicate for a person to decide, and nothing is merged or deleted. The counts in the table above are for a first upload into an empty history; delete earlier uploads from the History tab (or `DELETE /invoices/{id}`) to get them again.

Output of `python scripts/demo_workflow.py data/sample_invoices/invalid_gst_errors.pdf` (abridged):

```
STEP 1 - Upload: invalid_gst_errors.pdf
STEP 2 - Extraction: status=success method=pdf_text
STEP 3 - Validate GSTIN, HSN/SAC rates and tax calculations
  [FAIL]    Supplier GSTIN checksum: Checksum error: ... last character is '0' but the first 14 characters produce 'Q'
  [REVIEW]  Line 1 GST rate: Applied rate 12% ... differs from the reference rate 18%, but this reference entry has not been verified against an official notification.
  [FAIL]    Line 1 quantity × price: 2 × ₹45,000.00 = ₹90,000.00, but the invoice shows ₹95,000.00
  [FAIL]    CGST equals SGST: CGST ₹6,780.00 ≠ SGST ₹6,700.00
  [FAIL]    SGST amount: SGST amount should be ₹6,780.00 but the invoice shows ₹6,700.00 (difference ₹80.00).
  [FAIL]    Total tax amount: Total tax amount should be ₹13,560.00 but the invoice shows ₹13,480.00 ...
  [FAIL]    Invoice total vs printed components: Printed total ₹1,25,000.00 does not match ₹1,20,480.00 ...
  [FAIL]    Invoice total vs expected GST: Printed total ₹1,25,000.00 does not match ₹1,20,560.00 ...
STEP 5 - Final validation report
  OVERALL STATUS: INVALID
  checks=30 passed=21 errors=7 warnings=0
```

## Reference data

`data/reference/hsn_sac_rates.json` is a **sample** dataset in schema v3. It has a version (`2025.09-sample-v3`), an effective date (`2025-09-22`, the date of the GST rate rationalisation), a source note and an explicit "not legally authoritative" status. Each row in `entries` is one **rate period** of one code: `effective_from`, `effective_to` (inclusive, `null` while in force), `gst_rate`, `verification_status`, `notification_ref`, `source_url`, `verified_by`, `verified_on`, `source` and optional `notes`. A code whose rate changed has one row per period. Periods may not overlap or start before 1 July 2017, and the file is refused if they do.

`verification_status` decides what a rate check can conclude:

- `verified`: checked against the official CBIC / Gazette notification named in `notification_ref` (an https `source_url` and `verified_on` are required). A match passes and a mismatch fails.
- `conditional`: checked, but the rate depends on conditions the tool cannot see. Always manual review.
- `unverified`: not checked against an official notification. Always manual review, **never a failure**.

**Every entry in the shipped file is `unverified`** (the 22 v2 entries, with the same codes, rates and dates). Codes not in the file go to manual review; the tool never guesses a rate. An 8-digit code uses its longest listed prefix; if that entry has no period for the invoice date, a shorter heading is **not** used instead. Invoices within `RATE_CHANGE_REVIEW_DAYS` of a change of rate go to manual review. To add or verify an entry, check it against the official notification, fill in the verification fields, and bump `version`. Files in the older v2 format still load: their entries count as verified only when they carry a `notification_ref`.

`data/reference/rcm_categories.json` (RCM schema v1) lists reverse-charge categories: an `id`, `description`, `supply_type`, the HSN/SAC `code_prefixes` it covers, its `conditions`, a period (`effective_from` / `effective_to`) and the same verification fields as the rate file. Verified and conditional categories need a `notification_ref`, an https `source_url` and `verified_on`; periods of one category may not overlap or start before 1 July 2017. **The shipped file is empty**: no category has been taken from a notification and verified yet, so reverse charge is decided only by the invoice's own statement and always goes to manual review. Add a category only after checking it against the official notification text.

`data/reference/gstin_types.json` (GSTIN types schema v1) defines special GSTIN types: an `id`, a `category` (`tds`, `tcs_ecommerce`, `uin`, `non_resident`), a `pattern` matched against the whole 15-character value, whether the state code and checksum apply, the `allowed_roles`, optional `examples_must_match` (the file is refused if the pattern misses them) and the same verification fields as the other files. The regular structure is built in and cannot be redefined. **The shipped file is empty**: no special format has been verified from official evidence, so special GSTINs are still reported as format errors (or, with only the regular structure and an unusual 14th character, as a warning) until definitions are verified and added.

## Security and reliability

- API keys are read only from environment variables. The LLM client is never built without a key.
- Uploads are validated by magic bytes, size, page count, full decode and encryption checks. The client's filename is sanitized for display only. Files are stored under server-generated UUIDs, path resolution is checked against the upload directory, and uploaded content is never executed.
- Logs never contain invoice content. A logging filter also redacts GSTIN, PAN and API-key patterns in case one is logged by mistake.
- Request validation errors list the invalid field names but never echo submitted values.
- OCR and LLM failures are caught and turned into an `extraction_failed` result or a rule-based fallback; they never crash a request.
- The document text sent to the LLM is treated as untrusted data, and the prompts tell the model to ignore any instructions inside it.

### Protections in the API

| Risk | Protection |
|---|---|
| Unrestricted access | Optional API key (`X-API-Key`, constant-time comparison) on every `/invoices` endpoint. `ENVIRONMENT=production` will not start without one. Without a key the server logs a warning; keep it bound to `127.0.0.1`. |
| Upload abuse | Magic-byte, size, page-count, decode and encryption checks. Request bodies over the limit get **413** from middleware before they are buffered (chunked bodies are counted too). |
| Resource exhaustion | Per-client rate limit on upload and validate, a cap on concurrent OCR jobs (**503** when busy), OCR run off the event loop, a page limit, and a pixel cap when rendering PDF pages. |
| API key leaking from the dashboard | The key goes only to the server configured in `API_BASE_URL`; redirects are refused; the URL is read-only on secured deployments. |
| Oversized requests | 2 MB limit on every body except the upload (chunked bodies too), and caps on line items and field lengths in corrections. |
| Data exposure | `Cache-Control: no-store` on invoice responses, `X-Content-Type-Options`, `X-Frame-Options` and `Referrer-Policy` on everything, and a strict `Content-Security-Policy` on HTML reports. API docs are off in production. |
| Retention | `RETENTION_DAYS` deletes old uploads, extracted data, correction history and reports automatically. `DELETE /invoices/{id}` (and the History tab) deletes one on request. |

### Before any public deployment

This project has been run and tested only on a local machine and in CI. It has **not** been deployed or load-tested, and these protections are not a substitute for a security review. At minimum:

1. Set `ENVIRONMENT=production` and a long random `API_KEY` (at least 32 characters; shorter keys are refused at start-up), and pass the key to the Streamlit app.
2. Put the API behind a TLS-terminating reverse proxy. Do not expose uvicorn directly.
3. The rate limiter and history live in one process: run a single worker, or replace them with a shared store (for example Redis and Postgres).
4. One shared API key gives every caller access to every invoice. For several users, add real user accounts with per-user access to invoices.
5. Decide on a retention period that meets your legal record-keeping duties, and back up or encrypt the database and upload folder.
6. If `ANTHROPIC_API_KEY` is set, extracted findings and, for AI-assisted extraction, document text are sent to the Claude API. Make sure that is acceptable for your invoices.

## Limitations

- **The rule-based parser is tuned to common labelled layouts** (for example `Invoice No:`, `GSTIN:`, `Place of Supply:`, or a table with an HSN column). Multi-page tables, header-mapped columns, discounts and per-rate tax rows are handled and tested on synthetic invoices. Rotated scans, handwritten invoices, descriptions that wrap onto a second line, and tables without an HSN column have not been tested and may lose fields. Lost fields show up as *missing*, never as invented values, and can be corrected in the UI.
- **OCR may merge words.** RapidOCR sometimes drops spaces; camel-case word boundaries are restored, but lower-case runs such as `softwaredevelopment` stay merged.
- **Reference rates are a small sample** (22 entries), not legally authoritative, and **all unverified**, so every rate check on a real invoice goes to manual review until entries are verified against official notifications. No historical rate periods are populated yet (the schema supports them back to 1 July 2017). The list of standard slabs used for the "unusual rate" warning is not date-aware. GSTIN registration status (active, cancelled or suspended), e-invoice/IRN applicability and reverse charge are not checked automatically; they are always listed as standing reminders.
- **Special supplies are detected, not modelled.** Exports, SEZ supplies, deemed exports and LUT/bond supplies are recognised only from the place of supply (96/97) or explicit wording on the invoice, and then sent to manual review. If an invoice gives no such hint, it is classified by supplier state vs place of supply.
- **Cess and TCS are read, not recomputed.** Their printed amounts are added to the totals and sent to manual review; there is no verified cess schedule (ad valorem or per unit) and TCS applicability is not checked. Cess printed only as a column of the item table, or only as a "Total cess" row, is not read.
- **Only regular GSTINs are recognised.** The special-GSTIN definitions file is empty, so a genuine TDS, TCS, UIN or non-resident registration that does not follow the regular structure is reported as a format error (`INVALID`) until its format is verified and added. Registration status is never checked.
- **Reverse charge is taken from the invoice's own statement.** The RCM category dataset is empty, so whether reverse charge really applies is not decided; it goes to manual review. Once categories are added, they are matched by HSN/SAC code and date only: conditions about the supplier or recipient (type of entity, registration, location) are shown to the reviewer but never checked, and categories that are not tied to a code cannot be matched.
- **Not modelled:** an invoice-level discount spread across several GST rates (that case goes to manual review).
- **Duplicate detection** only sees invoices processed by this instance (an invoice counts from the moment it is uploaded). It ignores letter case and spacing, so `GST 001` and `GST001` from the same supplier are flagged as a *possible* duplicate for a person to decide.
- **The correction audit trail records what changed and when, not who** (there are no user accounts). Invoices validated before the trail existed have no stored original.
- **The LLM path is tested with fake clients only.** No API key was available during development, so the real Claude API call has not been exercised end to end. Without a key the app is fully functional in rule-based mode.

## Features that need external API keys

| Feature | Requires | Without it |
|---|---|---|
| Plain-language LLM explanations and an AI summary | `ANTHROPIC_API_KEY` | Rule-based explanations and suggestions (always available) |
| AI-assisted extraction of fields the parser missed | `ANTHROPIC_API_KEY` | Those fields are reported as missing |

Everything else, including OCR, all validations, reports and the dashboard, runs locally with no API keys.

## Licence and source availability

Copyright (C) 2026 Hemant Guru N

This project is released under the **GNU Affero General Public License v3.0 (AGPL-3.0)**. The full text is in the [`LICENSE`](LICENSE) file, which is the unmodified text published at <https://www.gnu.org/licenses/agpl-3.0.txt>. The source code is in this repository: <https://github.com/Hemantguru01/GST-invoice-checker>. The Docker image carries the licence text at `/app/LICENSE` and an `org.opencontainers.image.source` label pointing to the same repository.

**Why AGPL-3.0: PyMuPDF.** The application uses **PyMuPDF** (`pymupdf` 2.0) for text extraction and page rendering for OCR (`app/services/document_reader.py`), upload validation (`app/services/file_service.py`), the **dashboard's PDF preview** (`frontend/streamlit_app.py`), the sample-invoice generator and some tests. PyMuPDF's package metadata describes it as *"Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License"*, and its documentation says it is available under the open-source AGPL or under a commercial licence from Artifex. This project uses PyMuPDF under the AGPL-3.0 option.

**`pymupdf-layout` and `pymupdf4llm`.** Installing PyMuPDF 2.0 also installs `pymupdf-layout` 2.0 and `pymupdf4llm` 2.0. In the package metadata inspected for this release, **neither declares a licence**. That absence does not show that they are unlicensed, and this project has not resolved their licensing. What was found:

- Their own 2.0 metadata describes both as empty packages that exist only to make the upgrade to PyMuPDF 2.x install correctly, and says the code that used to be in them is now inside the `pymupdf` package. This project imports neither.
- Some of the `pymupdf4llm` source files installed inside PyMuPDF 2.0 carry an AGPL-3.0-or-later notice from Artifex (others have no notice), and the upstream `pymupdf4llm` repository on GitHub is marked AGPL-3.0.
- Not confirmed: the licence that applies to the layout code now inside the `pymupdf` package, beyond PyMuPDF's own dual-licence statement, and the licence of the `pymupdf-layout` project itself. The PyMuPDF-Layout documentation only refers readers to Artifex's licensing information. Ask Artifex (<https://artifex.com>) if this matters for your use.

Sources: <https://pymupdf.readthedocs.io/en/latest/about.html>, the PyPI pages of `pymupdf`, `pymupdf-layout` and `pymupdf4llm`, and <https://github.com/pymupdf/pymupdf4llm>.

**Source availability.** If you run a modified version of this application as a network service, AGPL-3.0 section 13 sets conditions on offering the corresponding source to its users; read the licence text and take legal advice for your own case. The API and the dashboard do not display a source link, so a hosted modified version would need to add one. Using this project without the AGPL-3.0 terms would require replacing PyMuPDF or obtaining a commercial licence from Artifex. Other dependencies keep their own licences; see each package. Nothing here is legal advice.

## Future improvements

- Look up live GSTIN status through a GST Suvidha Provider (GSP) API.
- Verify e-invoice IRN and QR codes.
- Add a layout-aware extraction model for arbitrary invoice formats.
- Build a full HSN/SAC rate table with effective-date history, loaded from official CBIC notifications.
- Process invoices in batches and reconcile them against GSTR-2B.
- Add per-user accounts and access control for hosted deployments (the current API key is a single shared secret).
