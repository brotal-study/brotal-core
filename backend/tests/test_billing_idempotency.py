"""Tests de Fase 5: billing_events, grant_plus_days, grant_plus.py CLI, checkout/webhook Mercado Pago e idempotencia."""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import re
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.cloud import billing as billing_service
from app.cloud.billing import (
    compute_mercadopago_signature,
    grant_plus_days,
)
from app.cloud.quota import set_clock_for_tests
from app.config import db_path, fixtures_dir
from app.db.adapter import DbConnection
from app.db.database import SCHEMA_PATH, SCHEMA_POSTGRES_PATH, _connect, init_db
from app.services import ai_router

_TEST_JWT_SECRET = "brotal-cloud-phase5-billing-test-secret-256bits"
_TEST_MP_TOKEN = "TEST-MP-ACCESS-TOKEN-000000"
_TEST_MP_WEBHOOK_SECRET = "mp-webhook-secret-key-test-256bits"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_jwt(payload: dict[str, Any], secret: str = _TEST_JWT_SECRET) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def _auth_headers(
    user_id: str,
    *,
    email: str | None = None,
    full_name: str | None = None,
) -> dict[str, str]:
    payload: dict[str, Any] = {
        "sub": user_id,
        "aud": "authenticated",
        "exp": int(time.time()) + 3600,
    }
    if email is not None:
        payload["email"] = email
    if full_name is not None:
        payload["user_metadata"] = {"full_name": full_name}
    return {"Authorization": f"Bearer {_make_jwt(payload)}"}


def _load_demo_pack() -> dict[str, Any]:
    return json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))


def _make_llm_http_mock(content: str) -> Any:
    def _fake_post(url: str, **_kwargs: Any) -> httpx.Response:
        req = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=req,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 100,
                    "total_tokens": 300,
                },
            },
        )

    return _fake_post


