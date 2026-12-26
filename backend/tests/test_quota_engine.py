"""Tests obligatorios de Fase 2: motor de cuotas semanales, usage_events, bypass determinista, reset lunes, Plus vigente/expirado y circuit breaker global."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import sqlite3
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from app.cloud.auth import CurrentUser
from app.cloud.quota import (
    ACTION_QUOTA_COSTS,
    CloudQuotaGuard,
    QuotaExceededError,
    ServiceBudgetPausedError,
    estimate_ingest_units,
    get_daily_budget_state,
    get_weekly_quota_usage,
    record_usage_event,
    refund_weekly_units,
    reserve_weekly_units,
    set_clock_for_tests,
)
from app.config import (
    DEFAULT_CLOUD_DAILY_BUDGET_USD,
    db_path,
    fixtures_dir,
    get_cloud_daily_budget_usd,
)
from app.db.adapter import DbConnection
from app.db.database import SCHEMA_PATH, SCHEMA_POSTGRES_PATH, init_db
from app.routers import study as study_router
from app.services import ai_router

_TEST_JWT_SECRET = "brotal-cloud-phase2-quota-test-secret-256bits"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_jwt(payload: dict[str, Any], secret: str = _TEST_JWT_SECRET) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def _auth_headers(user_id: str, *, email: str | None = None) -> dict[str, str]:
    payload: dict[str, Any] = {
        "sub": user_id,
        "aud": "authenticated",
        "exp": int(time.time()) + 3600,
    }
    if email is not None:
        payload["email"] = email
    return {"Authorization": f"Bearer {_make_jwt(payload)}"}


def _make_wav_bytes(duration_seconds: int, *, sample_rate: int = 8000) -> bytes:
    """Genera un WAV PCM mono valido de duracion exacta (8 kHz, 1 byte/muestra -> 8 KB/s)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x80" * (sample_rate * duration_seconds))
    return buf.getvalue()


@pytest.fixture()
def cloud_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("APP_MODE", "cloud")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", _TEST_JWT_SECRET)
    monkeypatch.delenv("SUPABASE_JWKS_URL", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("CLOUD_FREE_WEEKLY_UNITS", raising=False)
    monkeypatch.delenv("CLOUD_PLUS_WEEKLY_UNITS", raising=False)
    monkeypatch.delenv("CLOUD_FREE_WEEKLY_MICROUSD_CAP", raising=False)
    monkeypatch.delenv("CLOUD_PLUS_WEEKLY_MICROUSD_CAP", raising=False)
    monkeypatch.delenv("CLOUD_DAILY_BUDGET_USD", raising=False)
    monkeypatch.delenv("CLOUD_QUOTA_TIMEZONE", raising=False)
    monkeypatch.delenv("CLOUD_MAX_STT_BYTES", raising=False)
    monkeypatch.delenv("CLOUD_MAX_STT_SECONDS", raising=False)
    yield
    set_clock_for_tests(None)


def _load_demo_pack() -> dict[str, Any]:
    return json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))


def _install_demo_course(client: TestClient, headers: dict[str, str]) -> str:
    res = client.post("/api/v1/courses/install-pack", headers=headers, json=_load_demo_pack())
    assert res.status_code == 200, res.text
    return str(res.json()["course_id"])


def _set_user_plan(user_id: str, plan: str, plan_expires_at: str | None = None) -> None:
    with sqlite3.connect(str(db_path())) as raw:
        raw.execute(
            "UPDATE users SET plan = ?, plan_expires_at = ? WHERE id = ?;",
            (plan, plan_expires_at, user_id),
        )
        raw.commit()


def _read_weekly_row(user_id: str, week_start_date: str) -> sqlite3.Row | None:
    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        return raw.execute(
            "SELECT * FROM weekly_quota WHERE user_id = ? AND week_start_date = ?;",
            (user_id, week_start_date),
        ).fetchone()


def _make_llm_http_mock(
    content: str | dict[str, Any],
    *,
    prompt_tokens: int = 1000,
    completion_tokens: int = 500,
    captured_models: list[str] | None = None,
    captured_urls: list[str] | None = None,
) -> Any:
    text_out = json.dumps(content, ensure_ascii=False) if isinstance(content, dict) else content

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        if captured_urls is not None:
            captured_urls.append(url)
        req = httpx.Request("POST", url)
        if "audio/transcriptions" in url:
            return httpx.Response(200, request=req, json={"text": "She goes to university every morning."})
        body = kwargs.get("json") or {}
        if captured_models is not None and isinstance(body, dict) and "model" in body:
            captured_models.append(str(body["model"]))
        if "generativelanguage.googleapis.com" in url:
            return httpx.Response(
                200,
                request=req,
                json={
                    "candidates": [{"content": {"parts": [{"text": text_out}]}}],
                    "usageMetadata": {
                        "promptTokenCount": prompt_tokens,
                        "candidatesTokenCount": completion_tokens,
                    },
                },
            )
        return httpx.Response(
            200,
            request=req,
            json={
                "choices": [{"message": {"content": text_out}}],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                },
            },
        )

    return fake_post


# ---------------- 1. Paridad SQLite/Postgres, migracion idempotente y cero INSERT OR ----------------


