"""Auth surface: register, login, bearer dependency."""
from __future__ import annotations

import time

import jwt

from backend.app.config import settings


def _register(client, email="alice@example.com", password="correct-horse-battery"):
    return client.post("/api/auth/register", json={"email": email, "password": password})


def _login(client, email="alice@example.com", password="correct-horse-battery"):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def test_register_ok(client):
    resp = _register(client)
    assert resp.status_code == 201
    body = resp.json()
    assert body["email"] == "alice@example.com"
    assert body["id"]


def test_register_duplicate_email_409(client):
    assert _register(client).status_code == 201
    resp = _register(client)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "email_taken"


def test_register_weak_password_422(client):
    resp = _register(client, password="short")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "weak_password"


def test_register_invalid_email_422(client):
    resp = _register(client, email="not-an-email")
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "invalid_email"


def test_login_ok_returns_jwt(client):
    _register(client)
    resp = _login(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    payload = jwt.decode(
        body["access_token"], settings.jwt_secret, algorithms=[settings.jwt_algorithm]
    )
    assert payload["sub"]
    assert payload["exp"] > int(time.time())


def test_login_wrong_password_401(client):
    _register(client)
    resp = _login(client, password="wrong-password")
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "invalid_credentials"


def test_login_unknown_user_401(client):
    resp = _login(client, email="ghost@example.com")
    assert resp.status_code == 401