def _load_grant_plus_script() -> Any:
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "grant_plus.py"
    spec = importlib.util.spec_from_file_location("brotal_grant_plus_cli", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def cloud_billing_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("APP_MODE", "cloud")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", _TEST_JWT_SECRET)
    monkeypatch.delenv("SUPABASE_JWKS_URL", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MP_ACCESS_TOKEN", _TEST_MP_TOKEN)
    monkeypatch.setenv("MP_WEBHOOK_SECRET", _TEST_MP_WEBHOOK_SECRET)
    monkeypatch.setenv("CLOUD_FRONTEND_URL", "https://app.brotal.cl")
    monkeypatch.setenv("CLOUD_API_PUBLIC_URL", "https://api.brotal.cl")
    monkeypatch.setenv("CLOUD_QUOTA_TIMEZONE", "America/Santiago")
    monkeypatch.delenv("MP_PLUS_30D_PRICE_CLP", raising=False)
    monkeypatch.delenv("MP_PLUS_30D_DAYS", raising=False)
    monkeypatch.delenv("MP_USE_SANDBOX", raising=False)
    yield
    set_clock_for_tests(None)


# ---------------- 1. Esquema dual SQLite/Postgres, migracion idempotente y cero INSERT OR ----------------


def test_billing_schema_parity_idempotent_migration_and_postgres_sql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sqlite_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    pg_sql = SCHEMA_POSTGRES_PATH.read_text(encoding="utf-8")

    for token in (
        "CREATE TABLE IF NOT EXISTS billing_events",
        "user_id",
        "provider",
        "external_id",
        "UNIQUE",
        "kind",
        "amount_clp",
        "days_granted",
        "raw_status",
        "created_at",
        "idx_billing_events_user_created",
    ):
        assert token in sqlite_sql, f"Falta {token} en schema.sql"
        assert token in pg_sql, f"Falta {token} en schema_postgres.sql"

    # Cero INSERT OR en billing, routers, db y scripts
    backend_root = Path(__file__).resolve().parents[1]
    for target_file in (
        backend_root / "app" / "cloud" / "billing.py",
        backend_root / "app" / "routers" / "billing.py",
        backend_root / "app" / "db" / "database.py",
        backend_root / "scripts" / "grant_plus.py",
    ):
        for lineno, line in enumerate(target_file.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith(("#", "--")):
                continue
            assert not re.search(
                r"\bINSERT\s+OR\s+(IGNORE|REPLACE|ABORT|FAIL|ROLLBACK)\b",
                line,
                re.IGNORECASE,
            ), f"INSERT OR prohibido en {target_file}:{lineno}: {stripped}"

    # Migracion idempotente desde una tabla billing_events legacy incompleta
    home = tmp_path / "legacy_billing_home"
    monkeypatch.setenv("BROTAL_HOME", str(home))
    home.mkdir(parents=True, exist_ok=True)
    legacy_db = home / "brotal.db"
    with sqlite3.connect(str(legacy_db)) as raw:
        raw.executescript(
            """
            CREATE TABLE billing_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT NOT NULL,
              external_id TEXT NOT NULL
            );
            INSERT INTO billing_events (user_id, external_id) VALUES ('u-legacy', 'legacy:1');
            """
        )
        raw.commit()

    init_db()
    init_db()  # segunda ejecucion debe ser 100% idempotente

    with sqlite3.connect(str(legacy_db)) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(billing_events);").fetchall()}
        assert {
            "id",
            "user_id",
            "provider",
            "external_id",
            "kind",
            "amount_clp",
            "days_granted",
            "raw_status",
            "created_at",
        } <= cols
        # El registro previo se preserva y el indice unico en external_id impide duplicados
        assert raw.execute("SELECT COUNT(*) FROM billing_events;").fetchone()[0] == 1
        raw.execute(
            """
            INSERT INTO billing_events (user_id, provider, external_id, kind)
            VALUES ('u-legacy', 'manual', 'legacy:1', 'manual')
            ON CONFLICT(external_id) DO NOTHING;
            """
        )
        assert raw.execute("SELECT COUNT(*) FROM billing_events;").fetchone()[0] == 1

    # Compatibilidad PostgreSQL de grant_plus_days via DbConnection(dialect="postgres")
    executed: list[tuple[str, tuple[Any, ...] | None]] = []

    class FakePgCursor:
        def __init__(self, row: dict[str, Any] | None = None) -> None:
            self._row = row
            self.description = None

        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
            executed.append((sql, params))
            upper = sql.upper()
            if "FROM USERS WHERE ID =" in upper:
                self._row = {
                    "id": "u-pg",
                    "email": "pg@uni.cl",
                    "display_name": "PG User",
                    "role": "student",
                    "plan": "free",
                    "plan_expires_at": None,
                    "plan_source": None,
                }
            elif "INTO BILLING_EVENTS" in upper:
                self._row = {"id": 42}
            else:
                self._row = None

        def fetchone(self) -> dict[str, Any] | None:
            return self._row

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
    res = grant_plus_days(
        pg_conn,
        user_id="u-pg",
        days=30,
        provider="mercadopago",
        external_id="mp:payment:pg-1",
        kind="pass_30d",
        amount_clp=5990,
        now=datetime(2026, 12, 26, 12, 0, tzinfo=UTC),
    )
    assert res.applied is True
    assert res.event_id == 42
    assert res.plan == "plus"
    assert res.plan_expires_at == "2027-01-25T12:00:00Z"
    assert any("FOR UPDATE" in sql.upper() for sql, _ in executed)
    assert any("ON CONFLICT(EXTERNAL_ID) DO NOTHING" in sql.upper() for sql, _ in executed)
    for sql, _ in executed:
        assert "?" not in sql
        assert "INSERT OR" not in sql.upper()


# ---------------- 2. Activacion manual (grant_plus_days + scripts/grant_plus.py) ----------------


def test_manual_grant_plus_cli_activates_immediately_stacks_and_is_idempotent(
    client: TestClient,
    cloud_billing_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    t0 = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
    set_clock_for_tests(lambda: t0)
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "2")
    monkeypatch.setenv("CLOUD_PLUS_WEEKLY_UNITS", "700")
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock("Respuesta de prueba."))

    headers = _auth_headers("user-manual-1", email="Estudiante.Beta@uni.cl", full_name="Estudiante Beta")
    pack_res = client.post("/api/v1/courses/install-pack", headers=headers, json=_load_demo_pack())
    assert pack_res.status_code == 200
    cid = str(pack_res.json()["course_id"])

    # Agotar cuota Free (2/2) -> 3er chat devuelve 429 QUOTA_EXCEEDED
    assert client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg 1"}).status_code == 200
    assert client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg 2"}).status_code == 200
    blocked = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg 3"})
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["code"] == "QUOTA_EXCEEDED"

    cli = _load_grant_plus_script()

    # Dry-run no modifica DB
    rc_dry = cli.main(["--email", "estudiante.beta@uni.cl", "--days", "30", "--reason", "manual", "--dry-run"])
    assert rc_dry == 0
    assert "DRY-RUN" in capsys.readouterr().out
    assert client.get("/api/v1/quota", headers=headers).json()["plan"] == "free"

    # Activacion manual via CLI (email case-insensitive + external_id explicito)
    rc_ok = cli.main(
        [
            "--email",
            "estudiante.beta@uni.cl",
            "--days",
            "30",
            "--reason",
            "manual",
            "--external-id",
            "manual:beta:user-manual-1:001",
            "--json",
        ]
    )
    assert rc_ok == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["applied"] is True
    assert cli_out["already_processed"] is False
    assert cli_out["plan"] == "plus"
    assert cli_out["plan_expires_at"] == "2027-01-23T15:00:00Z"
    assert cli_out["weekly_units_limit"] == 700

    # El limite semanal activo en weekly_quota y GET /api/v1/quota se actualizan al instante
    q_plus = client.get("/api/v1/quota", headers=headers).json()
    assert q_plus["plan"] == "plus"
    assert q_plus["plan_expires_at"] == "2027-01-23T15:00:00Z"
    assert q_plus["remaining_pct"] == 100  # 698/700 -> round(99.71) = 100

    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        wq = raw.execute(
            "SELECT units_used, units_limit FROM weekly_quota WHERE user_id = 'user-manual-1';"
        ).fetchone()
        assert wq is not None
        assert wq["units_used"] == 2
        assert wq["units_limit"] == 700

    # El chat previamente bloqueado ahora funciona de inmediato
    unblocked = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Msg 3 ahora Plus"})
    assert unblocked.status_code == 200

    # Re-ejecucion con el MISMO external_id es 100% idempotente (no duplica dias ni evento)
    rc_dup = cli.main(
        [
            "--email",
            "estudiante.beta@uni.cl",
            "--days",
            "30",
            "--reason",
            "manual",
            "--external-id",
            "manual:beta:user-manual-1:001",
            "--json",
        ]
    )
    assert rc_dup == 0
    dup_out = json.loads(capsys.readouterr().out)
    assert dup_out["applied"] is False
    assert dup_out["already_processed"] is True
    assert dup_out["plan_expires_at"] == "2027-01-23T15:00:00Z"

    # Un segundo grant con NUEVO external_id acumula sobre plan_expires_at vigente (+15 dias)
    rc_stack = cli.main(
        [
            "--email",
            "estudiante.beta@uni.cl",
            "--days",
            "15",
            "--reason",
            "support",
            "--external-id",
            "manual:support:user-manual-1:002",
            "--json",
        ]
    )
    assert rc_stack == 0
    stack_out = json.loads(capsys.readouterr().out)
    assert stack_out["applied"] is True
    assert stack_out["plan_expires_at"] == "2027-02-07T15:00:00Z"

    # Usuario inexistente devuelve codigo 1
    rc_missing = cli.main(["--email", "noexiste@uni.cl", "--days", "30", "--reason", "manual"])
    assert rc_missing == 1
    assert "no encontrado" in capsys.readouterr().err.lower()


# ---------------- 3. Checkout Pro (POST /api/v1/billing/checkout) ----------------


def test_billing_checkout_modes_auth_config_and_mercadopago_preference(
    client: TestClient,
    cloud_billing_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # En APP_MODE=local -> 403
    monkeypatch.setenv("APP_MODE", "local")
    assert client.post("/api/v1/billing/checkout").status_code == 403

    # En APP_MODE=cloud sin JWT -> 401
    monkeypatch.setenv("APP_MODE", "cloud")
    assert client.post("/api/v1/billing/checkout").status_code == 401

    headers = _auth_headers("user-checkout-1", email="buyer@uni.cl")

    # Sin MP_ACCESS_TOKEN -> 503 BILLING_NOT_CONFIGURED
    monkeypatch.delenv("MP_ACCESS_TOKEN", raising=False)
    unconf = client.post("/api/v1/billing/checkout", headers=headers)
    assert unconf.status_code == 503
    assert unconf.json()["detail"]["code"] == "BILLING_NOT_CONFIGURED"

    # Con MP_ACCESS_TOKEN -> crea preferencia Checkout Pro con external_reference = user_id
    monkeypatch.setenv("MP_ACCESS_TOKEN", _TEST_MP_TOKEN)
    captured: dict[str, Any] = {}

    def fake_mp_post(url: str, **kwargs: Any) -> httpx.Response:
        captured["url"] = url
        captured["headers"] = kwargs.get("headers", {})
        captured["json"] = kwargs.get("json", {})
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "id": "pref-abc-123",
                "init_point": "https://www.mercadopago.cl/checkout/v1/redirect?pref_id=pref-abc-123",
                "sandbox_init_point": "https://sandbox.mercadopago.cl/checkout/v1/redirect?pref_id=pref-abc-123",
            },
        )

    monkeypatch.setattr(billing_service.httpx, "post", fake_mp_post)

    res = client.post("/api/v1/billing/checkout", headers=headers, json={"kind": "pass_30d"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body == {
        "provider": "mercadopago",
        "kind": "pass_30d",
        "checkout_url": "https://www.mercadopago.cl/checkout/v1/redirect?pref_id=pref-abc-123",
        "sandbox_url": "https://sandbox.mercadopago.cl/checkout/v1/redirect?pref_id=pref-abc-123",
        "external_reference": "user-checkout-1",
        "preference_id": "pref-abc-123",
        "amount_clp": 5990,
        "days_granted": 30,
    }
    assert captured["url"] == "https://api.mercadopago.com/checkout/preferences"
    assert captured["headers"]["Authorization"] == f"Bearer {_TEST_MP_TOKEN}"
    sent = captured["json"]
    assert sent["external_reference"] == "user-checkout-1"
    assert sent["payer"] == {"email": "buyer@uni.cl"}
    assert sent["items"][0]["currency_id"] == "CLP"
    assert sent["items"][0]["unit_price"] == 5990
    assert sent["back_urls"]["success"] == "https://app.brotal.cl/?billing=success"
    assert sent["auto_return"] == "approved"
    assert sent["notification_url"] == "https://api.brotal.cl/api/v1/webhooks/mercadopago"


# ---------------- 4. Webhook Mercado Pago: firma invalida, estado pending, valido y duplicado ----------------


def test_mercadopago_webhook_signature_validation_payment_lookup_and_idempotency(
    client: TestClient,
    cloud_billing_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 26, 18, 0, tzinfo=UTC)
    set_clock_for_tests(lambda: t0)

    # Auto-aprovisionar usuario en DB
    user_headers = _auth_headers("user-mp-1", email="mp@uni.cl")
    assert client.get("/api/v1/profile", headers=user_headers).status_code == 200

    # En APP_MODE=local -> 403
    monkeypatch.setenv("APP_MODE", "local")
    assert client.post("/api/v1/webhooks/mercadopago", json={"type": "payment", "data": {"id": "999"}}).status_code == 403
    monkeypatch.setenv("APP_MODE", "cloud")

    mp_calls: list[str] = []

    def make_mp_get_mock(payment_status: str, *, ext_ref: str = "user-mp-1", amount: int = 5990) -> Any:
        def _fake_get(url: str, **kwargs: Any) -> httpx.Response:
            mp_calls.append(url)
            assert kwargs["headers"]["Authorization"] == f"Bearer {_TEST_MP_TOKEN}"
            payment_id = url.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                json={
                    "id": payment_id,
                    "status": payment_status,
                    "transaction_amount": amount,
                    "currency_id": "CLP",
                    "external_reference": ext_ref,
                    "metadata": {"user_id": ext_ref, "kind": "pass_30d"},
                },
            )

        return _fake_get

    monkeypatch.setattr(billing_service.httpx, "get", make_mp_get_mock("approved"))

    # A. Sin MP_WEBHOOK_SECRET configurado -> fail-closed 503
    monkeypatch.delenv("MP_WEBHOOK_SECRET", raising=False)
    res_no_secret = client.post(
        "/api/v1/webhooks/mercadopago?data.id=123456&type=payment",
        headers={"x-signature": "ts=1735236000,v1=deadbeef", "x-request-id": "req-0"},
        json={"type": "payment", "data": {"id": "123456"}},
    )
    assert res_no_secret.status_code == 503
    assert mp_calls == []
    monkeypatch.setenv("MP_WEBHOOK_SECRET", _TEST_MP_WEBHOOK_SECRET)

    # B. Firma ausente, malformada o HMAC invalido -> 401 sin llamar a MP ni modificar DB
    r_missing = client.post(
        "/api/v1/webhooks/mercadopago?data.id=123456&type=payment",
        json={"type": "payment", "data": {"id": "123456"}},
    )
    assert r_missing.status_code == 401

    r_malformed = client.post(
        "/api/v1/webhooks/mercadopago?data.id=123456&type=payment",
        headers={"x-signature": "invalid-format", "x-request-id": "req-1"},
        json={"type": "payment", "data": {"id": "123456"}},
    )
    assert r_malformed.status_code == 401

    wrong_sig = compute_mercadopago_signature(
        "wrong-secret",
        data_id="123456",
        request_id="req-2",
        ts="1735236000",
    )
    r_bad_sig = client.post(
        "/api/v1/webhooks/mercadopago?data.id=123456&type=payment",
        headers={"x-signature": wrong_sig, "x-request-id": "req-2"},
        json={"type": "payment", "data": {"id": "123456"}},
    )
    assert r_bad_sig.status_code == 401

    # Firma valida para id=123456 pero usada con data.id=999999 (tampering) -> 401
    tampered_sig = compute_mercadopago_signature(
        _TEST_MP_WEBHOOK_SECRET,
        data_id="123456",
        request_id="req-3",
        ts="1735236000",
    )
    r_tampered = client.post(
        "/api/v1/webhooks/mercadopago?data.id=999999&type=payment",
        headers={"x-signature": tampered_sig, "x-request-id": "req-3"},
        json={"type": "payment", "data": {"id": "999999"}},
    )
    assert r_tampered.status_code == 401
    assert mp_calls == []
    assert client.get("/api/v1/quota", headers=user_headers).json()["plan"] == "free"

    # C. Firma valida pero pago 'pending' en API de MP -> NO acredita Plus
    monkeypatch.setattr(billing_service.httpx, "get", make_mp_get_mock("pending"))
    sig_pending = compute_mercadopago_signature(
        _TEST_MP_WEBHOOK_SECRET,
        data_id="555001",
        request_id="req-pending",
        ts="1735236010",
    )
    r_pending = client.post(
        "/api/v1/webhooks/mercadopago?data.id=555001&type=payment",
        headers={"x-signature": sig_pending, "x-request-id": "req-pending"},
        json={"action": "payment.created", "type": "payment", "data": {"id": "555001"}},
    )
    assert r_pending.status_code == 200, r_pending.text
    assert r_pending.json()["status"] == "ignored"
    assert r_pending.json()["applied"] is False
    assert r_pending.json()["payment_status"] == "pending"
    assert client.get("/api/v1/quota", headers=user_headers).json()["plan"] == "free"

    # D. Firma valida + pago 'approved' en API de MP -> acredita 30 dias
    monkeypatch.setattr(billing_service.httpx, "get", make_mp_get_mock("approved"))
    sig_ok = compute_mercadopago_signature(
        _TEST_MP_WEBHOOK_SECRET,
        data_id="777888",
        request_id="req-ok-1",
        ts="1735236020",
    )
    r_ok = client.post(
        "/api/v1/webhooks/mercadopago?data.id=777888&type=payment",
        headers={"x-signature": sig_ok, "x-request-id": "req-ok-1"},
        json={"action": "payment.updated", "type": "payment", "data": {"id": "777888"}},
    )
    assert r_ok.status_code == 200, r_ok.text
    ok_body = r_ok.json()
    assert ok_body["status"] == "ok"
    assert ok_body["applied"] is True
    assert ok_body["already_processed"] is False
    assert ok_body["external_id"] == "mp:payment:777888"
    assert ok_body["user_id"] == "user-mp-1"
    assert ok_body["plan"] == "plus"
    assert ok_body["plan_expires_at"] == "2027-01-25T18:00:00Z"

    q_after = client.get("/api/v1/quota", headers=user_headers).json()
    assert q_after["plan"] == "plus"
    assert q_after["plan_expires_at"] == "2027-01-25T18:00:00Z"

    # E. Webhook duplicado (mismo payment id con otro request-id/timestamp) -> idempotente
    sig_dup = compute_mercadopago_signature(
        _TEST_MP_WEBHOOK_SECRET,
        data_id="777888",
        request_id="req-ok-retry-2",
        ts="1735236999",
    )
    r_dup = client.post(
        "/api/v1/webhooks/mercadopago?data.id=777888&type=payment",
        headers={"x-signature": sig_dup, "x-request-id": "req-ok-retry-2"},
        json={"action": "payment.updated", "type": "payment", "data": {"id": "777888"}},
    )
    assert r_dup.status_code == 200, r_dup.text
    dup_body = r_dup.json()
    assert dup_body["status"] == "ok"
    assert dup_body["applied"] is False
    assert dup_body["already_processed"] is True
    assert dup_body["plan"] == "plus"
    # Fecha de vencimiento NO se duplico a 60 dias
    assert dup_body["plan_expires_at"] == "2027-01-25T18:00:00Z"

    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        events = raw.execute("SELECT * FROM billing_events WHERE user_id = 'user-mp-1';").fetchall()
        assert len(events) == 1
        assert events[0]["provider"] == "mercadopago"
        assert events[0]["external_id"] == "mp:payment:777888"
        assert events[0]["kind"] == "pass_30d"
        assert events[0]["amount_clp"] == 5990
        assert events[0]["days_granted"] == 30
        assert events[0]["raw_status"] == "approved"


# ---------------- 5. Degradacion limpia a free al vencer plan_expires_at sin perder datos ----------------


def test_plus_expiration_degrades_cleanly_to_free_preserving_courses_and_progress(
    client: TestClient,
    cloud_billing_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # T0 = Domingo 2026-12-27 12:00 UTC -> +30 dias = Martes 2027-01-26 12:00 UTC
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    set_clock_for_tests(lambda: t0)
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "100")
    monkeypatch.setenv("CLOUD_PLUS_WEEKLY_UNITS", "700")
    monkeypatch.setenv("GROQ_API_KEY", "test_groq_key")
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock("Explicacion clara."))

    headers = _auth_headers("user-exp-1", email="expira@uni.cl", full_name="Estudiante Expira")

    # Instalar pack + crear curso manual + guardar chat + registrar progreso pedagogico
    pack_res = client.post("/api/v1/courses/install-pack", headers=headers, json=_load_demo_pack())
    assert pack_res.status_code == 200
    cid = str(pack_res.json()["course_id"])

    manual_res = client.post(
        "/api/v1/courses/manual",
        headers=headers,
        json={"id": "manual-alg-1", "code": "MAT101", "name": "Algebra Lineal", "credits": 4, "category": "mat"},
    )
    assert manual_res.status_code in (200, 201)

    # Activar Plus 30 dias via grant_plus_days
    conn = _connect()
    try:
        grant = grant_plus_days(
            conn,
            user_id="user-exp-1",
            days=30,
            provider="mercadopago",
            external_id="mp:payment:exp-001",
            kind="pass_30d",
            amount_clp=5990,
            now=t0,
        )
        assert grant.applied is True
        assert grant.plan_expires_at == "2027-01-26T12:00:00Z"
    finally:
        conn.close()

    # Registrar progreso en un nodo del arbol y un mensaje en chat
    tree_before = client.get(f"/api/v1/courses/{cid}/tree", headers=headers).json()
    first_node_id = str(tree_before["nodes"][0]["id"])
    with sqlite3.connect(str(db_path())) as raw:
        raw.execute(
            """
            UPDATE node_progress
            SET mastery_level = 2, training_reps = 4, best_score = 9.5, last_score = 9.5
            WHERE user_id = 'user-exp-1' AND course_id = ? AND node_id = ?;
            """,
            (cid, first_node_id),
        )
        raw.commit()

    assert client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Duda Plus"}).status_code == 200

    # 1 hora antes del vencimiento (misma semana lunes 2027-01-25): sigue en Plus y puede superar 100 u
    t_before_exp = datetime(2027, 1, 26, 11, 0, tzinfo=UTC)
    set_clock_for_tests(lambda: t_before_exp)
    assert client.get("/api/v1/quota", headers=headers).json()["plan"] == "plus"

    # Simular 102 u usadas en esa semana (valido en Plus=700, por encima de Free=100)
    with sqlite3.connect(str(db_path())) as raw:
        raw.execute(
            """
            INSERT INTO weekly_quota (user_id, week_start_date, units_used, units_limit, microusd_used, microusd_cap)
            VALUES ('user-exp-1', '2027-01-25', 102, 700, 0, 1500000)
            ON CONFLICT(user_id, week_start_date) DO UPDATE SET
                units_used = excluded.units_used,
                units_limit = excluded.units_limit;
            """
        )
        raw.commit()
    assert client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Aun vigente"}).status_code == 200

    # 1 minuto DESPUES del vencimiento (2027-01-26T12:01:00Z): degrada limpiamente a Free
    t_after_exp = datetime(2027, 1, 26, 12, 1, tzinfo=UTC)
    set_clock_for_tests(lambda: t_after_exp)

    q_expired = client.get("/api/v1/quota", headers=headers).json()
    assert q_expired["plan"] == "free"
    assert q_expired["remaining_pct"] == 0
    assert q_expired["plan_expires_at"] == "2027-01-26T12:00:00Z"

    # Nueva accion IA en esa semana se bloquea con limite Free (429)
    blocked = client.post(f"/api/v1/chat/{cid}", headers=headers, json={"message": "Ya expirado"})
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["code"] == "QUOTA_EXCEEDED"
    assert blocked.json()["detail"]["plan"] == "free"

    # Ningun curso, nodo, progreso ni chat se pierde tras expirar Plus
    courses_after = client.get("/api/v1/courses", headers=headers).json()
    course_ids = {c["id"] for c in courses_after}
    assert cid in course_ids
    assert "manual-alg-1" in course_ids

    tree_after = client.get(f"/api/v1/courses/{cid}/tree", headers=headers).json()
    node_progress_after = tree_after["progress"][first_node_id]
    assert node_progress_after["mastery_level"] == 2
    assert node_progress_after["training_reps"] == 4
    assert node_progress_after["best_score"] == 9.5

    chat_history = client.get(f"/api/v1/chat/{cid}", headers=headers).json()
    assert isinstance(chat_history, list) and len(chat_history) >= 2

    # Si vuelve a comprar Plus tras expirar, el nuevo vencimiento parte desde NOW() (no desde la fecha expirada)
    t_renew = datetime(2027, 2, 10, 12, 0, tzinfo=UTC)
    set_clock_for_tests(lambda: t_renew)
    conn2 = _connect()
    try:
        renewed = grant_plus_days(
            conn2,
            user_id="user-exp-1",
            days=30,
            provider="mercadopago",
            external_id="mp:payment:exp-002",
            kind="pass_30d",
            amount_clp=5990,
            now=t_renew,
        )
        assert renewed.applied is True
        assert renewed.plan == "plus"
        assert renewed.plan_expires_at == "2027-03-12T12:00:00Z"
    finally:
        conn2.close()
