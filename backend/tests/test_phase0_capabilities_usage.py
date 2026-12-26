"""Tests unitarios y de integracion de Fase 0 (APP_MODE, CORS, capabilities, init_db y tokens)."""
from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app import config
from app.db import database
from app.main import app
from app.services import ai_router


def test_app_mode_defaults_to_local_and_supports_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_MODE", raising=False)
    assert config.get_app_mode() == "local"
    assert config.is_cloud_mode() is False

    monkeypatch.setenv("APP_MODE", "local")
    assert config.get_app_mode() == "local"
    assert config.is_cloud_mode() is False

    monkeypatch.setenv("APP_MODE", "CLOUD")
    assert config.get_app_mode() == "cloud"
    assert config.is_cloud_mode() is True

    monkeypatch.setenv("APP_MODE", "  cloud  ")
    assert config.get_app_mode() == "cloud"
    assert config.is_cloud_mode() is True


def test_app_mode_rejects_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_MODE", "staging")
    with pytest.raises(ValueError, match="APP_MODE invalido"):
        config.get_app_mode()
    with pytest.raises(ValueError, match="APP_MODE invalido"):
        config.is_cloud_mode()


def test_cors_origins_and_database_url_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert config.get_cors_origins() == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]
    assert config.get_database_url() == ""

    monkeypatch.setenv(
        "CORS_ORIGINS",
        " https://app.brotal.cl/ , https://brotal.cl , https://app.brotal.cl ",
    )
    assert config.get_cors_origins() == ["https://app.brotal.cl", "https://brotal.cl"]

    monkeypatch.setenv("CORS_ORIGINS", "*")
    assert config.get_cors_origins() == ["*"]

    monkeypatch.setenv("CORS_ORIGINS", " ,  , ")
    assert config.get_cors_origins() == list(config.DEFAULT_CORS_ORIGINS)

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/brotal")
    assert config.get_database_url() == "postgresql://user:pass@localhost:5432/brotal"


def test_main_cors_middleware_uses_config_origins(client: TestClient) -> None:
    cors_mw = [mw for mw in app.user_middleware if mw.cls is CORSMiddleware]
    assert len(cors_mw) == 1
    assert cors_mw[0].kwargs["allow_origins"] == config.CORS_ORIGINS

    ok_resp = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert ok_resp.status_code == 200
    assert ok_resp.headers.get("access-control-allow-origin") == "http://localhost:5173"

    blocked_resp = client.get("/health", headers={"Origin": "https://untrusted.example"})
    assert blocked_resp.status_code == 200
    assert "access-control-allow-origin" not in blocked_resp.headers


def test_pyproject_keeps_cloud_dependencies_optional() -> None:
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    base_deps = [d.lower() for d in data["project"]["dependencies"]]
    cloud_deps = [d.lower() for d in data["project"]["optional-dependencies"]["cloud"]]

    assert cloud_deps, "Se espera extra opcional [project.optional-dependencies].cloud"
    for cloud_pkg in ("psycopg", "pyjwt", "boto3"):
        assert any(cloud_pkg in dep for dep in cloud_deps), f"Falta {cloud_pkg} en extra cloud"
        assert all(cloud_pkg not in dep for dep in base_deps), f"{cloud_pkg} no debe estar en base"


