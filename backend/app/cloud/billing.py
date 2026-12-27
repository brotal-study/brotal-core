"""Servicio de billing idempotente para Brotal Cloud (Fase 5).

Contrato:
- Un solo modelo basado en `users.plan` + `users.plan_expires_at`: cubre activacion manual,
  Pase 30 dias (Mercado Pago Checkout Pro) y futuras suscripciones recurrentes (Polar.sh /
  Mercado Pago Preapproval) sin alterar la tabla `users`.
- `billing_events` garantiza idempotencia estricta mediante `UNIQUE(external_id)` y
  `INSERT ... ON CONFLICT(external_id) DO NOTHING RETURNING id` (100% portable SQLite/PostgreSQL).
- `grant_plus_days(...)` acredita dias sobre `max(NOW(), plan_expires_at) + days`, fija
  `plan = 'plus'` y actualiza de inmediato el limite semanal activo en `weekly_quota`.
- Webhooks de Mercado Pago siempre verifican firma HMAC (`MP_WEBHOOK_SECRET`, fail-closed)
  y consultan el estado real `approved` directo a la API de Mercado Pago antes de acreditar.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import random
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, TypeVar

import httpx
from pydantic import BaseModel, Field

from app.cloud.auth import CurrentUser, UserPlan
from app.cloud.quota import (
    format_utc_iso,
    resolve_effective_plan,
    utc_now,
    week_start_date_for,
    weekly_limit_for_plan,
    weekly_microusd_cap_for_plan,
)
from app.config import (
    get_cloud_api_public_url,
    get_cloud_frontend_url,
    get_mp_access_token,
    get_mp_api_base_url,
    get_mp_use_sandbox,
    get_mp_webhook_secret,
    get_plus_pass_days,
    get_plus_pass_price_clp,
    get_plus_pass_title,
)
from app.db.adapter import DbConnection

logger = logging.getLogger(__name__)

BillingKind = Literal["pass_30d"]
_PAYMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_T = TypeVar("_T")


# ---------------- Excepciones de dominio ----------------


class BillingError(Exception):
    """Error base del subsistema de facturacion Cloud."""


class BillingConfigError(BillingError):
    """Faltan credenciales o configuracion del proveedor de pagos en el servidor."""


class BillingUserNotFoundError(BillingError):
    """El usuario destino no existe en `users`."""


class WebhookSignatureError(BillingError):
    """Firma HMAC ausente, malformada o invalida en webhook entrante."""


class PaymentProviderError(BillingError):
    """Fallo de comunicacion o respuesta invalida desde la API del proveedor de pagos."""


# ---------------- Modelos de respuesta / contratos ----------------


class GrantPlusResult(BaseModel):
    applied: bool
    already_processed: bool
    user_id: str
    provider: str
    external_id: str
    kind: str
    amount_clp: int = Field(ge=0)
    days_granted: int = Field(ge=0)
    raw_status: str
    plan: UserPlan
    plan_expires_at: str | None = None
    weekly_units_limit: int | None = None
    event_id: int | None = None


class CheckoutSession(BaseModel):
    provider: str
    kind: str
    checkout_url: str
    sandbox_url: str | None = None
    external_reference: str
    preference_id: str | None = None
    amount_clp: int = Field(ge=0)
    days_granted: int = Field(ge=1)


class VerifiedPayment(BaseModel):
    provider: str
    external_id: str
    payment_id: str
    user_id: str
    kind: str
    amount_clp: int = Field(ge=0)
    days_granted: int = Field(ge=1)
    raw_status: str
    approved: bool


class WebhookProcessResult(BaseModel):
    status: Literal["ok", "ignored"]
    provider: str
    applied: bool = False
    already_processed: bool = False
    reason: str | None = None
    payment_id: str | None = None
    payment_status: str | None = None
    external_id: str | None = None
    user_id: str | None = None
    plan: UserPlan | None = None
    plan_expires_at: str | None = None


# ---------------- Interfaz limpia de proveedor (preparada para Polar.sh / recurrente) ----------------


class BillingProvider(Protocol):
    """Interfaz desacoplada para pasarelas de pago (Mercado Pago hoy; Polar.sh / Preapproval manana)."""

    name: str

    def create_checkout(self, *, user: CurrentUser, kind: str = "pass_30d") -> CheckoutSession: ...

    def verify_webhook_signature(
        self,
        *,
        headers: Mapping[str, str],
        query_params: Mapping[str, str],
        raw_body: bytes,
    ) -> None: ...

    def fetch_verified_payment(self, *, payment_id: str) -> VerifiedPayment: ...


# ---------------- Helpers internos ----------------


def _is_sqlite_lock_error(exc: Exception) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _run_with_sqlite_retry(fn: Callable[[], _T], *, attempts: int = 8) -> _T:
    last_exc: Exception | None = None
    for idx in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_sqlite_lock_error(exc) or idx == attempts - 1:
                raise
            last_exc = exc
            time.sleep(0.005 + random.uniform(0.002, 0.02))
    assert last_exc is not None
    raise last_exc


def _parse_utc_datetime(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _header_ci(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return str(v).strip()
    return ""


def _parse_json_body(raw_body: bytes) -> dict[str, Any]:
    if not raw_body or not raw_body.strip():
        return {}
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _days_for_billing_kind(kind: str) -> int:
    """Devuelve los dias otorgados segun el tipo de pase/plan definido del lado del servidor."""
    cleaned = (kind or "").strip().lower()
    if cleaned in ("pass_30d", "monthly", "subscription_monthly", ""):
        return get_plus_pass_days()
    return get_plus_pass_days()


def _price_clp_for_billing_kind(kind: str) -> int:
    cleaned = (kind or "").strip().lower()
    if cleaned in ("pass_30d", ""):
        return get_plus_pass_price_clp()
    raise ValueError(f"Unsupported billing kind: {kind!r}")


# ---------------- Consultas de usuario (para CLI admin y webhooks) ----------------


def find_user_by_email(db: DbConnection, email: str) -> dict[str, Any] | None:
    """Busca un usuario por email (case-insensitive, portable SQLite/PostgreSQL)."""
    cleaned = (email or "").strip()
    if not cleaned:
        return None
    row = db.execute(
        """
        SELECT id, email, display_name, role, plan, plan_expires_at, plan_source
        FROM users
        WHERE LOWER(email) = LOWER(?)
        ORDER BY created_at ASC
        LIMIT 1;
        """,
        (cleaned,),
    ).fetchone()
    return dict(row) if row is not None else None


def find_user_by_id(db: DbConnection, user_id: str) -> dict[str, Any] | None:
    """Busca un usuario por id."""
    cleaned = (user_id or "").strip()
    if not cleaned:
        return None
    row = db.execute(
        """
        SELECT id, email, display_name, role, plan, plan_expires_at, plan_source
        FROM users
        WHERE id = ?;
        """,
        (cleaned,),
    ).fetchone()
    return dict(row) if row is not None else None


# ---------------- Nucleo idempotente: grant_plus_days ----------------


def grant_plus_days(
    db: DbConnection,
    user_id: str,
    days: int,
    provider: str,
    external_id: str,
    kind: str,
    amount_clp: int = 0,
    *,
    raw_status: str = "approved",
    now: datetime | None = None,
) -> GrantPlusResult:
    """Acredita dias de Plan Plus de forma estrictamente idempotente y actualiza la cuota activa.

    Reglas:
    1. Si `external_id` ya existe en `billing_events`, no modifica `users` ni `weekly_quota`
       y retorna `applied=False, already_processed=True`.
    2. Si es nuevo, registra `billing_events`, fija `users.plan = 'plus'` y
       `plan_expires_at = max(NOW(), plan_expires_at) + days`, y eleva al instante el limite
       semanal activo en `weekly_quota` para la semana en curso.
    """
    uid = (user_id or "").strip()
    if not uid or uid == "local":
        raise ValueError("user_id invalido para acreditar Plan Plus.")
    days_int = int(days)
    if days_int <= 0:
        raise ValueError("days debe ser un entero positivo (> 0).")
    clean_provider = (provider or "").strip().lower()
    if not clean_provider:
        raise ValueError("provider es obligatorio.")
    clean_ext_id = (external_id or "").strip()
    if not clean_ext_id:
        raise ValueError("external_id es obligatorio para garantizar idempotencia.")
    clean_kind = (kind or "").strip().lower()
    if not clean_kind:
        raise ValueError("kind es obligatorio.")
    amount_int = int(amount_clp)
    if amount_int < 0:
        raise ValueError("amount_clp no puede ser negativo.")
    clean_status = (raw_status or "approved").strip().lower() or "approved"

    ref = (now or utc_now()).astimezone(UTC)
    now_iso = format_utc_iso(ref)
    week_start = week_start_date_for(ref)
    plus_units_limit = weekly_limit_for_plan("plus")
    plus_microusd_cap = weekly_microusd_cap_for_plan("plus")
    assert plus_units_limit is not None

    def _attempt() -> GrantPlusResult:
        try:
            if db.dialect == "sqlite" and not getattr(db.raw, "in_transaction", False):
                db.execute("BEGIN IMMEDIATE;")

            user_sql = (
                "SELECT id, email, display_name, role, plan, plan_expires_at, plan_source "
                "FROM users WHERE id = ? FOR UPDATE;"
                if db.dialect == "postgres"
                else "SELECT id, email, display_name, role, plan, plan_expires_at, plan_source "
                "FROM users WHERE id = ?;"
            )
            user_row = db.execute(user_sql, (uid,)).fetchone()
            if user_row is None:
                db.rollback()
                raise BillingUserNotFoundError(f"User '{uid}' not found.")

            inserted = db.execute(
                """
                INSERT INTO billing_events (
                    user_id, provider, external_id, kind, amount_clp, days_granted, raw_status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(external_id) DO NOTHING
                RETURNING id;
                """,
                (
                    uid,
                    clean_provider,
                    clean_ext_id,
                    clean_kind,
                    amount_int,
                    days_int,
                    clean_status,
                    now_iso,
                ),
            ).fetchone()

            if inserted is None:
                existing_evt = db.execute(
                    "SELECT id FROM billing_events WHERE external_id = ?;",
                    (clean_ext_id,),
                ).fetchone()
                db.commit()
                current_user = CurrentUser(
                    id=str(user_row["id"]),
                    email=str(user_row["email"]) if user_row["email"] is not None else None,
                    display_name=str(user_row["display_name"] or "Estudiante"),
                    role=user_row["role"],
                    plan=user_row["plan"],
                    plan_expires_at=(
                        str(user_row["plan_expires_at"])
                        if user_row["plan_expires_at"] is not None
                        else None
                    ),
                )
                eff_plan = resolve_effective_plan(current_user, now=ref)
                return GrantPlusResult(
                    applied=False,
                    already_processed=True,
                    user_id=uid,
                    provider=clean_provider,
                    external_id=clean_ext_id,
                    kind=clean_kind,
                    amount_clp=amount_int,
                    days_granted=0,
                    raw_status=clean_status,
                    plan=eff_plan,
                    plan_expires_at=current_user.plan_expires_at,
                    weekly_units_limit=weekly_limit_for_plan(eff_plan),
                    event_id=int(existing_evt["id"]) if existing_evt is not None else None,
                )

            existing_exp = _parse_utc_datetime(user_row["plan_expires_at"])
            base_dt = existing_exp if (existing_exp is not None and existing_exp > ref) else ref
            new_exp_iso = format_utc_iso(base_dt + timedelta(days=days_int))
            plan_source = f"{clean_provider}:{clean_kind}"

            db.execute(
                """
                UPDATE users
                SET plan = 'plus',
                    plan_expires_at = ?,
                    plan_source = ?
                WHERE id = ?;
                """,
                (new_exp_iso, plan_source, uid),
            )

            # Actualiza el limite semanal activo al instante conservando units_used / microusd_used
            db.execute(
                """
                INSERT INTO weekly_quota (
                    user_id, week_start_date, units_used, units_limit, microusd_used, microusd_cap, updated_at
                )
                VALUES (?, ?, 0, ?, 0, ?, ?)
                ON CONFLICT(user_id, week_start_date) DO UPDATE SET
                    units_limit = excluded.units_limit,
                    microusd_cap = excluded.microusd_cap,
                    updated_at = excluded.updated_at;
                """,
                (uid, week_start, plus_units_limit, plus_microusd_cap, now_iso),
            )

            db.commit()
            return GrantPlusResult(
                applied=True,
                already_processed=False,
                user_id=uid,
                provider=clean_provider,
                external_id=clean_ext_id,
                kind=clean_kind,
                amount_clp=amount_int,
                days_granted=days_int,
                raw_status=clean_status,
                plan="plus",
                plan_expires_at=new_exp_iso,
                weekly_units_limit=plus_units_limit,
                event_id=int(inserted["id"]),
            )
        except BillingUserNotFoundError:
            raise
        except Exception:
            try:
                db.rollback()
            except Exception:
                logger.debug("Rollback failed during billing DB operation", exc_info=True)
            raise

    return _run_with_sqlite_retry(_attempt)


# ---------------- Firma HMAC Mercado Pago ----------------


def compute_mercadopago_signature(
    secret: str,
    *,
    data_id: str = "",
    request_id: str = "",
    ts: str = "",
) -> str:
    """Genera el valor del header `x-signature` de Mercado Pago (`ts=...,v1=...`)."""
    parts: list[str] = []
    norm_id = (data_id or "").strip().lower()
    if norm_id:
        parts.append(f"id:{norm_id};")
    if request_id.strip():
        parts.append(f"request-id:{request_id.strip()};")
    if ts.strip():
        parts.append(f"ts:{ts.strip()};")
    manifest = "".join(parts)
    digest = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"ts={ts.strip()},v1={digest}"


def _parse_mp_signature_header(raw_header: str) -> tuple[str, str]:
    if not raw_header or not raw_header.strip():
        raise WebhookSignatureError("Missing x-signature header.")
    pairs: dict[str, str] = {}
    for segment in raw_header.split(","):
        item = segment.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        pairs[k.strip().lower()] = v.strip()
    ts = pairs.get("ts", "")
    v1 = pairs.get("v1", "")
    if not ts or not v1:
        raise WebhookSignatureError("Malformed x-signature header (expected ts and v1).")
    return ts, v1


def _extract_mp_data_id(query_params: Mapping[str, str], payload: dict[str, Any]) -> str:
    for qk in ("data.id", "id"):
        val = str(query_params.get(qk) or "").strip()
        if val:
            return val
    data = payload.get("data")
    if isinstance(data, dict) and data.get("id") is not None:
        return str(data["id"]).strip()
    return ""


# ---------------- Proveedor Mercado Pago Checkout Pro ----------------


class MercadoPagoProvider:
    """Proveedor de pago unico 30 dias via Mercado Pago Checkout Pro."""

    name: str = "mercadopago"

    def _require_access_token(self) -> str:
        token = get_mp_access_token()
        if not token:
            raise BillingConfigError(
                "Mercado Pago checkout is not configured (missing MP_ACCESS_TOKEN)."
            )
        return token

    def _require_webhook_secret(self) -> str:
        secret = get_mp_webhook_secret()
        if not secret:
            raise BillingConfigError(
                "Mercado Pago webhook secret is not configured (missing MP_WEBHOOK_SECRET)."
            )
        return secret

    def create_checkout(self, *, user: CurrentUser, kind: str = "pass_30d") -> CheckoutSession:
        token = self._require_access_token()
        price_clp = _price_clp_for_billing_kind(kind)
        days_granted = _days_for_billing_kind(kind)
        title = get_plus_pass_title()
        base_url = get_mp_api_base_url()

        payload: dict[str, Any] = {
            "items": [
                {
                    "id": f"brotal-plus-{days_granted}d",
                    "title": title,
                    "description": (
                        f"Acceso Plan Plus por {days_granted} dias (pago unico sin renovacion automatica)"
                    ),
                    "quantity": 1,
                    "currency_id": "CLP",
                    "unit_price": price_clp,
                }
            ],
            "external_reference": user.id,
            "metadata": {
                "user_id": user.id,
                "kind": kind,
                "days": days_granted,
            },
        }
        if user.email:
            payload["payer"] = {"email": user.email}

        frontend_url = get_cloud_frontend_url()
        if frontend_url:
            payload["back_urls"] = {
                "success": f"{frontend_url}/?billing=success",
                "pending": f"{frontend_url}/?billing=pending",
                "failure": f"{frontend_url}/?billing=failure",
            }
            if frontend_url.startswith("https://"):
                payload["auto_return"] = "approved"

        api_public_url = get_cloud_api_public_url()
        if api_public_url and api_public_url.startswith("https://"):
            payload["notification_url"] = f"{api_public_url}/api/v1/webhooks/mercadopago"

        try:
            resp = httpx.post(
                f"{base_url}/checkout/preferences",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=15.0,
            )
        except httpx.HTTPError as exc:
            raise PaymentProviderError(f"Failed to contact Mercado Pago API: {exc}") from exc

        if resp.status_code >= 400:
            raise PaymentProviderError(
                f"Mercado Pago rejected preference creation (HTTP {resp.status_code})."
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise PaymentProviderError("Mercado Pago returned invalid JSON for preference.") from exc

        if not isinstance(data, dict):
            raise PaymentProviderError("Mercado Pago returned unexpected preference response.")

        init_point = str(data.get("init_point") or "").strip()
        sandbox_point = str(data.get("sandbox_init_point") or "").strip() or None
        checkout_url = (sandbox_point or init_point) if get_mp_use_sandbox() else (init_point or sandbox_point or "")
        if not checkout_url:
            raise PaymentProviderError("Mercado Pago preference missing init_point.")

        pref_id = str(data.get("id") or "").strip() or None
        return CheckoutSession(
            provider=self.name,
            kind=kind,
            checkout_url=checkout_url,
            sandbox_url=sandbox_point,
            external_reference=user.id,
            preference_id=pref_id,
            amount_clp=price_clp,
            days_granted=days_granted,
        )

    def verify_webhook_signature(
        self,
        *,
        headers: Mapping[str, str],
        query_params: Mapping[str, str],
        raw_body: bytes,
    ) -> None:
        secret = self._require_webhook_secret()
        sig_header = _header_ci(headers, "x-signature")
        ts, received_v1 = _parse_mp_signature_header(sig_header)
        request_id = _header_ci(headers, "x-request-id")
        payload = _parse_json_body(raw_body)
        data_id = _extract_mp_data_id(query_params, payload)

        parts: list[str] = []
        if data_id:
            parts.append(f"id:{data_id.lower()};")
        if request_id:
            parts.append(f"request-id:{request_id};")
        parts.append(f"ts:{ts};")
        manifest = "".join(parts)

        expected_v1 = hmac.new(
            secret.encode("utf-8"),
            manifest.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected_v1, received_v1.lower()):
            raise WebhookSignatureError("Invalid Mercado Pago webhook HMAC signature.")

    def fetch_verified_payment(self, *, payment_id: str) -> VerifiedPayment:
        token = self._require_access_token()
        cleaned_id = (payment_id or "").strip()
        if not _PAYMENT_ID_RE.fullmatch(cleaned_id):
            raise ValueError(f"Invalid payment_id format: {payment_id!r}")

        base_url = get_mp_api_base_url()
        try:
            resp = httpx.get(
                f"{base_url}/v1/payments/{cleaned_id}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=15.0,
            )
        except httpx.HTTPError as exc:
            raise PaymentProviderError(f"Failed to verify payment with Mercado Pago: {exc}") from exc

        if resp.status_code >= 400:
            raise PaymentProviderError(
                f"Mercado Pago payment lookup failed (HTTP {resp.status_code})."
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise PaymentProviderError("Mercado Pago returned invalid JSON for payment.") from exc

        if not isinstance(data, dict):
            raise PaymentProviderError("Mercado Pago returned unexpected payment response.")

        raw_status = str(data.get("status") or "").strip().lower()
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        ext_ref = str(data.get("external_reference") or "").strip()
        if not ext_ref and metadata.get("user_id") is not None:
            ext_ref = str(metadata["user_id"]).strip()

        kind = str(metadata.get("kind") or "pass_30d").strip().lower() or "pass_30d"
        raw_amount = data.get("transaction_amount")
        try:
            amount_clp = max(0, round(float(raw_amount))) if raw_amount is not None else 0
        except (TypeError, ValueError):
            amount_clp = 0

        resolved_id = str(data.get("id") or cleaned_id).strip() or cleaned_id
        return VerifiedPayment(
            provider=self.name,
            external_id=f"mp:payment:{resolved_id}",
            payment_id=resolved_id,
            user_id=ext_ref,
            kind=kind,
            amount_clp=amount_clp,
            days_granted=_days_for_billing_kind(kind),
            raw_status=raw_status,
            approved=(raw_status == "approved"),
        )


_PROVIDERS: dict[str, BillingProvider] = {
    "mercadopago": MercadoPagoProvider(),
}


def get_billing_provider(name: str = "mercadopago") -> BillingProvider:
    """Devuelve el proveedor de billing registrado (extensible a Polar.sh sin tocar `users`)."""
    cleaned = (name or "mercadopago").strip().lower()
    provider = _PROVIDERS.get(cleaned)
    if provider is None:
        raise ValueError(f"Unsupported billing provider: {name!r}")
    return provider


def process_mercadopago_webhook(
    db: DbConnection,
    *,
    headers: Mapping[str, str],
    query_params: Mapping[str, str],
    raw_body: bytes,
    now: datetime | None = None,
) -> WebhookProcessResult:
    """Verifica firma HMAC, consulta estado `approved` directo a MP y acredita 30 dias idempotentemente."""
    provider = MercadoPagoProvider()
    provider.verify_webhook_signature(
        headers=headers,
        query_params=query_params,
        raw_body=raw_body,
    )

    payload = _parse_json_body(raw_body)
    event_type = str(
        payload.get("type") or query_params.get("type") or query_params.get("topic") or ""
    ).strip().lower()
    if event_type and event_type != "payment":
        return WebhookProcessResult(
            status="ignored",
            provider=provider.name,
            applied=False,
            reason=f"unsupported_event_type:{event_type}",
        )

    payment_id = _extract_mp_data_id(query_params, payload)
    if not payment_id or not _PAYMENT_ID_RE.fullmatch(payment_id):
        raise ValueError("Missing or invalid payment id in Mercado Pago webhook.")

    verified = provider.fetch_verified_payment(payment_id=payment_id)
    if not verified.approved:
        return WebhookProcessResult(
            status="ignored",
            provider=provider.name,
            applied=False,
            already_processed=False,
            reason="payment_not_approved",
            payment_id=verified.payment_id,
            payment_status=verified.raw_status,
            external_id=verified.external_id,
            user_id=verified.user_id or None,
        )

    if not verified.user_id:
        raise ValueError("Approved Mercado Pago payment is missing external_reference (user_id).")

    grant = grant_plus_days(
        db,
        user_id=verified.user_id,
        days=verified.days_granted,
        provider=verified.provider,
        external_id=verified.external_id,
        kind=verified.kind,
        amount_clp=verified.amount_clp,
        raw_status=verified.raw_status,
        now=now,
    )
    return WebhookProcessResult(
        status="ok",
        provider=verified.provider,
        applied=grant.applied,
        already_processed=grant.already_processed,
        payment_id=verified.payment_id,
        payment_status=verified.raw_status,
        external_id=grant.external_id,
        user_id=grant.user_id,
        plan=grant.plan,
        plan_expires_at=grant.plan_expires_at,
    )