def test_schema_parity_usage_events_and_weekly_quota_and_no_insert_or(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sqlite_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    pg_sql = SCHEMA_POSTGRES_PATH.read_text(encoding="utf-8")

    for expected_token in (
        "CREATE TABLE IF NOT EXISTS usage_events",
        "CREATE TABLE IF NOT EXISTS weekly_quota",
        "idx_usage_events_user_created",
        "idx_usage_events_date_plan",
        "idx_weekly_quota_week",
        "input_tokens",
        "output_tokens",
        "cost_microusd",
        "quota_units",
        "cache_hit",
        "degraded",
        "usage_date",
        "week_start_date",
        "units_used",
        "units_limit",
        "microusd_used",
        "microusd_cap",
    ):
        assert expected_token in sqlite_sql, f"Falta {expected_token} en schema.sql"
        assert expected_token in pg_sql, f"Falta {expected_token} en schema_postgres.sql"

    # Cero INSERT OR ... ejecutable en backend/app
    app_root = Path(__file__).resolve().parents[1] / "app"
    hits: list[str] = []
    for f in sorted(app_root.rglob("*")):
        if not f.is_file() or f.suffix not in (".py", ".sql"):
            continue
        for idx, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith(("#", "--")):
                continue
            if re.search(r"\bINSERT\s+OR\s+(IGNORE|REPLACE|ABORT|FAIL|ROLLBACK)\b", line, re.IGNORECASE):
                hits.append(f"{f.relative_to(app_root)}:{idx}: {stripped}")
    assert hits == [], f"Se encontraron modismos SQLite INSERT OR prohibidos: {hits}"

    # Migracion idempotente desde tablas usage_events / weekly_quota parciales
    home = tmp_path / "legacy_quota_home"
    monkeypatch.setenv("BROTAL_HOME", str(home))
    home.mkdir(parents=True, exist_ok=True)
    db_file = home / "brotal.db"
    with sqlite3.connect(str(db_file)) as raw:
        raw.executescript(
            """
            CREATE TABLE usage_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT NOT NULL DEFAULT 'local',
              action TEXT NOT NULL,
              created_at TEXT NOT NULL DEFAULT '2026-12-20T12:00:00Z'
            );
            INSERT INTO usage_events (user_id, action, created_at)
            VALUES ('u-legacy', 'chat', '2026-12-20T12:00:00Z');

            CREATE TABLE weekly_quota (
              user_id TEXT NOT NULL,
              week_start_date TEXT NOT NULL,
              PRIMARY KEY (user_id, week_start_date)
            );
            INSERT INTO weekly_quota (user_id, week_start_date)
            VALUES ('u-legacy', '2026-12-14');
            """
        )
        raw.commit()

    # Dos ejecuciones consecutivas de init_db() deben migrar y ser 100% idempotentes
    init_db()
    init_db()

    with sqlite3.connect(str(db_file)) as raw:
        raw.row_factory = sqlite3.Row
        ue_cols = {r["name"] for r in raw.execute("PRAGMA table_info(usage_events);").fetchall()}
        wq_cols = {r["name"] for r in raw.execute("PRAGMA table_info(weekly_quota);").fetchall()}
        assert {
            "plan",
            "input_tokens",
            "output_tokens",
            "cost_microusd",
            "quota_units",
            "cache_hit",
            "degraded",
            "usage_date",
        } <= ue_cols
        assert {"units_used", "units_limit", "microusd_used", "microusd_cap", "updated_at"} <= wq_cols

        ev_row = raw.execute("SELECT user_id, usage_date, quota_units FROM usage_events WHERE user_id = 'u-legacy';").fetchone()
        assert ev_row is not None
        assert ev_row["usage_date"] == "2026-12-20"
        assert ev_row["quota_units"] == 0

        wq_row = raw.execute("SELECT units_used, units_limit, microusd_used, microusd_cap FROM weekly_quota WHERE user_id = 'u-legacy';").fetchone()
        assert wq_row is not None
        assert wq_row["units_used"] == 0
        assert wq_row["units_limit"] == 100
        assert wq_row["microusd_used"] == 0
        assert wq_row["microusd_cap"] == 100000


# ---------------- (a) Bypass total en APP_MODE=local ----------------


def test_local_mode_complete_bypass_and_quota_contract(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_MODE", "local")
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "0")
    monkeypatch.setenv("CLOUD_DAILY_BUDGET_USD", "0")
    monkeypatch.setenv("GROQ_API_KEY", "test_local_groq_key")
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock("Respuesta directa en local."))

    q_res = client.get("/api/v1/quota")
    assert q_res.status_code == 200
    assert q_res.json() == {
        "unlimited_local": True,
        "plan": "local",
        "remaining_pct": 100,
        "reset_at": None,
        "plan_expires_at": None,
    }

    cid = _install_demo_course(client, {})
    chat_res = client.post(f"/api/v1/chat/{cid}", json={"message": "Explica modelo OSI"})
    assert chat_res.status_code == 200, chat_res.text
    assert chat_res.json()["provider"] == "groq"

    # En local no se bloquea ni se escriben filas de cuota o telemetria
    with sqlite3.connect(str(db_path())) as raw:
        assert raw.execute("SELECT COUNT(*) FROM weekly_quota;").fetchone()[0] == 0
        assert raw.execute("SELECT COUNT(*) FROM usage_events;").fetchone()[0] == 0


# ---------------- (b) Descuento, conciliacion, GET /api/v1/quota, 429 QUOTA_EXCEEDED y limites STT ----------------


