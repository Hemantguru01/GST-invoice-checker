"""Production API-key strength and database health reporting. All values are synthetic."""

import sqlite3

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

import app.main as main_module
from app.api.dependencies import get_invoice_service
from app.core.config import MIN_PRODUCTION_API_KEY_LENGTH, Settings
from app.main import app

GOOD_KEY = "k" * MIN_PRODUCTION_API_KEY_LENGTH  # synthetic: exactly the minimum length


def _create(monkeypatch, **settings):
    monkeypatch.setattr(main_module, "get_settings", lambda: Settings(_env_file=None, **settings))
    return main_module.create_app()


# --- production API key length -------------------------------------------------------------------


def test_minimum_length_is_32():
    assert MIN_PRODUCTION_API_KEY_LENGTH == 32


def test_production_accepts_a_key_of_exactly_the_minimum_length(monkeypatch):
    assert _create(monkeypatch, environment="production", api_key=SecretStr(GOOD_KEY)) is not None


@pytest.mark.parametrize("length", [3, 9, 31])
def test_production_refuses_a_short_key(monkeypatch, length):
    key = ("Qx7" * 11)[:length]  # a pattern that cannot occur in the error message
    with pytest.raises(RuntimeError, match="at least 32") as info:
        _create(monkeypatch, environment="production", api_key=SecretStr(key))
    assert key not in str(info.value)  # the message never repeats the key


def test_padding_does_not_count_towards_the_length(monkeypatch):
    padded = "  " + "p" * 31 + "  "
    with pytest.raises(RuntimeError, match="at least 32"):
        _create(monkeypatch, environment="production", api_key=SecretStr(padded))


def test_production_still_refuses_a_missing_or_blank_key(monkeypatch):
    for key in (None, SecretStr(""), SecretStr("   ")):
        with pytest.raises(RuntimeError, match="requires API_KEY to be set"):
            _create(monkeypatch, environment="production", api_key=key)


def test_environment_name_is_case_insensitive_for_the_rule(monkeypatch):
    with pytest.raises(RuntimeError, match="at least 32"):
        _create(monkeypatch, environment="Production", api_key=SecretStr("short"))


@pytest.mark.parametrize("key", [None, SecretStr("short")])
def test_development_behaviour_is_unchanged(monkeypatch, key):
    assert _create(monkeypatch, environment="development", api_key=key) is not None


# --- database health -----------------------------------------------------------------------------


@pytest.fixture
def health_client(make_service):
    service = make_service()
    app.dependency_overrides[get_invoice_service] = lambda: service
    with TestClient(app) as client:
        yield client, service
    app.dependency_overrides.clear()


def _assert_no_internals(text: str, service) -> None:
    lowered = text.lower()
    internals = (str(service.settings.database_path), str(service.settings.data_dir))
    for secret in (*internals, "sqlite", "malformed", "traceback"):
        assert secret.lower() not in lowered


def test_health_reports_a_working_database(health_client):
    client, _ = health_client
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert res.json()["database"] == "ok"


def test_health_detects_a_corrupt_database(health_client):
    client, service = health_client
    service.settings.database_path.write_bytes(b"this is not a sqlite database " * 200)
    res = client.get("/health")
    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "degraded"
    assert body["database"] == "unavailable"
    _assert_no_internals(res.text, service)


def test_health_detects_a_database_without_its_table(health_client):
    client, service = health_client
    path = service.settings.database_path
    path.unlink()
    sqlite3.connect(path).close()  # a valid but empty database
    res = client.get("/health")
    assert res.status_code == 503
    assert res.json()["database"] == "unavailable"


def test_health_detects_an_inaccessible_database(health_client, monkeypatch):
    client, service = health_client

    def refuse(self):
        raise sqlite3.OperationalError("unable to open database file: /secret/path/invoices.db")

    monkeypatch.setattr(type(service.repository), "_connect", refuse)
    res = client.get("/health")
    assert res.status_code == 503
    assert res.json()["database"] == "unavailable"
    assert "/secret/path" not in res.text
    _assert_no_internals(res.text, service)


def test_health_reports_when_the_service_cannot_even_be_built(make_service):
    def broken():
        raise sqlite3.DatabaseError("file is not a database: C:/private/dir/invoices.db")

    app.dependency_overrides[get_invoice_service] = broken
    try:
        with TestClient(app) as client:  # start-up must survive the broken database
            res = client.get("/health")
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "degraded"
    assert body["database"] == "unavailable"
    assert body["reference_data_version"]
    assert "private" not in res.text
    assert "invoices.db" not in res.text


def test_a_healthy_database_does_not_open_the_probe_to_other_failures(make_service):
    """Only database errors become a 503; any other failure is still a plain internal error."""

    def broken():
        raise ValueError("something else")

    app.dependency_overrides[get_invoice_service] = broken
    try:
        client = TestClient(app, raise_server_exceptions=False)
        res = client.get("/health")
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 500
    assert res.json() == {"error": "internal_error", "detail": "An unexpected error occurred."}


def test_health_stays_open_without_an_api_key(make_service):
    service = make_service()
    app.dependency_overrides[get_invoice_service] = lambda: service
    try:
        from app.core.config import get_settings

        app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, api_key=SecretStr("x" * 40))
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
    finally:
        app.dependency_overrides.clear()
