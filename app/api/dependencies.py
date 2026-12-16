"""Builds the service graph once per process."""

from __future__ import annotations

from functools import lru_cache

from app.agent.invoice_agent import InvoiceCheckerAgent
from app.agent.llm_client import build_llm_client
from app.core.config import get_settings
from app.services.extraction_service import ExtractionService
from app.services.file_service import FileStore
from app.services.gstin_types import get_gstin_types
from app.services.invoice_service import InvoiceService
from app.services.ocr_service import get_ocr_engine
from app.services.rcm_reference import get_rcm_reference
from app.services.reference_data import get_hsn_reference, get_state_codes
from app.services.storage import InvoiceRepository
from app.validators.engine import RuleEngine


@lru_cache
def get_invoice_service() -> InvoiceService:
    settings = get_settings()
    settings.ensure_directories()
    llm = build_llm_client(settings)
    hsn = get_hsn_reference()
    states = get_state_codes()
    extractor = ExtractionService(
        get_ocr_engine(settings.ocr_engine, settings.tesseract_cmd),
        llm,
        states,
        dpi=settings.ocr_render_dpi,
        max_pages=settings.max_pdf_pages,
        llm_assisted=settings.llm_assisted_extraction,
        max_render_pixels=int(settings.max_render_megapixels * 1_000_000),
    )
    engine = RuleEngine(
        hsn,
        states,
        settings.rounding_tolerance,
        settings.rate_change_review_days,
        rcm_reference=get_rcm_reference(),
        gstin_types=get_gstin_types(),
    )
    agent = InvoiceCheckerAgent(engine, hsn, llm)
    return InvoiceService(
        settings, InvoiceRepository(settings.database_path), FileStore(settings.upload_dir), extractor, agent
    )