def test_cloud_quota_charging_reconciliation_429_and_clean_quota_response(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_clock_for_tests(lambda: datetime(2026, 12, 24, 15, 0, tzinfo=UTC))  # Jueves (lunes 2026-12-21)
    monkeypatch.setenv("CLOUD_QUOTA_TIMEZONE", "America/Santiago")
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "10")
    monkeypatch.setenv("GROQ_API_KEY", "test_cloud_groq_key")

    # Sin JWT -> 401
    assert client.get("/api/v1/quota").status_code == 401

    headers = _auth_headers("user-charge-1", email="charge@uni.cl")

    # Contrato exacto de GET /api/v1/quota: solo 5 campos limpios (cero tokens crudos)
    q0 = client.get("/api/v1/quota", headers=headers).json()
    assert set(q0.keys()) == {"unlimited_local", "plan", "remaining_pct", "reset_at", "plan_expires_at"}
    assert q0 == {
        "unlimited_local": False,
        "plan": "free",
        "remaining_pct": 100,
        "reset_at": "2026-12-28T00:00:00-03:00",
        "plan_expires_at": None,
    }

    # install-pack siempre cuesta 0 u
    cid = _install_demo_course(client, headers)
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 100

    # 1) Chat cuesta 1 u (remaining_pct 90%) y concilia tokens + cost_microusd reales
    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock("La capa 3 enruta paquetes IP.", prompt_tokens=1000, completion_tokens=500),
    )
    chat_res = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Que hace capa 3?"})
    assert chat_res.status_code == 200, chat_res.text
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 90

    wq1 = _read_weekly_row("user-charge-1", "2026-12-21")
    assert wq1 is not None
    assert wq1["units_used"] == ACTION_QUOTA_COSTS["chat"]  # 1
    assert wq1["microusd_used"] == 985  # 1000*0.59 + 500*0.79

    # 2) Evaluacion abierta LLM cuesta 2 u -> acumulado 3/10 (remaining_pct 70%)
    eval_payload = {
        "score": 8.5,
        "covered_points": ["q1::0", "q1::1"],
        "imprecisions": ["Falto detallar el encabezado."],
        "re_explanation": "",
        "routing_suggestion": "Avanza al siguiente nodo.",
        "prompt_reviews": [
            {
                "prompt_id": "q1",
                "status": "passed",
                "diagnosis": "Explicacion clara.",
                "code_fixes": [],
                "corrected_solution": None,
            }
        ],
    }
    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock(eval_payload, prompt_tokens=800, completion_tokens=200),
    )
    ev_res = client.post(
        f"/api/v1/study/{cid}/B1-P2/evaluate",
        headers=headers,
        json={"answers": [{"prompt_id": "q1", "text": "TCP usa handshake de 3 vias y garantiza entrega."}]},
    )
    assert ev_res.status_code == 200, ev_res.text
    assert ev_res.json()["evaluated_by"] == "groq"
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 70

    # 3) Storyboard nuevo cuesta 5 u -> 8/10 (20%); segunda llamada cacheada -> 0 u (sigue 20%)
    sb_payload = {
        "variant": "execution_trace",
        "title": "Traza TCP",
        "language": "text",
        "code": "SYN -> SYN-ACK -> ACK",
        "steps": [
            {
                "index": 0,
                "active_lines": [1],
                "caption": "Handshake inicial",
                "state": {"variables": {"estado": "ESTABLISHED"}, "output": "OK"},
            }
        ],
    }
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock(sb_payload))
    assert client.post(f"/api/v1/study/{cid}/B1-P2/storyboard", headers=headers).status_code == 200
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 20
    assert client.post(f"/api/v1/study/{cid}/B1-P2/storyboard", headers=headers).status_code == 200
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 20

    # 4) STT cuesta 2 u -> llega exactamente al tope 10/10 (remaining_pct == 0)
    stt_res = client.post(
        "/api/v1/study/stt",
        headers=headers,
        files={"file": ("voice.webm", b"x" * 2048, "audio/webm")},
        data={"language": "en"},
    )
    assert stt_res.status_code == 200, stt_res.text
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 0

    # 5) Con tope alcanzado (10/10): chat devuelve 429 QUOTA_EXCEEDED con remaining_pct=0 y reset_at,
    #    sin dejar mensajes huerfanos en chat_messages
    before_msgs = len(client.get(f"/api/v1/chat/{cid}", headers=headers).json())
    chat_429 = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Mensaje bloqueado"})
    assert chat_429.status_code == 429, chat_429.text
    assert "retry-after" in chat_429.headers
    detail = chat_429.json()["detail"]
    assert detail["code"] == "QUOTA_EXCEEDED"
    assert detail["remaining_pct"] == 0
    assert detail["reset_at"] == "2026-12-28T00:00:00-03:00"
    assert "sin limite" in detail["message"].lower()
    assert len(client.get(f"/api/v1/chat/{cid}", headers=headers).json()) == before_msgs

    # 6) SSE /storyboard/stream?force=true responde 429 antes de abrir stream
    sse_429 = client.get(f"/api/v1/study/{cid}/B1-P2/storyboard/stream?force=true", headers=headers)
    assert sse_429.status_code == 429
    assert sse_429.json()["detail"]["code"] == "QUOTA_EXCEEDED"

    # 7) Lecturas (GET) e install-pack siguen 100% libres con 0% restante
    assert client.get("/api/v1/courses", headers=headers).status_code == 200
    assert client.get(f"/api/v1/courses/{cid}/tree", headers=headers).status_code == 200
    assert client.post("/api/v1/courses/install-pack", headers=headers, json=_load_demo_pack()).status_code == 200

    # 8) Auditar usage_events (columna quota_units + tokens + cost_microusd)
    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        rows = raw.execute(
            "SELECT action, provider, model, input_tokens, output_tokens, cost_microusd, quota_units, cache_hit "
            "FROM usage_events WHERE user_id = 'user-charge-1' ORDER BY id ASC;"
        ).fetchall()
        actions = [r["action"] for r in rows]
        assert {"chat", "evaluate_llm", "storyboard", "stt"} <= set(actions)
        chat_ev = next(r for r in rows if r["action"] == "chat")
        assert chat_ev["provider"] == "groq"
        assert chat_ev["model"] == "llama-3.3-70b-versatile"
        assert chat_ev["input_tokens"] == 1000
        assert chat_ev["output_tokens"] == 500
        assert chat_ev["cost_microusd"] == 985
        assert chat_ev["quota_units"] == 1
        assert chat_ev["cache_hit"] == 0
        assert sum(r["quota_units"] for r in rows) == 10


