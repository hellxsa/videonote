"""Test fixtures. Force SQLite in-memory before app modules are imported."""
from __future__ import annotations

import os

os.environ["VNS_DATABASE_URL"] = "sqlite://"
os.environ["VNS_REDIS_URL"] = "redis://localhost:6379/0"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import backend.app.models  # noqa: F401  (register tables on Base.metadata)
from backend.app import db as db_mod
from backend.app.db import Base
from backend.app.main import app


@pytest.fixture()
def db_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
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
