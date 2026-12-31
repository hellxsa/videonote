"""UI-editable LLM gateway config: API surface + build_job_config precedence.

2026-12-31: the gateway (base_url/api_key/model) is editable from the UI;
the DB row overrides the env fallback per job (no restart needed). The API
never returns the full key. Any logged-in user may edit (local-network MVP
tradeoff; the admin-token gate is the documented follow-up).
"""
from __future__ import annotations

from backend.app import db as db_mod
from backend.app.config import settings
from backend.app.models import LlmGatewayConfig
from backend.workers.config import build_job_config

# --- API surface -----------------------------------------------------------


def test_get_requires_auth(client):
    resp = client.get("/api/llm-config")
    assert resp.status_code == 401


def test_get_unconfigured(client, auth_headers):
    headers_a, _ = auth_headers
    resp = client.get("/api/llm-config", headers=headers_a)
    assert resp.status_code == 200
    assert resp.json() == {
        "configured": False,
        "base_url": "",
        "model": "",
        "api_key_masked": "",
        "max_context_tokens": 131072,
    }


def test_put_then_get_masks_key(client, auth_headers):
    headers_a, _ = auth_headers
    resp = client.put(
        "/api/llm-config",
        headers=headers_a,
        json={
            "base_url": "http://gw.example:8082/v1",
            "api_key": "sk-secret-key-1234",
            "model": "m1",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is True
    assert body["api_key_masked"].endswith("1234")
    # The full key never leaves the API — not in the PUT response, not in GET.
    assert "sk-secret-key-1234" not in str(body)

    got = client.get("/api/llm-config", headers=headers_a).json()
    assert got["base_url"] == "http://gw.example:8082/v1"
    assert got["model"] == "m1"
    assert "sk-secret-key-1234" not in str(got)


def test_put_empty_key_keeps_stored_key(client, auth_headers):
    """Empty api_key in a PUT means "keep the stored key" — the UI shows the
    mask as a placeholder and only sends a key when the user typed one."""
    headers_a, _ = auth_headers
    client.put(
        "/api/llm-config",
        headers=headers_a,
        json={"base_url": "http://gw:1/v1", "api_key": "keepme1234", "model": "m"},
    )
    resp = client.put(
        "/api/llm-config",
        headers=headers_a,
        json={"base_url": "http://gw:2/v1", "api_key": "", "model": "m2"},
    )
    body = resp.json()
    assert body["base_url"] == "http://gw:2/v1"
    assert body["model"] == "m2"
    assert body["api_key_masked"].endswith("1234")  # key survived


def test_partial_config_not_marked_configured(client, auth_headers):
    headers_a, _ = auth_headers
    resp = client.put(
        "/api/llm-config",
        headers=headers_a,
        json={"base_url": "http://gw:1/v1", "api_key": "", "model": ""},
    )
    assert resp.json()["configured"] is False


# --- build_job_config precedence --------------------------------------------


def _set_db_row(base_url: str, api_key: str, model: str) -> None:
    with db_mod.SessionLocal() as s:
        row = s.get(LlmGatewayConfig, 1)
        if row is None:
            row = LlmGatewayConfig(id=1)
            s.add(row)
        row.base_url, row.api_key, row.model = base_url, api_key, model
        s.commit()


def test_db_config_overrides_env(client, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://env:1/v1")
    monkeypatch.setattr(settings, "llm_api_key", "envkey")
    monkeypatch.setattr(settings, "llm_model", "env-model")
    _set_db_row("http://db:2/v1", "dbkey", "db-model")

    cfg = build_job_config(data_dir / "jobs" / "x")
    assert cfg.llm is not None
    assert cfg.llm.base_url == "http://db:2/v1"
    assert cfg.llm.api_key == "dbkey"
    assert cfg.llm.model == "db-model"


def test_env_fallback_when_db_unset(client, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://env:1/v1")
    monkeypatch.setattr(settings, "llm_api_key", "envkey")
    monkeypatch.setattr(settings, "llm_model", "env-model")

    cfg = build_job_config(data_dir / "jobs" / "x")
    assert cfg.llm is not None
    assert cfg.llm.base_url == "http://env:1/v1"


def test_incomplete_db_config_falls_back_to_env(client, data_dir, monkeypatch):
    """A DB row missing any of the three fields is not a complete override."""
    monkeypatch.setattr(settings, "llm_base_url", "http://env:1/v1")
    monkeypatch.setattr(settings, "llm_api_key", "envkey")
    _set_db_row("http://db:2/v1", "", "")

    cfg = build_job_config(data_dir / "jobs" / "x")
    assert cfg.llm is not None
    assert cfg.llm.base_url == "http://env:1/v1"


def test_no_config_anywhere_is_none(client, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", "")

    cfg = build_job_config(data_dir / "jobs" / "x")
    assert cfg.llm is None


# --- context window (128k, 2026-12-31) --------------------------------------


def test_put_context_window_roundtrips(client, auth_headers):
    headers_a, _ = auth_headers
    resp = client.put(
        "/api/llm-config",
        headers=headers_a,
        json={
            "base_url": "http://gw:1/v1",
            "api_key": "k",
            "model": "m",
            "max_context_tokens": 65536,
        },
    )
    assert resp.json()["max_context_tokens"] == 65536
    got = client.get("/api/llm-config", headers=headers_a).json()
    assert got["max_context_tokens"] == 65536


def test_context_window_clamped(client, auth_headers):
    headers_a, _ = auth_headers
    resp = client.put(
        "/api/llm-config",
        headers=headers_a,
        json={"base_url": "http://gw:1/v1", "model": "m", "max_context_tokens": 100},
    )
    assert resp.status_code == 422


def test_db_context_reaches_job_config(client, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://env:1/v1")
    monkeypatch.setattr(settings, "llm_api_key", "envkey")
    with db_mod.SessionLocal() as s:
        row = LlmGatewayConfig(id=1)
        row.base_url, row.api_key, row.model = "http://db:2/v1", "dbkey", "db-model"
        row.max_context_tokens = 262144
        s.add(row)
        s.commit()

    cfg = build_job_config(data_dir / "jobs" / "x")
    assert cfg.llm is not None
    assert cfg.llm.max_context_tokens == 262144


def test_env_fallback_context_defaults_to_128k(client, data_dir, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://env:1/v1")
    monkeypatch.setattr(settings, "llm_api_key", "envkey")

    cfg = build_job_config(data_dir / "jobs" / "x")
    assert cfg.llm is not None
    assert cfg.llm.max_context_tokens == 131072


def test_chunk_budget_derivation():
    """128k window -> ~96k input chunks; tiny windows floor at the vendored
    12k baseline; the 32768 headroom covers prompts + reasoning."""
    from engine.config import LLMConfig
    from engine.llm_base import chunk_budget

    assert LLMConfig(base_url="u", api_key="k", model="m").max_context_tokens == 131072
    assert chunk_budget(131072) == 98304
    assert chunk_budget(262144) == 229376
    assert chunk_budget(8192) == 12000  # floor: never below the vendored default