def test_cloud_stt_enforces_size_and_duration_limits_before_charging(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "test_stt_limit_key")
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock("ok"))
    headers = _auth_headers("user-stt-lim", email="stt@uni.cl")

    # 1) Audio > 2 MB en Cloud -> 413 y 0 unidades descontadas
    oversized = b"a" * (2 * 1024 * 1024 + 1)
    r_big = client.post(
        "/api/v1/study/stt",
        headers=headers,
        files={"file": ("long.webm", oversized, "audio/webm")},
    )
    assert r_big.status_code == 413
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 100

    # 2) Audio WAV > 45 s (46 s reales a 8 kHz = ~368 KB < 2 MB) -> 413 y 0 unidades descontadas
    wav_46s = _make_wav_bytes(46)
    r_long_wav = client.post(
        "/api/v1/study/stt",
        headers=headers,
        files={"file": ("speech.wav", wav_46s, "audio/wav")},
    )
    assert r_long_wav.status_code == 413
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 100

    # 3) duration_seconds > 45 reportado por cliente -> 413 y 0 unidades descontadas
    r_long_form = client.post(
        "/api/v1/study/stt",
        headers=headers,
        files={"file": ("clip.webm", b"b" * 2048, "audio/webm")},
        data={"duration_seconds": "50"},
    )
    assert r_long_form.status_code == 413
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 100

    # 4) Audio WAV valido de 10 s -> 200 OK y descuenta 2 u (remaining_pct 98%)
    wav_10s = _make_wav_bytes(10)
    r_ok = client.post(
        "/api/v1/study/stt",
        headers=headers,
        files={"file": ("ok.wav", wav_10s, "audio/wav")},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 98


# ---------------- (c) 0 consumo en evaluacion determinista (math_verifier.py + interactivos) ----------------


def test_cloud_deterministic_bypass_zero_units_and_zero_llm_calls(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_clock_for_tests(lambda: datetime(2026, 12, 24, 14, 0, tzinfo=UTC))
    monkeypatch.setenv("GROQ_API_KEY", "test_det_key")

    llm_calls = 0

    def forbid_llm(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("No debe llamarse al LLM en evaluaciones deterministas en Cloud")

    monkeypatch.setattr(ai_router, "complete_chat", forbid_llm)

    headers = _auth_headers("user-det-1", email="det@uni.cl")

    math_pack = {
        "schema_version": "1.0",
        "id": "cloud-math-det-1",
        "course_code": "MAT101",
        "title": "Finanzas Cuantitativas",
        "language": "es",
        "engine_type": "math_lab",
        "metadata": {
            "university_id": "local",
            "career_ids": [],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
        },
        "nodes": [
            {
                "id": "M1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Bloque 1",
                "title": "Valor Presente",
                "summary": "Descuento de flujos.",
                "story_script": "Formula $VP = \\frac{F}{1+r}$.",
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Calcula $VP = 110 / 1.10$.",
                        "rubric_points": ["Obtiene 100"],
                        "challenge_type": "numeric_solve",
                        "language": "text",
                        "interaction_data": {
                            "expected_value": 100.0,
                            "tolerance_rel": 0.02,
                            "tolerance_abs": 0.1,
                            "requires_steps": True,
                        },
                    },
                    {
                        "id": "q2",
                        "question": "Identifica el paso erroneo.",
                        "rubric_points": ["Detecta Paso 2"],
                        "challenge_type": "math_error",
                        "language": "text",
                        "interaction_data": {
                            "steps": ["Paso 1: VP = 110 / 1.10", "Paso 2: VP = 110 * 1.10"],
                            "error_step_index": 1,
                            "correction_latex": "VP = 110 / 1.10 = 100",
                            "allow_no_error": True,
                        },
                    },
                ],
            }
        ],
    }
    lang_pack = {
        "schema_version": "1.0",
        "id": "cloud-lang-det-1",
        "course_code": "ING101",
        "title": "English Foundations",
        "language": "es",
        "engine_type": "language_studio",
        "metadata": {
            "university_id": "local",
            "career_ids": [],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
        },
        "nodes": [
            {
                "id": "L1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Unit 1",
                "title": "Present Simple",
                "summary": "Daily routines.",
                "story_script": "She goes to school every day.",
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Ordena la oracion.",
                        "rubric_points": ["Orden correcto"],
                        "challenge_type": "word_order",
                        "language": "en",
                        "interaction_data": {
                            "tiles": ["She", "goes", "to", "school", "every", "day"],
                            "distractors": ["go"],
                            "hint_es": "3ra persona",
                        },
                    },
                    {
                        "id": "q2",
                        "question": "Clasifica los sustantivos.",
                        "rubric_points": ["Clasificacion correcta"],
                        "challenge_type": "categorize",
                        "language": "en",
                        "interaction_data": {
                            "categories": ["Countable", "Uncountable"],
                            "items": ["two notebooks", "many students", "some coffee", "much homework"],
                            "expected_map": {
                                "two notebooks": "Countable",
                                "many students": "Countable",
                                "some coffee": "Uncountable",
                                "much homework": "Uncountable",
                            },
                        },
                    },
                ],
            }
        ],
    }

    assert client.post("/api/v1/courses/install-pack", headers=headers, json=math_pack).status_code == 200
    assert client.post("/api/v1/courses/install-pack", headers=headers, json=lang_pack).status_code == 200
    demo_cid = _install_demo_course(client, headers)

    # Agotar cuota semanal Y pausar el circuit breaker diario Free (503)
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "0")
    monkeypatch.setenv("CLOUD_DAILY_BUDGET_USD", "0")

    # Evaluacion abierta (concept) -> bloqueada (503 budget paused sin tocar LLM)
    open_res = client.post(
        f"/api/v1/study/{demo_cid}/B1-P2/evaluate",
        headers=headers,
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta abierta"}]},
    )
    assert open_res.status_code == 503
    assert open_res.json()["detail"]["code"] == "SERVICE_BUDGET_PAUSED"
    assert llm_calls == 0

    # Evaluacion determinista math_verifier.py -> 200 OK, 0 LLM calls, 0 u
    math_res = client.post(
        "/api/v1/study/cloud-math-det-1/M1/evaluate",
        headers=headers,
        json={
            "answers": [
                {"prompt_id": "q1", "text": "Respuesta final: 100"},
                {"prompt_id": "q2", "text": "Paso con error: Paso 2\nCorrección: VP = 110 / 1.10 = 100"},
            ]
        },
    )
    assert math_res.status_code == 200, math_res.text
    math_body = math_res.json()
    assert math_body["evaluated_by"] == "deterministic"
    assert math_body["passed"] is True
    assert math_body["score"] == 10.0
    assert math_body["questions_upgraded"] is False
    assert llm_calls == 0

    # Evaluacion determinista language_studio (word_order + categorize) -> 200 OK, 0 LLM calls, 0 u
    lang_res = client.post(
        "/api/v1/study/cloud-lang-det-1/L1/evaluate",
        headers=headers,
        json={
            "answers": [
                {"prompt_id": "q1", "text": "She goes to school every day"},
                {
                    "prompt_id": "q2",
                    "text": "Countable: two notebooks, many students\nUncountable: some coffee, much homework",
                },
            ]
        },
    )
    assert lang_res.status_code == 200, lang_res.text
    lang_body = lang_res.json()
    assert lang_body["evaluated_by"] == "deterministic"
    assert lang_body["passed"] is True
    assert lang_body["score"] == 10.0
    assert llm_calls == 0

    with sqlite3.connect(str(db_path())) as raw:
        assert raw.execute("SELECT COUNT(*) FROM usage_events WHERE user_id = 'user-det-1';").fetchone()[0] == 0
        assert raw.execute("SELECT COUNT(*) FROM weekly_quota WHERE user_id = 'user-det-1';").fetchone()[0] == 0


