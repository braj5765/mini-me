import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

import dbutil
from app import db
from app.config import get_settings


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", dbutil.database_url(tmp_path, "err"))
    get_settings.cache_clear(); db.get_engine.cache_clear()
    from app.main import app
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    monkeypatch.undo()
    db.get_engine.cache_clear()


def test_healthz_ok(client):
    assert client.get("/healthz").json()["ok"] is True


def test_healthz_reports_503_when_the_database_is_down(client, monkeypatch):
    def down():
        raise OperationalError("select 1", {}, Exception("connection refused"))
    monkeypatch.setattr(db, "get_engine", down)
    r = client.get("/healthz")
    assert r.status_code == 503 and r.json()["ok"] is False and r.headers["retry-after"] == "5"


def test_database_error_in_a_route_is_a_503_not_a_crash(client, monkeypatch):
    from app import main
    from app.main import app

    @app.get("/_boom_db")
    def boom_db():
        raise OperationalError("insert ... secret message text", {"t": "secret message text"}, Exception("x"))
    r = client.get("/_boom_db")
    assert r.status_code == 503 and "secret" not in r.text


def test_unknown_error_is_a_plain_500_and_the_log_has_no_text(client, caplog):
    from app.main import app

    @app.get("/_boom")
    def boom():
        raise ValueError("secret message text")
    with caplog.at_level("DEBUG"):
        r = client.get("/_boom")
    assert r.status_code == 500 and r.json() == {"detail": "Something went wrong."}
    assert "secret" not in caplog.text and "ValueError" in caplog.text


def test_engine_hides_parameters():
    get_settings.cache_clear(); db.get_engine.cache_clear()
    assert db.get_engine().hide_parameters is True
    db.get_engine.cache_clear()
