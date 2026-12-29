"""Email/password auth: register, login, JWT bearer dependency.

MVP contract (docs/CONTRACTS.md): argon2-cffi password hashing, PyJWT HS256,
no refresh tokens. Errors carry a machine-readable ``code`` in ``detail``.
"""
from __future__ import annotations

import re
import time
from typing import Annotated

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.config import settings
from backend.app.db import get_session
from backend.app.models import User

router = APIRouter(prefix="/api/auth", tags=["auth"])

DbSession = Annotated[Session, Depends(get_session)]

_hasher = PasswordHasher()

# Deliberately permissive RFC-ish check: local@domain.tld. Full syntax
# validation (email-validator) is not a locked dependency.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

MIN_PASSWORD_LENGTH = 8


class RegisterRequest(BaseModel):
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


def _unauthorized(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=401, detail={"code": code, "message": message})


def decode_bearer_user_id(request: Request) -> str:
    """Decode ``Authorization: Bearer <jwt>`` to its user id. No DB access.

    Raises 401 (with a distinguishing code) on missing, malformed, expired
    or subject-less tokens. Callers that need the User row look it up in
    their own session — long-lived responses (SSE) must not hold a DB
    connection for their lifetime.
    """
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise _unauthorized("not_authenticated", "Missing bearer token.")
    token = header[len("Bearer ") :].strip()
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError:
        raise _unauthorized("token_expired", "Session expired, please log in again.") from None
    except jwt.PyJWTError:
        raise _unauthorized("invalid_token", "Token is not valid.") from None
    user_id = payload.get("sub")
    if not user_id:
        raise _unauthorized("invalid_token", "Token carries no subject.")
    return str(user_id)


@router.post("/register", status_code=201)
def register(body: RegisterRequest, session: DbSession) -> dict:
    email = body.email.strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_email", "message": "Email address is not valid."},
        )
    if len(body.password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "weak_password",
                "message": f"Password must be at least {MIN_PASSWORD_LENGTH} characters.",
            },
        )
    existing = session.scalar(select(User).where(User.email == email))
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={"code": "email_taken", "message": "This email is already registered."},
        )
    user = User(email=email, password_hash=_hasher.hash(body.password))
    session.add(user)
    session.commit()
    return {"id": user.id, "email": user.email}


@router.post("/login")
def login(body: LoginRequest, session: DbSession) -> dict:
    email = body.email.strip().lower()
    user = session.scalar(select(User).where(User.email == email))
    if user is None:
        raise _unauthorized("invalid_credentials", "Email or password is incorrect.")
    try:
        _hasher.verify(user.password_hash, body.password)
    except (VerifyMismatchError, InvalidHashError):
        raise _unauthorized("invalid_credentials", "Email or password is incorrect.") from None
    now = int(time.time())
    payload = {
        "sub": user.id,
        "iat": now,
        "exp": now + settings.access_token_ttl_minutes * 60,
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": settings.access_token_ttl_minutes * 60,
    }


async def get_current_user(request: Request, session: DbSession) -> User:
    """FastAPI dependency: resolve ``Authorization: Bearer <jwt>`` to its user.

    Missing, malformed, expired or unknown-user tokens all raise 401 with a
    distinguishing ``code`` so the frontend can tell "log in again" from
    "your token is broken".
    """
    user_id = decode_bearer_user_id(request)
    user = session.get(User, user_id)
    if user is None:
        raise _unauthorized("invalid_token", "Token refers to an unknown user.")
    return user