# ---------------- (d) Reinicio limpio al cambiar de lunes (America/Santiago) ----------------


def test_cloud_quota_lazy_monday_reset_america_santiago(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLOUD_QUOTA_TIMEZONE", "America/Santiago")
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "2")
    monkeypatch.setenv("GROQ_API_KEY", "test_monday_key")
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock("Respuesta OK."))

    scl = ZoneInfo("America/Santiago")
    headers = _auth_headers("user-monday-1", email="monday@uni.cl")
    cid = _install_demo_course(client, headers)

    # Domingo 2026-12-27 23:59:30 hora Santiago (ya es lunes 02:59 UTC, pero sigue semana 2026-12-21 en Santiago!)
    set_clock_for_tests(lambda: datetime(2026, 12, 27, 23, 59, 30, tzinfo=scl))

    assert client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg 1"}).status_code == 200
    assert client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg 2"}).status_code == 200

    blocked = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg 3"})
    assert blocked.status_code == 429
    b_detail = blocked.json()["detail"]
    assert b_detail["code"] == "QUOTA_EXCEEDED"
    assert b_detail["remaining_pct"] == 0
    assert b_detail["week_start_date"] == "2026-12-21"
    assert b_detail["reset_at"] == "2026-12-28T00:00:00-03:00"

    # Avanzar 60 segundos -> Lunes 2026-12-28 00:00:30 hora Santiago: lazy reset inmediato sin cron
    set_clock_for_tests(lambda: datetime(2026, 12, 28, 0, 0, 30, tzinfo=scl))

    q_mon = client.get("/api/v1/quota", headers=headers).json()
    assert q_mon == {
        "unlimited_local": False,
        "plan": "free",
        "remaining_pct": 100,
        "reset_at": "2027-01-04T00:00:00-03:00",
        "plan_expires_at": None,
    }

    ok_mon = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg lunes"})
    assert ok_mon.status_code == 200
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 50

    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        rows = raw.execute(
            "SELECT week_start_date, units_used FROM weekly_quota WHERE user_id = 'user-monday-1' ORDER BY week_start_date ASC;"
        ).fetchall()
        assert [(r["week_start_date"], r["units_used"]) for r in rows] == [
            ("2026-12-21", 2),
            ("2026-12-28", 1),
        ]


# ---------------- (e) Plan Plus vigente vs expirado ----------------


def test_cloud_plus_active_vs_expired_plan_behavior(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_clock_for_tests(lambda: datetime(2026, 12, 24, 15, 0, tzinfo=UTC))
    monkeypatch.setenv("GROQ_API_KEY", "test_plus_key")
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock("Respuesta Plus."))

    headers = _auth_headers("user-plus-life", email="plus@uni.cl")
    cid = _install_demo_course(client, headers)

    # Activar Plus vigente (700 u/semana)
    _set_user_plan("user-plus-life", "plus", "2027-01-20T00:00:00Z")
    q_active = client.get("/api/v1/quota", headers=headers).json()
    assert q_active["plan"] == "plus"
    assert q_active["plan_expires_at"] == "2027-01-20T00:00:00Z"
    assert q_active["remaining_pct"] == 100

    # Consumir 105 u en Plus (> 100 u limite Free) debe pasar sin problemas
    for i in range(7):
        res = client.post(
            f"/api/v1/courses/{cid}/exam-route",
            headers=headers,
            json={"exam_date": "2026-12-30", "hours_per_day": 2.0, "goal": f"Ronda {i}"},
        )
        assert res.status_code == 200, res.text
    # 7 * 6 = 42 u sobre 700 -> remaining_pct = round(658/700 * 100) = 94
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 94

    # Simular que el usuario ya consumio 100 u y su Plus expira -> baja suavemente a Free (100 u) -> 429
    with sqlite3.connect(str(db_path())) as raw:
        raw.execute(
            "UPDATE weekly_quota SET units_used = 100 WHERE user_id = 'user-plus-life';"
        )
        raw.commit()

    # Mientras Plus sigue vigente, 100/700 aun deja operar
    assert client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Aun plus"}).status_code == 200

    # Al expirar plan_expires_at, degrada a 'free' sin borrar datos y el tope baja a 100 u
    _set_user_plan("user-plus-life", "plus", "2026-12-20T00:00:00Z")
    q_exp = client.get("/api/v1/quota", headers=headers).json()
    assert q_exp["plan"] == "free"
    assert q_exp["remaining_pct"] == 0
    assert q_exp["plan_expires_at"] == "2026-12-20T00:00:00Z"

    r_exp = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Ya expirado"})
    assert r_exp.status_code == 429
    assert r_exp.json()["detail"]["code"] == "QUOTA_EXCEEDED"
    assert r_exp.json()["detail"]["plan"] == "free"
    # Datos previos del curso siguen intactos y accesibles
    assert client.get(f"/api/v1/courses/{cid}/tree", headers=headers).status_code == 200


