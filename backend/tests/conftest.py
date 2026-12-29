"""Test fixtures. Force SQLite in-memory before app modules are imported."""
from __future__ import annotations

import os

os.environ["VNS_DATABASE_URL"] = "sqlite://"
os.environ["VNS_REDIS_URL"] = "redis://localhost:6379/0"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.app.models  # noqa: F401  (register tables on Base.metadata)
from backend.app import db as db_mod
from backend.app.config import settings
from backend.app.db import Base
from backend.app.main import app


@pytest.fixture()
def db_engine(tmp_path):
    # File-based (not in-memory StaticPool): concurrent sessions — e.g. the
    # SSE poller and a test thread mutating a job — then get separate
    # connections with real transaction isolation instead of one shared one.
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture()
def client(db_engine):
    """TestClient whose app reads the same SQLite DB the session fixture uses."""
    original = db_mod.SessionLocal
    db_mod.SessionLocal = sessionmaker(bind=db_engine, expire_on_commit=False)
    try:
        with TestClient(app) as c:
            yield c
    finally:
        db_mod.SessionLocal = original


@pytest.fixture()
def session(client):
    """DB session sharing the app's engine. Depends on client so patching is active."""
    with db_mod.SessionLocal() as s:
        yield s


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Job artifact root points at a temp dir; endpoints read settings at call time."""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


@pytest.fixture()
def enqueue_mock(monkeypatch):
    """Record queue dispatches instead of talking to Redis."""
    calls: list[tuple] = []

    def _enqueue(task: str, *args, **kwargs) -> str:
        calls.append((task, args, kwargs))
        return "rq-job-id"

    monkeypatch.setattr("backend.app.queue.enqueue", _enqueue)
    return calls


@pytest.fixture()
def auth_headers(client, enqueue_mock, data_dir):
    """Register two users through the API; return (headers_a, headers_b, emails)."""

    def _register(email: str, password: str = "correct-horse-battery") -> dict:
        resp = client.post("/api/auth/register", json={"email": email, "password": password})
        assert resp.status_code == 201, resp.text
        login = client.post("/api/auth/login", json={"email": email, "password": password})
        assert login.status_code == 200, login.text
        token = login.json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    headers_a = _register("alice@example.com")
    headers_b = _register("bob@example.com")
    return headers_a, headers_b


@pytest.fixture()
def make_url_job(client, auth_headers, enqueue_mock, data_dir):
    """Create a URL job for user A via the API; return its job dict."""
    headers_a, _ = auth_headers
    resp = client.post(
        "/api/jobs/url",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
        headers=headers_a,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()
