"""Security tests: the API key only reaches the configured backend, and request bodies are bounded."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_invoice_service
from app.core.config import PROJECT_ROOT
from app.main import app
from app.models.api import MAX_LINE_ITEMS, MAX_TEXT_LENGTH, MAX_VALUE_LENGTH
from app.utils.invoice_number import normalize_invoice_number
from app.utils.sample_invoice import render_pdf, valid_intra_state
from frontend.api_client import APIError, GSTApiClient

KEY = "test-key-not-a-real-secret"
BACKEND = "http://127.0.0.1:8000"


# --- API key destination -----------------------------------------------------------------------


def _client(url: str, trusted: str = BACKEND) -> GSTApiClient:
    return GSTApiClient(url, api_key=KEY, trusted_url=trusted, timeout=10)


@pytest.mark.parametrize("url", [BACKEND, BACKEND + "/", BACKEND + "/api"])
def test_key_is_sent_to_the_configured_backend(url):
    assert _client(url).sends_api_key


@pytest.mark.parametrize(
    "url",
    [
        "http://evil.example:8000",
        "http://127.0.0.1:9999",  # same host, another service
        "https://127.0.0.1:8000",  # another scheme
        "http://127.0.0.1.evil.example:8000",
        "http://127.0.0.1:8000@evil.example",  # configured address smuggled in as user name
        "http://evil.example\\@127.0.0.1:8000",  # parsers disagree about backslashes
        "http://user:pw@127.0.0.1:8000",
        "ftp://127.0.0.1:8000",
        "127.0.0.1:8000",
        "",
    ],
)
def test_key_is_withheld_from_any_other_address(url):
    client = _client(url)
    assert not client.sends_api_key
    assert client._headers == {}


def test_default_port_counts_as_the_same_origin():
    assert _client("https://api.example", trusted="https://API.example:443").sends_api_key


class _Recorder:
    """A real local HTTP server that records the X-API-Key of each request."""

    def __init__(self, redirect_to: str | None = None) -> None:
        keys: list[str | None] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                keys.append(self.headers.get("X-API-Key"))
                body = b"{}" if not redirect_to else b""
                self.send_response(302 if redirect_to else 200)
                if redirect_to:
                    self.send_header("Location", redirect_to + self.path)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.keys = keys
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def servers():
    created: list[_Recorder] = []

    def make(**kwargs) -> _Recorder:
        created.append(_Recorder(**kwargs))
        return created[-1]

    yield make
    for server in created:
        server.close()


def test_key_reaches_the_trusted_server_but_not_another_one(servers):
    trusted, other = servers(), servers()

    GSTApiClient(trusted.url, api_key=KEY, trusted_url=trusted.url).health()
    GSTApiClient(other.url, api_key=KEY, trusted_url=trusted.url).health()

    assert trusted.keys == [KEY]
    assert other.keys == [None]


def test_redirects_are_not_followed_so_the_key_cannot_be_forwarded(servers):
    other = servers()
    trusted = servers(redirect_to=other.url)

    with pytest.raises(APIError, match="redirect"):
        GSTApiClient(trusted.url, api_key=KEY, trusted_url=trusted.url).history()

    assert other.keys == []


# --- Request size limits -----------------------------------------------------------------------


@pytest.fixture
def api(make_service):
    service = make_service()
    app.dependency_overrides[get_invoice_service] = lambda: service
    with TestClient(app) as client:
        invoice_id, _, _ = service.upload("v.pdf", render_pdf(valid_intra_state()))
        yield client, service, f"/invoices/{invoice_id}/validate", invoice_id
    app.dependency_overrides.clear()


def _line(**values):
    return {"description": "x", "hsn_sac": "8471", "taxable_value": "1", **values}


@pytest.mark.parametrize(
    ("invoice", "named"),
    [
        ({"line_items": [_line()] * (MAX_LINE_ITEMS + 1)}, "line_items"),
        ({"line_items": [_line(description="d" * (MAX_TEXT_LENGTH + 1))]}, "line_items[1].description"),
        ({"line_items": [_line(hsn_sac="8" * (MAX_VALUE_LENGTH + 1))]}, "line_items[1].hsn_sac"),
        ({"supplier_name": "s" * (MAX_TEXT_LENGTH + 1)}, "supplier_name"),
        ({"invoice_number": "1" * (MAX_VALUE_LENGTH + 1)}, "invoice_number"),
        ({"total_invoice_value": "9" * (MAX_VALUE_LENGTH + 1)}, "total_invoice_value"),
        ({"supply_indicators": ["LUT"] * 51}, "supply_indicators"),
    ],
)
def test_oversized_corrections_are_rejected(api, invoice, named):
    client, service, url, invoice_id = api

    response = client.post(url, json={"invoice": invoice})

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_value"
    assert named in response.json()["detail"]
    assert "ddddd" not in response.text and "sssss" not in response.text  # values are not echoed
    assert service.repository.corrections(invoice_id) == []


def test_corrections_at_the_limits_are_accepted(api):
    client, _, url, _ = api
    invoice = {"supplier_name": "s" * MAX_TEXT_LENGTH, "line_items": [_line()] * MAX_LINE_ITEMS}
    assert client.post(url, json={"invoice": invoice}).status_code == 200


def _oversized_json() -> bytes:
    return json.dumps({"invoice": {"supplier_name": "s" * (2 * 1024 * 1024)}}).encode()


def test_oversized_json_body_is_rejected(api):
    client, _, url, _ = api
    response = client.post(url, content=_oversized_json(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert response.json() == {"error": "request_too_large", "detail": "The request body exceeds the 2 MB limit."}


def test_oversized_chunked_json_body_is_rejected(api):
    client, _, url, _ = api
    body = _oversized_json()
    chunks = (body[i : i + 65536] for i in range(0, len(body), 65536))  # no Content-Length header

    response = client.post(url, content=chunks, headers={"Content-Type": "application/json"})

    assert response.status_code == 413
    assert response.json()["error"] == "request_too_large"


def test_long_runs_of_spaces_do_not_stall_invoice_number_tidying():
    # The previous pattern was quadratic: this input took minutes.
    started = time.perf_counter()
    # The slow case is a run of spaces that is not followed by a separator.
    assert normalize_invoice_number("INV / 1" + " " * 500_000 + "7") == "INV/1 7"
    assert time.perf_counter() - started < 2


# --- Container build context -------------------------------------------------------------------


def test_secrets_and_private_data_are_kept_out_of_the_docker_image():
    ignored = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    for pattern in (".env", ".env.*", "data/uploads", "data/*.db", "reports", ".git"):
        assert pattern in ignored


def test_env_example_has_no_inline_comments():
    # `docker run --env-file` would read "value   # comment" as the value.
    for line in (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            assert "#" not in line, line