# ---------------- (f) Circuit Breaker global (80% degrada, 100% 503 SERVICE_BUDGET_PAUSED) y liberacion ante error LLM ----------------


def test_cloud_circuit_breaker_degrade_503_pause_plus_immunity_and_release_on_error(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default conservador de CLOUD_DAILY_BUDGET_USD = 1.50
    assert get_cloud_daily_budget_usd() == DEFAULT_CLOUD_DAILY_BUDGET_USD == 1.50

    scl = ZoneInfo("America/Santiago")
    day1 = datetime(2026, 12, 24, 16, 0, tzinfo=scl)
    set_clock_for_tests(lambda: day1)
    monkeypatch.setenv("CLOUD_QUOTA_TIMEZONE", "America/Santiago")
    monkeypatch.setenv("CLOUD_DAILY_BUDGET_USD", "0.01")  # 10_000 microUSD
    monkeypatch.setenv("GROQ_API_KEY", "test_cb_groq_key")
    monkeypatch.setenv("GEMINI_API_KEY", "test_cb_gemini_key")

    headers_free = _auth_headers("user-cb-free", email="cbfree@uni.cl")
    headers_plus = _auth_headers("user-cb-plus", email="cbplus@uni.cl")
    cid_free = _install_demo_course(client, headers_free)
    cid_plus = _install_demo_course(client, headers_plus)
    _set_user_plan("user-cb-plus", "plus", "2027-02-01T00:00:00Z")

    captured_models: list[str] = []
    captured_urls: list[str] = []
    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock(
            "Respuesta del tutor.",
            prompt_tokens=100,
            completion_tokens=50,
            captured_models=captured_models,
            captured_urls=captured_urls,
        ),
    )

    # A) < 80% -> modelo normal (llama-3.3-70b-versatile)
    assert client.post(f"/api/v1/chat/{cid_free}", headers=headers_free, json={"message": "Normal"}).status_code == 200
    assert captured_models[-1] == "llama-3.3-70b-versatile"

    # B) >= 80% y < 100% (8_500 / 10_000 microUSD) -> degrada Free a modelos economicos
    record_usage_event(
        user_id="other-free-user",
        plan="free",
        action="ingest",
        provider="groq",
        model="llama-3.3-70b-versatile",
        input_tokens=10_000,
        output_tokens=3_000,
        cost_microusd=8_500,
        quota_units=15,
        now=day1,
    )
    assert get_daily_budget_state(now=day1).status == "degraded"

    assert client.post(f"/api/v1/chat/{cid_free}", headers=headers_free, json={"message": "Deg Groq"}).status_code == 200
    assert captured_models[-1] == "llama-3.1-8b-instant"

    assert client.patch("/api/v1/profile", headers=headers_free, json={"ai_provider": "gemini"}).status_code == 200
    assert client.post(f"/api/v1/chat/{cid_free}", headers=headers_free, json={"message": "Deg Gemini"}).status_code == 200
    assert "gemini-2.5-flash-lite:generateContent" in captured_urls[-1]

    # Plus NO se degrada
    assert client.post(f"/api/v1/chat/{cid_plus}", headers=headers_plus, json={"message": "Plus normal"}).status_code == 200
    assert captured_models[-1] == "llama-3.3-70b-versatile"

    # C) >= 100% -> 503 SERVICE_BUDGET_PAUSED para Free, sin afectar Plus ni lecturas
    record_usage_event(
        user_id="other-free-user",
        plan="free",
        action="ingest",
        provider="groq",
        model="llama-3.1-8b-instant",
        cost_microusd=2_000,
        quota_units=15,
        now=day1,
    )
    assert get_daily_budget_state(now=day1).status == "paused"

    calls_before_pause = len(captured_urls)
    r_paused = client.post(f"/api/v1/chat/{cid_free}", headers=headers_free, json={"message": "Pausado"})
    assert r_paused.status_code == 503, r_paused.text
    assert "retry-after" in r_paused.headers
    p_detail = r_paused.json()["detail"]
    assert p_detail["code"] == "SERVICE_BUDGET_PAUSED"
    assert p_detail["reset_at"] == "2026-12-25T00:00:00-03:00"
    assert len(captured_urls) == calls_before_pause

    # Lecturas Free y generaciones Plus siguen operando con normalidad
    assert client.get(f"/api/v1/courses/{cid_free}/tree", headers=headers_free).status_code == 200
    assert client.post(f"/api/v1/chat/{cid_plus}", headers=headers_plus, json={"message": "Plus inmune"}).status_code == 200
    assert captured_models[-1] == "llama-3.3-70b-versatile"

    # D) Al dia siguiente en la zona configurada, el budget diario vuelve a normal
    day2 = datetime(2026, 12, 25, 0, 5, tzinfo=scl)
    set_clock_for_tests(lambda: day2)
    assert client.patch("/api/v1/profile", headers=headers_free, json={"ai_provider": "groq"}).status_code == 200
    assert client.post(f"/api/v1/chat/{cid_free}", headers=headers_free, json={"message": "Nuevo dia"}).status_code == 200
    assert captured_models[-1] == "llama-3.3-70b-versatile"


