"""Dashboard smoke tests: the real Streamlit script against the real API, without a network or browser."""

import pytest
import requests
import streamlit as st
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from app.api.dependencies import get_invoice_service
from app.core.config import PROJECT_ROOT
from app.main import app
from app.utils.sample_invoice import render_pdf, valid_intra_state
from frontend import api_client

SCRIPT = str(PROJECT_ROOT / "frontend" / "streamlit_app.py")


@pytest.fixture(autouse=True)
def _fresh_dashboard(monkeypatch):
    st.cache_resource.clear()  # the cached API client must not leak between tests
    monkeypatch.setattr(api_client, "API_KEY", None)
    monkeypatch.delenv("ENVIRONMENT", raising=False)


@pytest.fixture
def backend(make_service, monkeypatch):
    """Route the dashboard's HTTP calls into the FastAPI app."""
    service = make_service()
    app.dependency_overrides[get_invoice_service] = lambda: service
    with TestClient(app) as client:

        def request(method, url, timeout=None, headers=None, allow_redirects=True, **kwargs):
            assert url.startswith(api_client.DEFAULT_BASE_URL)
            return client.request(method, url.removeprefix(api_client.DEFAULT_BASE_URL), headers=headers, **kwargs)

        monkeypatch.setattr(api_client.requests, "request", request)
        yield service
    app.dependency_overrides.clear()


def _dashboard() -> AppTest:
    return AppTest.from_file(SCRIPT, default_timeout=60)


def _with_uploaded_invoice(service) -> tuple[AppTest, str]:
    """The state the dashboard is in after a file upload (AppTest cannot drive the file uploader)."""
    content = render_pdf(valid_intra_state())
    invoice_id, _, extraction = service.upload("invoice.pdf", content)
    at = _dashboard()
    at.session_state["invoice_id"] = invoice_id
    at.session_state["extraction"] = extraction.model_dump(mode="json")
    at.session_state["content"] = content
    at.session_state["name"] = "invoice.pdf"
    return at.run(), invoice_id


def _button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def test_dashboard_loads_with_an_empty_history(backend):
    at = _dashboard().run()

    assert not at.exception
    assert at.title[0].value == "GST Invoice Checker Agent"
    assert at.sidebar.success[0].value == "Backend connected"
    assert any("No invoices processed yet" in i.value for i in at.info)


def test_dashboard_explains_an_unreachable_backend(monkeypatch):
    def refuse(*args, **kwargs):
        raise requests.ConnectionError

    monkeypatch.setattr(api_client.requests, "request", refuse)

    at = _dashboard().run()

    assert not at.exception
    assert "Cannot reach the backend" in at.sidebar.error[0].value


def test_validate_button_shows_a_report(backend):
    at, invoice_id = _with_uploaded_invoice(backend)

    _button(at, "Validate invoice").click().run()

    assert not at.exception
    assert at.session_state["report"]["overall_status"] == "VALID"
    assert any("status-card" in h.proto.body for h in at.get("html"))
    assert backend.get(invoice_id).overall_status == "VALID"


def test_correction_form_revalidates_and_is_audited(backend):
    at, invoice_id = _with_uploaded_invoice(backend)
    next(t for t in at.text_input if t.label == "Supplier name").set_value("Corrected Supplier Ltd")

    _button(at, "Re-validate with corrections").click().run()

    assert not at.exception
    assert not at.error
    assert backend.get(invoice_id).extraction.invoice.supplier_name == "Corrected Supplier Ltd"
    changes = backend.repository.corrections(invoice_id)[0]["changes"]
    assert [c["field"] for c in changes] == ["supplier_name"]  # the form round trip alters nothing else


def test_history_tab_deletes_an_invoice(backend):
    invoice_id, _, _ = backend.upload("invoice.pdf", render_pdf(valid_intra_state()))
    at = _dashboard().run()
    at.checkbox(key="delete-confirm").check().run()

    at.button(key="delete-button").click().run()

    assert not at.exception
    assert backend.history() == []
    assert invoice_id not in [o for s in at.selectbox for o in s.options]


@pytest.mark.parametrize(
    ("api_key", "environment", "locked"),
    [
        (None, None, False),
        ("test-key-not-a-real-secret", None, True),
        (None, "production", True),
    ],
)
def test_backend_url_is_locked_on_secured_deployments(backend, monkeypatch, api_key, environment, locked):
    monkeypatch.setattr(api_client, "API_KEY", api_key)
    if environment:
        monkeypatch.setenv("ENVIRONMENT", environment)

    at = _dashboard().run()

    url = next(t for t in at.sidebar.text_input if t.label == "Backend URL")
    assert url.disabled is locked
    assert url.value == api_client.DEFAULT_BASE_URL