def test_get_conn_does_not_run_init_db_per_request(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_init_db = database.init_db

    def tracked_init_db() -> None:
        nonlocal calls
        calls += 1
        real_init_db()

    monkeypatch.setattr(database, "init_db", tracked_init_db)

    # Consumir get_conn directamente no debe re-ejecutar init_db()
    gen = database.get_conn()
    conn = next(gen)
    try:
        row = conn.execute("SELECT id FROM user_profile WHERE id = 1;").fetchone()
        assert row is not None and row["id"] == 1
    finally:
        with pytest.raises(StopIteration):
            next(gen)
    assert calls == 0

    # Multiples requests HTTP tras el lifespan tampoco deben ejecutar init_db()
    r1 = client.get("/api/v1/profile")
    r2 = client.get("/api/v1/profile")
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert calls == 0


def test_capabilities_endpoint_in_local_and_cloud_modes(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_version = config.get_app_version()

    monkeypatch.delenv("APP_MODE", raising=False)
    local_resp = client.get("/api/v1/capabilities")
    assert local_resp.status_code == 200
    assert local_resp.json() == {
        "mode": "local",
        "auth_required": False,
        "byok_enabled": True,
        "ollama_enabled": True,
        "updater_enabled": True,
        "quota_enabled": False,
        "version": expected_version,
    }

    monkeypatch.setenv("APP_MODE", "cloud")
    cloud_resp = client.get("/api/v1/capabilities")
    assert cloud_resp.status_code == 200
    assert cloud_resp.json() == {
        "mode": "cloud",
        "auth_required": True,
        "byok_enabled": False,
        "ollama_enabled": False,
        "updater_enabled": False,
        "quota_enabled": True,
        "version": expected_version,
    }

    # El endpoint existente /api/system/version sigue operativo
    ver_resp = client.get("/api/system/version")
    assert ver_resp.status_code == 200
    assert ver_resp.json()["current_version"] == expected_version


def test_ai_completion_defaults_are_backward_compatible() -> None:
    comp = ai_router.AiCompletion(text="hola", provider="groq", model="llama-3.3-70b-versatile")
    assert comp.input_tokens == 0
    assert comp.output_tokens == 0
    assert comp.estimated_cost_microusd == 0


def test_estimate_completion_cost_microusd_rates_and_edge_cases() -> None:
    # 1000 * 0.59 + 500 * 0.79 = 590 + 395 = 985 microUSD
    assert (
        ai_router.estimate_completion_cost_microusd(
            "groq", "llama-3.3-70b-versatile", 1000, 500
        )
        == 985
    )
    # 2000 * 0.05 + 1000 * 0.08 = 180 microUSD
    assert (
        ai_router.estimate_completion_cost_microusd(
            "groq", "llama-3.1-8b-instant", 2000, 1000
        )
        == 180
    )
    # 1000 * 0.30 + 400 * 2.50 = 1300 microUSD
    assert (
        ai_router.estimate_completion_cost_microusd("gemini", "gemini-2.5-flash", 1000, 400)
        == 1300
    )
    # Coincidencia por prefijo mas largo y normalizacion de prefijo "models/"
    assert (
        ai_router.estimate_completion_cost_microusd(
            "gemini", "models/gemini-2.5-flash-lite-001", 1000, 1000
        )
        == 500
    )
    # Ollama local siempre es $0
    assert ai_router.estimate_completion_cost_microusd("ollama", "llama3.2", 5000, 2000) == 0
    assert (
        ai_router.estimate_completion_cost_microusd(
            "ollama", "llama-3.3-70b-versatile", 5000, 2000
        )
        == 0
    )
    # Fallback conservador por proveedor para modelo desconocido
    assert ai_router.estimate_completion_cost_microusd("groq", "future-model-x", 1000, 1000) == 1380
    # Entradas vacias/negativas/invalidas -> 0
    assert ai_router.estimate_completion_cost_microusd("groq", "llama-3.3-70b-versatile", 0, 0) == 0
    assert (
        ai_router.estimate_completion_cost_microusd("groq", "llama-3.3-70b-versatile", -10, -5)
        == 0
    )
    assert ai_router.estimate_completion_cost_microusd("unknown", "custom", 1000, 1000) == 0


def test_call_groq_extracts_usage_tokens_and_estimated_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key_placeholder")

    def fake_post(url: str, **_kwargs: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=request,
            json={
                "choices": [{"message": {"content": "Respuesta Groq"}}],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                },
            },
        )

    monkeypatch.setattr(ai_router.httpx, "post", fake_post)
    comp = ai_router.call_groq(
        [{"role": "user", "content": "hola"}],
        model="llama-3.3-70b-versatile",
    )
    assert comp.text == "Respuesta Groq"
    assert comp.provider == "groq"
    assert comp.model == "llama-3.3-70b-versatile"
    assert comp.input_tokens == 1000
    assert comp.output_tokens == 500
    assert comp.estimated_cost_microusd == 985


def test_call_groq_handles_missing_or_malformed_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key_placeholder")

    def fake_post(url: str, **_kwargs: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=request,
            json={
                "choices": [{"message": {"content": "Sin usage"}}],
                "usage": None,
            },
        )

    monkeypatch.setattr(ai_router.httpx, "post", fake_post)
    comp = ai_router.call_groq([{"role": "user", "content": "hola"}])
    assert comp.text == "Sin usage"
    assert comp.input_tokens == 0
    assert comp.output_tokens == 0
    assert comp.estimated_cost_microusd == 0


def test_call_gemini_extracts_usage_metadata_and_estimated_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test_gemini_key_placeholder")

    def fake_post(url: str, **_kwargs: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=request,
            json={
                "candidates": [{"content": {"parts": [{"text": "Respuesta Gemini"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 400,
                    "totalTokenCount": 1400,
                },
            },
        )

    monkeypatch.setattr(ai_router.httpx, "post", fake_post)
    comp = ai_router.call_gemini(
        [{"role": "user", "content": "hola"}],
        model="gemini-2.5-flash",
    )
    assert comp.text == "Respuesta Gemini"
    assert comp.provider == "gemini"
    assert comp.model == "gemini-2.5-flash"
    assert comp.input_tokens == 1000
    assert comp.output_tokens == 400
    assert comp.estimated_cost_microusd == 1300


def test_call_gemini_handles_missing_usage_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test_gemini_key_placeholder")

    def fake_post(url: str, **_kwargs: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=request,
            json={
                "candidates": [{"content": {"parts": [{"text": "Gemini sin usage"}]}}],
            },
        )

    monkeypatch.setattr(ai_router.httpx, "post", fake_post)
    comp = ai_router.call_gemini(
        [{"role": "user", "content": "hola"}],
        model="gemini-3.1-flash-lite",
    )
    assert comp.text == "Gemini sin usage"
    assert comp.input_tokens == 0
    assert comp.output_tokens == 0
    assert comp.estimated_cost_microusd == 0


def test_call_ollama_extracts_eval_counts_with_zero_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:11434")

    def fake_post(url: str, **_kwargs: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=request,
            json={
                "message": {"content": "Respuesta Ollama"},
                "prompt_eval_count": 320,
                "eval_count": 140,
            },
        )

    monkeypatch.setattr(ai_router.httpx, "post", fake_post)
    comp = ai_router.call_ollama([{"role": "user", "content": "hola"}], model="llama3.2")
    assert comp.text == "Respuesta Ollama"
    assert comp.provider == "ollama"
    assert comp.model == "llama3.2"
    assert comp.input_tokens == 320
    assert comp.output_tokens == 140
    assert comp.estimated_cost_microusd == 0