def test_cloud_quota_releases_reservation_on_llm_error_and_supports_explicit_api(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_clock_for_tests(lambda: datetime(2026, 12, 24, 15, 0, tzinfo=UTC))
    headers = _auth_headers("user-refund-1", email="refund@uni.cl")
    cid = _install_demo_course(client, headers)

    # 1) Sin API key -> chat cae a local_fallback y libera la reserva automaticamente
    chat_fb = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Duda offline"})
    assert chat_fb.status_code == 200
    assert chat_fb.json()["provider"] == "local_fallback"
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 100

    # 2) Error 500 de proveedor en STT -> 503 y libera la reserva automaticamente
    monkeypatch.setenv("GROQ_API_KEY", "test_key_fail")

    def fail_post(url: str, **_kwargs: Any) -> httpx.Response:
        req = httpx.Request("POST", url)
        return httpx.Response(500, request=req, text="Upstream error")

    monkeypatch.setattr(ai_router.httpx, "post", fail_post)
    stt_err = client.post(
        "/api/v1/study/stt",
        headers=headers,
        files={"file": ("voice.webm", b"y" * 2048, "audio/webm")},
    )
    assert stt_err.status_code == 503
    assert client.get("/api/v1/quota", headers=headers).json()["remaining_pct"] == 100

    # 3) API explicita check_and_reserve -> record_usage(completion=...) y release_reservation
    guard = CloudQuotaGuard()
    user = CurrentUser(id="user-api-explicit", role="student", plan="free")

    res_fail = guard.check_and_reserve(user=user, action="exam_route")
    assert get_weekly_quota_usage("user-api-explicit", "2026-12-21") == 6
    guard.release_reservation(res_fail)
    assert get_weekly_quota_usage("user-api-explicit", "2026-12-21") == 0

    res_ok = guard.check_and_reserve(user=user, action="evaluate_llm")
    comp = ai_router.AiCompletion(
        text="ok",
        provider="groq",
        model="llama-3.3-70b-versatile",
        input_tokens=500,
        output_tokens=200,
        estimated_cost_microusd=453,
    )
    guard.record_usage(res_ok, completion=comp)
    row = _read_weekly_row("user-api-explicit", "2026-12-21")
    assert row is not None
    assert row["units_used"] == 2
    assert row["microusd_used"] == 453

    # Circuit breaker directo desde check_and_reserve lanza ServiceBudgetPausedError
    monkeypatch.setenv("CLOUD_DAILY_BUDGET_USD", "0")
    with pytest.raises(ServiceBudgetPausedError) as exc_info:
        guard.check_and_reserve(user=user, action="chat")
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "SERVICE_BUDGET_PAUSED"


# ---------------- Concurrencia atomica, resto de endpoints y compatibilidad PostgreSQL ----------------


def test_cloud_quota_atomic_reservation_concurrency(
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "10")
    fixed_now = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)

    barrier_a = threading.Barrier(20)

    def worker_1u(_idx: int) -> str:
        barrier_a.wait()
        try:
            reserve_weekly_units(
                user_id="user-race-1u",
                plan="free",
                units=1,
                action="chat",
                now=fixed_now,
            )
            return "ok"
        except QuotaExceededError:
            return "exceeded"

    with ThreadPoolExecutor(max_workers=20) as pool:
        results_a = list(pool.map(worker_1u, range(20)))

    assert results_a.count("ok") == 10
    assert results_a.count("exceeded") == 10

    barrier_b = threading.Barrier(15)

    def worker_2u(_idx: int) -> str:
        barrier_b.wait()
        try:
            reserve_weekly_units(
                user_id="user-race-2u",
                plan="free",
                units=2,
                action="evaluate_llm",
                now=fixed_now,
            )
            return "ok"
        except QuotaExceededError:
            return "exceeded"

    with ThreadPoolExecutor(max_workers=15) as pool:
        results_b = list(pool.map(worker_2u, range(15)))

    assert results_b.count("ok") == 5
    assert results_b.count("exceeded") == 10
    assert get_weekly_quota_usage("user-race-1u", "2026-12-21") == 10
    assert get_weekly_quota_usage("user-race-2u", "2026-12-21") == 10


