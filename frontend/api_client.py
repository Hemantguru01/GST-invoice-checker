"""Thin HTTP client for the FastAPI backend."""

from __future__ import annotations

import os
from typing import Any

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

DEFAULT_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000")
# Sent as X-API-Key when the backend requires authentication. Read from the environment only.
API_KEY = os.getenv("API_KEY") or None


class APIError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of a plain http(s) URL, or None if it is anything unusual.

    Uses the parser that requests itself connects with, so both always agree on the host."""
    if "\\" in url:
        return None
    try:
        parts = parse_url(url)
    except LocationParseError:
        return None
    if parts.scheme not in ("http", "https") or not parts.host or parts.auth:
        return None
    return parts.scheme, parts.host.lower(), parts.port or (443 if parts.scheme == "https" else 80)


class GSTApiClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 180.0,
        api_key: str | None = API_KEY,
        trusted_url: str = DEFAULT_BASE_URL,
    ) -> None:
        """The API key is sent only when `base_url` is the same server (scheme, host and port) as
        `trusted_url`, which comes from the operator's configuration rather than from user input."""
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        origin = _origin(self.base_url)
        self.sends_api_key = bool(api_key) and origin is not None and origin == _origin(trusted_url)
        self._headers = {"X-API-Key": api_key} if api_key and self.sends_api_key else {}

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            # No redirects: requests would forward X-API-Key to wherever the server pointed.
            response = requests.request(
                method,
                f"{self.base_url}{path}",
                timeout=self.timeout,
                headers=self._headers,
                allow_redirects=False,
                **kwargs,
            )
        except requests.ConnectionError as exc:
            raise APIError(f"Cannot reach the backend at {self.base_url}. Is the FastAPI server running?") from exc
        except requests.Timeout as exc:
            raise APIError("The backend took too long to respond.") from exc
        except requests.RequestException as exc:
            raise APIError(f"The request to {self.base_url} failed. Check the backend URL.") from exc
        if 300 <= response.status_code < 400:
            raise APIError("The backend answered with a redirect, which is not followed.", response.status_code)
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                detail = response.text
            raise APIError(str(detail), response.status_code)
        return response

    def health(self) -> dict[str, Any]:
        try:
            return self._request("GET", "/health").json()
        except ValueError as exc:
            raise APIError(f"{self.base_url} did not answer like the GST Invoice Checker backend.") from exc

    def upload(self, filename: str, content: bytes, content_type: str) -> dict[str, Any]:
        files = {"file": (filename, content, content_type)}
        return self._request("POST", "/invoices/upload", files=files).json()

    def validate(self, invoice_id: str, invoice: dict[str, Any] | None = None, use_llm: bool = True) -> dict[str, Any]:
        body: dict[str, Any] = {"use_llm": use_llm}
        if invoice is not None:
            body["invoice"] = invoice
        return self._request("POST", f"/invoices/{invoice_id}/validate", json=body).json()

    def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        return self._request("GET", f"/invoices/{invoice_id}").json()

    def report(self, invoice_id: str) -> dict[str, Any]:
        return self._request("GET", f"/invoices/{invoice_id}/report").json()

    def report_text(self, invoice_id: str, fmt: str) -> str:
        return self._request("GET", f"/invoices/{invoice_id}/report", params={"format": fmt}).text

    def file(self, invoice_id: str) -> bytes:
        return self._request("GET", f"/invoices/{invoice_id}/file").content

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._request("GET", "/invoices", params={"limit": limit}).json()

    def delete(self, invoice_id: str) -> None:
        self._request("DELETE", f"/invoices/{invoice_id}")
