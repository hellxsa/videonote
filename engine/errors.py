"""Typed engine errors with stable machine-readable codes.

The backend maps ``EngineError.code`` onto ``jobs.error_code``; codes are
part of the engine's public contract and must not change casually.
"""
from __future__ import annotations


class EngineError(Exception):
    """Base class for all engine errors. Subclasses carry a stable code."""

    code = "engine_error"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class PlatformUnsupportedError(EngineError):
    """URL/platform is out of MVP scope (login-gated or unknown to the engine).

    Stable code: ``platform_unsupported``.
    """

    code = "platform_unsupported"


class EngineConfigError(EngineError):
    """JobConfig is missing something the requested stage genuinely needs
    (e.g. transcriber="groq" without cfg.groq).

    Stable code: ``engine_config``.
    """

    code = "engine_config"