def test_cloud_quota_all_ai_endpoints_and_ingest_weights(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert estimate_ingest_units([("a.md", b"x" * 1000)], mode="replace") == 15
    assert estimate_ingest_units([("a.md", b"x" * 80_000)], mode="replace") == 20
    assert estimate_ingest_units([("a.md", b"x" * 180_000)], mode="replace") == 25
    assert estimate_ingest_units([("a.md", b"x" * 300_000)], mode="replace") == 30
    assert estimate_ingest_units([("a.md", b"x" * 300_000)], mode="append") == 15

    set_clock_for_tests(lambda: datetime(2026, 12, 24, 18, 0, tzinfo=UTC))
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "25")
    monkeypatch.setenv("GROQ_API_KEY", "test_rem_key")

    headers = _auth_headers("user-rem-1", email="rem@uni.cl")
    cid = _install_demo_course(client, headers)

    async def fake_cinema_audios(_course_id: str, narrations: list[str]) -> list[None]:
        return [None for _ in narrations]

    monkeypatch.setattr(study_router, "synthesize_cinema_act_audios", fake_cinema_audios)

    # regenerate-story (4 u) + regenerate-questions (4 u) + cinema-reel (8 u; 2da vez cache 0 u)
    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock("Historia renovada sobre TCP y control de flujo con ejemplos practicos."),
    )
    assert client.post(f"/api/v1/study/{cid}/B1-P2/regenerate-story", headers=headers).status_code == 200
    assert get_weekly_quota_usage("user-rem-1", "2026-12-21") == 4

    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock(
            {
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Explica el saludo de tres vias de TCP.",
                        "rubric_points": ["SYN", "SYN-ACK y ACK"],
                        "challenge_type": "concept",
                    }
                ]
            }
        ),
    )
    assert client.post(f"/api/v1/study/{cid}/B1-P2/regenerate-questions", headers=headers).status_code == 200
    assert get_weekly_quota_usage("user-rem-1", "2026-12-21") == 8

    reel_payload = {
        "title": "TCP en 5 actos",
        "acts": [
            {
                "index": i,
                "kind": ["hook", "problem", "mechanism", "example", "takeaway"][i],
                "kicker": f"Acto {i + 1}",
                "headline": f"Titulo acto {i + 1}",
                "accent_words": ["TCP"],
                "narration_es": f"Narracion del acto {i + 1} sobre el protocolo TCP.",
                "visual_type": "concept_flow",
                "nodes": [{"id": "n1", "label": "TCP", "detail": "Conexion"}],
                "duration_sec": 6.0,
            }
            for i in range(5)
        ],
    }
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock(reel_payload))
    assert client.post(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers).status_code == 200
    assert get_weekly_quota_usage("user-rem-1", "2026-12-21") == 16
    assert client.post(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers).status_code == 200
    assert get_weekly_quota_usage("user-rem-1", "2026-12-21") == 16

    # day-check (2 u) + day-check/evaluate (2 u) + language-chat (1 u) -> 21 u
    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock(
            {
                "questions": [
                    {
                        "id": "dc1",
                        "node_id": "B1-P2",
                        "node_title": "TCP",
                        "question": "Que garantiza TCP?",
                        "rubric_points": ["Entrega ordenada"],
                    }
                ]
            }
        ),
    )
    r_dc = client.post(
        f"/api/v1/courses/{cid}/exam-route/day-check",
        headers=headers,
        json={"day_label": "Dia 1", "node_ids": ["B1-P2"]},
    )
    assert r_dc.status_code == 200
    assert get_weekly_quota_usage("user-rem-1", "2026-12-21") == 18

    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock(
            {
                "score": 8.0,
                "passed": True,
                "summary": "Buen dominio.",
                "weak_nodes": [],
                "recommend_extra_round": False,
            }
        ),
    )
    r_dce = client.post(
        f"/api/v1/courses/{cid}/exam-route/day-check/evaluate",
        headers=headers,
        json={
            "day_label": "Dia 1",
            "questions": r_dc.json()["questions"],
            "answers": [{"prompt_id": r_dc.json()["questions"][0]["id"], "text": "Entrega ordenada."}],
        },
    )
    assert r_dce.status_code == 200
    assert get_weekly_quota_usage("user-rem-1", "2026-12-21") == 20

    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock(
            {
                "reply_en": "Great! What do you study on Mondays?",
                "reply_es_hint": "Responde en Present Simple.",
                "recast_from": None,
                "recast_to": None,
                "recast_why_es": None,
                "missions": ["Talk about your routine"],
                "missions_completed": [],
                "lexical_chips": ["usually"],
            }
        ),
    )
    assert (
        client.post(
            f"/api/v1/study/{cid}/B1-P2/language-chat",
            headers=headers,
            json={"message": "I study networking every day.", "turn_index": 1},
        ).status_code
        == 200
    )
    assert get_weekly_quota_usage("user-rem-1", "2026-12-21") == 21

    # Quedan 4 u (< 8 u cinema-reel y < 15 u ingest): ambos bloquean con 429 antes de ejecutar
    assert client.get(f"/api/v1/study/{cid}/B1-P2/cinema-reel/stream?force=true", headers=headers).status_code == 429
    r_ing_429 = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers,
        data={"course_code": "INF101", "title": "Intro", "mode": "replace"},
        files=[("files", ("apunte.md", b"# Tema 1\nContenido de prueba.", "text/markdown"))],
    )
    assert r_ing_429.status_code == 429
    assert r_ing_429.json()["detail"]["code"] == "QUOTA_EXCEEDED"


def test_quota_sql_statements_are_postgres_compatible() -> None:
    from app.cloud.quota import add_weekly_microusd

    executed_sql: list[tuple[str, tuple[Any, ...]]] = []

    class FakePgCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []
            self.description = None
            self.rowcount = 1

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            executed_sql.append((sql, params))
            if "RETURNING units_used, units_limit" in sql:
                self._rows = [{"units_used": 2, "units_limit": 100}]
            elif "spent_microusd" in sql:
                self._rows = [{"spent_microusd": 500}]
            elif "SELECT units_used, units_limit, microusd_used, microusd_cap" in sql:
                self._rows = [
                    {"units_used": 2, "units_limit": 100, "microusd_used": 450, "microusd_cap": 100000}
                ]
            else:
                self._rows = []

        def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class FakePgRawConn:
        def cursor(self) -> FakePgCursor:
            return FakePgCursor()

        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            pass

        def close(self) -> None:
            pass

    pg_conn = DbConnection(FakePgRawConn(), "postgres")
    now = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)

    used, limit, week_start = reserve_weekly_units(
        user_id="pg-user-1",
        plan="free",
        units=2,
        action="evaluate_llm",
        now=now,
        conn=pg_conn,
    )
    assert (used, limit, week_start) == (2, 100, "2026-12-21")

    add_weekly_microusd(user_id="pg-user-1", week_start_date=week_start, cost_microusd=450, now=now, conn=pg_conn)
    refund_weekly_units(user_id="pg-user-1", week_start_date=week_start, units=2, now=now, conn=pg_conn)
    record_usage_event(
        user_id="pg-user-1",
        plan="free",
        action="evaluate_llm",
        provider="groq",
        model="llama-3.3-70b-versatile",
        input_tokens=100,
        output_tokens=50,
        cost_microusd=98,
        quota_units=2,
        now=now,
        conn=pg_conn,
    )
    assert get_weekly_quota_usage("pg-user-1", week_start, conn=pg_conn) == 2
    assert get_daily_budget_state(conn=pg_conn, now=now).spent_microusd == 500

    assert len(executed_sql) >= 7
    for sql, params in executed_sql:
        assert "BEGIN IMMEDIATE" not in sql.upper()
        assert "INSERT OR" not in sql.upper()
        assert "MAX(0," not in sql.upper()
        if params:
            assert "?" not in sql
            assert "%s" in sql
