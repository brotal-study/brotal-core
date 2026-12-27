"""Motor de cuotas semanales, ledger de uso IA y circuit breaker global para Brotal Cloud (Fase 2).

Contrato:
- En APP_MODE=local: `get_quota_guard()` devuelve `NoOpQuotaGuard` (sin limites, sin bloqueos ni
  escrituras en base de datos).
- En APP_MODE=cloud: `get_quota_guard()` devuelve `CloudQuotaGuard`:
  1. `weekly_quota` por `(user_id, week_start_date)` con lazy reset automatico cada lunes
     (zona horaria configurable via `CLOUD_QUOTA_TIMEZONE`, default `America/Santiago`) y reserva
     atomica (`check_and_reserve`) con `ON CONFLICT` portable entre SQLite y PostgreSQL.
  2. `usage_events` con registro exacto de tokens reales y costos (`input_tokens`, `output_tokens`,
     `cost_microusd`, `quota_units`, `cache_hit`) + conciliacion (`record_usage`) sobre
     `weekly_quota.microusd_used` y liberacion (`release_reservation`) si el proveedor LLM falla.
  3. Circuit breaker global (`CLOUD_DAILY_BUDGET_USD`, default `1.50`): al `80%` del presupuesto
     diario del tier `free` degrada a modelos economicos; al `100%` bloquea nuevas generaciones
     `free` con HTTP `503 SERVICE_BUDGET_PAUSED` sin afectar `plus`, lecturas ni evaluacion
     determinista (`0 u`).
  4. Al agotar la cuota semanal del usuario devuelve HTTP `429` estructurado con
     `code="QUOTA_EXCEEDED"`, `remaining_pct`, `reset_at` y mensaje claro.
"""
from __future__ import annotations

import contextvars
import logging
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from types import TracebackType
from typing import Annotated, Any, Literal, Protocol, Self, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends
from pydantic import BaseModel, Field

from app.cloud.auth import CurrentUser, UserPlan
from app.config import (
    get_cloud_daily_budget_usd,
    get_cloud_free_weekly_microusd_cap,
    get_cloud_free_weekly_units,
    get_cloud_plus_weekly_microusd_cap,
    get_cloud_plus_weekly_units,
    get_cloud_quota_timezone,
    get_secret,
    is_cloud_mode,
)
from app.db.adapter import DbConnection
from app.db.database import _connect

logger = logging.getLogger(__name__)

BudgetStatus = Literal["normal", "degraded", "paused"]

BUDGET_DEGRADE_THRESHOLD = 0.80
BUDGET_PAUSE_THRESHOLD = 1.00

ACTION_QUOTA_COSTS: dict[str, int] = {
    "ingest": 15,
    "ingest_multipass": 30,
    "cinema_reel": 8,
    "exam_route": 6,
    "storyboard": 5,
    "regenerate_story": 4,
    "regenerate_questions": 4,
    "evaluate_llm": 2,
    "chat": 1,
    "language_chat": 1,
    "day_check": 2,
    "stt": 2,
}

_ACTION_ALIASES: dict[str, str] = {
    "ingest_local": "ingest",
    "ingest_local_multipass": "ingest_multipass",
    "evaluate": "evaluate_llm",
    "day_check_evaluate": "day_check",
}

_NON_LLM_PROVIDERS = frozenset({"", "none", "local_fallback", "deterministic"})

_CLOCK_OVERRIDE: Callable[[], datetime] | None = None


def utc_now() -> datetime:
    """Devuelve el instante actual en UTC (inyectable en tests)."""
    if _CLOCK_OVERRIDE is not None:
        dt = _CLOCK_OVERRIDE()
        return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return datetime.now(UTC)


def set_clock_for_tests(clock_fn: Callable[[], datetime] | None) -> None:
    """Fija o restaura el reloj usado por el motor de cuotas (solo tests)."""
    global _CLOCK_OVERRIDE
    _CLOCK_OVERRIDE = clock_fn


def resolve_quota_timezone() -> tzinfo:
    """Resuelve la zona horaria IANA configurada (default America/Santiago, fallback UTC)."""
    raw = get_cloud_quota_timezone().strip()
    if not raw or raw.upper() == "UTC":
        return UTC
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Zona horaria CLOUD_QUOTA_TIMEZONE invalida (%r); usando UTC.", raw)
        return UTC


def format_utc_iso(dt: datetime) -> str:
    aware = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.isoformat().replace("+00:00", "Z")


def format_tz_iso(dt: datetime) -> str:
    """Formatea un datetime aware en ISO-8601 (con 'Z' si es UTC o offset IANA si es local)."""
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    if aware.utcoffset() == timedelta(0):
        return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return aware.isoformat()


def canonical_action_name(action: str) -> str:
    cleaned = (action or "").strip().lower()
    return _ACTION_ALIASES.get(cleaned, cleaned or "chat")


def get_action_cost(action: str) -> int:
    """Devuelve el peso configurable de una accion IA (permite override por CLOUD_QUOTA_COST_<ACCION>)."""
    canon = canonical_action_name(action)
    env_key = f"CLOUD_QUOTA_COST_{canon.upper()}"
    override = get_secret(env_key, "")
    if override:
        try:
            return max(0, int(override))
        except ValueError:
            pass
    return ACTION_QUOTA_COSTS.get(canon, 1)


def week_start_date_for(dt: datetime | None = None) -> str:
    """Devuelve YYYY-MM-DD del lunes actual en la zona horaria de cuotas (lazy reset lunes)."""
    tz = resolve_quota_timezone()
    ref = (dt or utc_now()).astimezone(tz).date()
    monday = ref - timedelta(days=ref.weekday())
    return monday.isoformat()


def next_monday_reset_at(dt: datetime | None = None) -> datetime:
    """Devuelve el proximo lunes 00:00:00 en la zona horaria de cuotas."""
    tz = resolve_quota_timezone()
    ref = (dt or utc_now()).astimezone(tz).date()
    monday = ref - timedelta(days=ref.weekday())
    next_mon = monday + timedelta(days=7)
    return datetime(next_mon.year, next_mon.month, next_mon.day, 0, 0, 0, tzinfo=tz)


def usage_date_for(dt: datetime | None = None) -> str:
    """Devuelve YYYY-MM-DD del dia actual en la zona horaria de cuotas (circuit breaker diario)."""
    tz = resolve_quota_timezone()
    return (dt or utc_now()).astimezone(tz).date().isoformat()


def next_daily_reset_at(dt: datetime | None = None) -> datetime:
    """Devuelve la proxima medianoche 00:00:00 en la zona horaria de cuotas."""
    tz = resolve_quota_timezone()
    ref = (dt or utc_now()).astimezone(tz).date()
    tomorrow = ref + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 0, 0, tzinfo=tz)


def estimate_ingest_units(
    file_tuples: Sequence[tuple[str, bytes]],
    *,
    mode: str = "replace",
) -> int:
    """Estima el peso en unidades de una ingesta BYOF (15 u single-pass/append hasta 30 u multi-pass)."""
    base = get_action_cost("ingest")
    multi = get_action_cost("ingest_multipass")
    if mode == "append":
        return base
    total_bytes = sum(len(raw) for _, raw in file_tuples)
    if total_bytes <= 45_000:
        return base
    if total_bytes <= 120_000:
        return min(multi, max(base, 20))
    if total_bytes <= 250_000:
        return min(multi, max(base, 25))
    return multi


def resolve_effective_plan(user: CurrentUser, *, now: datetime | None = None) -> UserPlan:
    """Resuelve el plan efectivo considerando expiracion de Plus (baja suavemente a 'free')."""
    if user.plan == "local":
        return "local"
    if user.plan == "plus":
        if not user.plan_expires_at:
            return "plus"
        try:
            exp = datetime.fromisoformat(user.plan_expires_at)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            ref = (now or utc_now()).astimezone(UTC)
            if exp > ref:
                return "plus"
        except ValueError:
            return "free"
        return "free"
    return "free"


def weekly_limit_for_plan(plan: UserPlan) -> int | None:
    """Devuelve el limite semanal de unidades segun el plan efectivo (None en local)."""
    if plan == "local":
        return None
    if plan == "plus":
        return get_cloud_plus_weekly_units()
    return get_cloud_free_weekly_units()


def weekly_microusd_cap_for_plan(plan: UserPlan) -> int:
    """Devuelve el tope semanal de microUSD segun el plan efectivo (0 en local o si desactivado)."""
    if plan == "local":
        return 0
    if plan == "plus":
        return get_cloud_plus_weekly_microusd_cap()
    return get_cloud_free_weekly_microusd_cap()


# ---------------- Excepciones de dominio (429 QUOTA_EXCEEDED / 503 SERVICE_BUDGET_PAUSED) ----------------


class QuotaExceededError(Exception):
    """Error cuando el usuario agota su cuota semanal (HTTP 429 QUOTA_EXCEEDED)."""

    status_code: int = 429
    code: str = "QUOTA_EXCEEDED"

    def __init__(
        self,
        *,
        action: str,
        units_required: int,
        units_used: int,
        units_limit: int,
        plan: UserPlan,
        week_start_date: str,
        reset_at: datetime,
        microusd_exhausted: bool = False,
        now: datetime | None = None,
        message: str | None = None,
    ) -> None:
        self.action = canonical_action_name(action)
        self.units_required = max(0, int(units_required))
        self.units_used = max(0, int(units_used))
        self.units_limit = max(0, int(units_limit))
        self.units_remaining = max(0, self.units_limit - self.units_used)
        if microusd_exhausted or self.units_limit <= 0 or self.units_remaining == 0:
            self.remaining_pct = 0
        else:
            self.remaining_pct = max(0, min(100, round((self.units_remaining / self.units_limit) * 100)))
        self.plan = plan
        self.week_start_date = week_start_date
        self.reset_at = reset_at
        ref = (now or utc_now()).astimezone(UTC)
        self.retry_after_seconds = max(1, int((reset_at.astimezone(UTC) - ref).total_seconds()))
        self.message = message or (
            "Alcanzaste tu cuota semanal de generaciones IA. "
            "Puedes seguir estudiando tu contenido ya cargado, arboles de habilidades y "
            "ejercicios interactivos sin limite; tu cuota se recarga el proximo lunes."
        )
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "remaining_pct": self.remaining_pct,
            "reset_at": format_tz_iso(self.reset_at),
            "message": self.message,
            "action": self.action,
            "plan": self.plan,
            "week_start_date": self.week_start_date,
        }


class ServiceBudgetPausedError(Exception):
    """Error cuando el circuit breaker global alcanza el 100% del presupuesto diario Free (HTTP 503)."""

    status_code: int = 503
    code: str = "SERVICE_BUDGET_PAUSED"

    def __init__(
        self,
        *,
        action: str,
        reset_at: datetime,
        now: datetime | None = None,
        message: str | None = None,
    ) -> None:
        self.action = canonical_action_name(action)
        self.reset_at = reset_at
        ref = (now or utc_now()).astimezone(UTC)
        self.retry_after_seconds = max(1, int((reset_at.astimezone(UTC) - ref).total_seconds()))
        self.message = message or (
            "Las generaciones IA del plan gratuito estan pausadas temporalmente por hoy al "
            "alcanzarse el presupuesto diario global. Puedes seguir estudiando tus cursos, "
            "contenido ya cargado y ejercicios interactivos sin limite, o volver manana."
        )
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "reset_at": format_tz_iso(self.reset_at),
            "message": self.message,
            "action": self.action,
        }


# ---------------- ContextVar de telemetria LLM y degradacion economica ----------------


@dataclass(frozen=True)
class RecordedLlmCall:
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_microusd: int = 0


class QuotaExecutionContext:
    """Contexto por ejecucion que conecta ai_router con el motor de cuotas sin alterar firmas."""

    def __init__(self, *, degraded: bool = False) -> None:
        self.degraded = degraded
        self._lock = threading.Lock()
        self._calls: list[RecordedLlmCall] = []

    def record(
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_microusd: int = 0,
    ) -> None:
        with self._lock:
            self._calls.append(
                RecordedLlmCall(
                    provider=(provider or "none").strip() or "none",
                    model=(model or "").strip(),
                    input_tokens=max(0, int(input_tokens)),
                    output_tokens=max(0, int(output_tokens)),
                    cost_microusd=max(0, int(cost_microusd)),
                )
            )

    @property
    def calls(self) -> list[RecordedLlmCall]:
        with self._lock:
            return list(self._calls)

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self._calls)


_ACTIVE_QUOTA_CTX: contextvars.ContextVar[QuotaExecutionContext | None] = contextvars.ContextVar(
    "brotal_active_quota_ctx",
    default=None,
)


def get_active_quota_context() -> QuotaExecutionContext | None:
    return _ACTIVE_QUOTA_CTX.get()


def is_degraded_model_mode() -> bool:
    ctx = _ACTIVE_QUOTA_CTX.get()
    return bool(ctx and ctx.degraded)


def record_llm_usage(
    *,
    provider: str,
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_microusd: int = 0,
) -> None:
    """Registra una llamada LLM/STT real en el contexto activo (no-op fuera de una reserva cloud)."""
    ctx = _ACTIVE_QUOTA_CTX.get()
    if ctx is not None:
        ctx.record(
            provider=provider,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_microusd=cost_microusd,
        )


# ---------------- Modelos de estado ----------------


@dataclass(frozen=True)
class DailyBudgetState:
    budget_usd: float
    budget_microusd: int
    spent_microusd: int
    ratio: float
    status: BudgetStatus


@dataclass(frozen=True)
class WeeklyQuotaRow:
    units_used: int
    units_limit: int
    microusd_used: int
    microusd_cap: int


class QuotaStatus(BaseModel):
    """Contrato limpio de GET /api/v1/quota sin exponer calculos crudos de tokens."""

    unlimited_local: bool
    plan: UserPlan
    remaining_pct: int = Field(ge=0, le=100)
    reset_at: str | None = None
    plan_expires_at: str | None = None


# ---------------- Operaciones SQL portables (SQLite + PostgreSQL, cero INSERT OR) ----------------


def _is_sqlite_lock_error(exc: Exception) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


_T = TypeVar("_T")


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


def get_daily_budget_state(
    conn: DbConnection | None = None,
    *,
    now: datetime | None = None,
) -> DailyBudgetState:
    """Evalua el gasto diario global del tier Free contra CLOUD_DAILY_BUDGET_USD."""
    ref = (now or utc_now()).astimezone(UTC)
    usage_date = usage_date_for(ref)
    budget_usd = get_cloud_daily_budget_usd()
    budget_microusd = round(budget_usd * 1_000_000)

    own_conn = conn is None
    db = _connect() if own_conn else conn
    assert db is not None
    try:
        row = db.execute(
            """
            SELECT COALESCE(SUM(cost_microusd), 0) AS spent_microusd
            FROM usage_events
            WHERE usage_date = ? AND plan = 'free';
            """,
            (usage_date,),
        ).fetchone()
        spent_microusd = int(row["spent_microusd"]) if row is not None else 0
    finally:
        if own_conn:
            db.close()

    if budget_microusd <= 0:
        return DailyBudgetState(
            budget_usd=budget_usd,
            budget_microusd=0,
            spent_microusd=spent_microusd,
            ratio=1.0,
            status="paused",
        )

    ratio = spent_microusd / budget_microusd
    if ratio >= BUDGET_PAUSE_THRESHOLD:
        status: BudgetStatus = "paused"
    elif ratio >= BUDGET_DEGRADE_THRESHOLD:
        status = "degraded"
    else:
        status = "normal"

    return DailyBudgetState(
        budget_usd=budget_usd,
        budget_microusd=budget_microusd,
        spent_microusd=spent_microusd,
        ratio=ratio,
        status=status,
    )


def get_weekly_quota_row(
    user_id: str,
    week_start_date: str,
    *,
    default_limit: int,
    default_microusd_cap: int,
    conn: DbConnection | None = None,
) -> WeeklyQuotaRow:
    """Lee la fila semanal de (user_id, week_start_date); devuelve ceros si aun no existe (lazy reset)."""
    own_conn = conn is None
    db = _connect() if own_conn else conn
    assert db is not None
    try:
        row = db.execute(
            """
            SELECT units_used, units_limit, microusd_used, microusd_cap
            FROM weekly_quota
            WHERE user_id = ? AND week_start_date = ?;
            """,
            (user_id, week_start_date),
        ).fetchone()
        if row is None:
            return WeeklyQuotaRow(
                units_used=0,
                units_limit=default_limit,
                microusd_used=0,
                microusd_cap=default_microusd_cap,
            )
        return WeeklyQuotaRow(
            units_used=int(row["units_used"]),
            units_limit=default_limit,
            microusd_used=int(row["microusd_used"]),
            microusd_cap=default_microusd_cap,
        )
    finally:
        if own_conn:
            db.close()


def get_weekly_quota_usage(
    user_id: str,
    week_start_date: str,
    *,
    conn: DbConnection | None = None,
) -> int:
    """Lee units_used para (user_id, week_start_date); devuelve 0 si aun no existe (lazy reset)."""
    row = get_weekly_quota_row(
        user_id,
        week_start_date,
        default_limit=get_cloud_free_weekly_units(),
        default_microusd_cap=get_cloud_free_weekly_microusd_cap(),
        conn=conn,
    )
    return row.units_used


def reserve_weekly_units(
    *,
    user_id: str,
    plan: UserPlan,
    units: int,
    action: str,
    now: datetime | None = None,
    conn: DbConnection | None = None,
) -> tuple[int, int, str]:
    """Reserva unidades atomicamente en `weekly_quota` con lazy reset lunes.

    Devuelve `(units_used_after, units_limit, week_start_date)` o lanza `QuotaExceededError`.
    """
    ref = (now or utc_now()).astimezone(UTC)
    week_start = week_start_date_for(ref)
    now_iso = format_utc_iso(ref)
    units_req = max(0, int(units))
    limit = weekly_limit_for_plan(plan)
    microusd_cap = weekly_microusd_cap_for_plan(plan)
    assert limit is not None, "reserve_weekly_units no debe invocarse para plan local"

    def _attempt() -> tuple[int, int, str]:
        own_conn = conn is None
        db = _connect() if own_conn else conn
        assert db is not None
        try:
            if db.dialect == "sqlite" and not getattr(db.raw, "in_transaction", False):
                db.execute("BEGIN IMMEDIATE;")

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
                (user_id, week_start, limit, microusd_cap, now_iso),
            )
            row = db.execute(
                """
                UPDATE weekly_quota
                SET units_used = units_used + ?,
                    updated_at = ?
                WHERE user_id = ?
                  AND week_start_date = ?
                  AND units_used + ? <= units_limit
                  AND (microusd_cap <= 0 OR microusd_used < microusd_cap)
                RETURNING units_used, units_limit;
                """,
                (units_req, now_iso, user_id, week_start, units_req),
            ).fetchone()

            if row is not None:
                db.commit()
                return (int(row["units_used"]), int(row["units_limit"]), week_start)

            cur_row = db.execute(
                """
                SELECT units_used, units_limit, microusd_used, microusd_cap
                FROM weekly_quota
                WHERE user_id = ? AND week_start_date = ?;
                """,
                (user_id, week_start),
            ).fetchone()
            db.commit()
            used_now = int(cur_row["units_used"]) if cur_row is not None else 0
            limit_now = int(cur_row["units_limit"]) if cur_row is not None else limit
            m_used = int(cur_row["microusd_used"]) if cur_row is not None else 0
            m_cap = int(cur_row["microusd_cap"]) if cur_row is not None else microusd_cap
            raise QuotaExceededError(
                action=action,
                units_required=units_req,
                units_used=used_now,
                units_limit=limit_now,
                plan=plan,
                week_start_date=week_start,
                reset_at=next_monday_reset_at(ref),
                microusd_exhausted=(m_cap > 0 and m_used >= m_cap),
                now=ref,
            )
        except QuotaExceededError:
            raise
        except Exception:
            try:
                db.rollback()
            except Exception:
                logger.debug("Rollback failed during quota DB operation", exc_info=True)
            raise
        finally:
            if own_conn:
                db.close()

    return _run_with_sqlite_retry(_attempt)


def refund_weekly_units(
    *,
    user_id: str,
    week_start_date: str,
    units: int,
    now: datetime | None = None,
    conn: DbConnection | None = None,
) -> None:
    """Libera unidades reservadas en caso de error de proveedor LLM o fallback offline."""
    units_back = max(0, int(units))
    if units_back == 0:
        return
    ref = (now or utc_now()).astimezone(UTC)
    now_iso = format_utc_iso(ref)

    def _attempt() -> None:
        own_conn = conn is None
        db = _connect() if own_conn else conn
        assert db is not None
        try:
            if db.dialect == "sqlite" and not getattr(db.raw, "in_transaction", False):
                db.execute("BEGIN IMMEDIATE;")
            db.execute(
                """
                UPDATE weekly_quota
                SET units_used = CASE WHEN units_used >= ? THEN units_used - ? ELSE 0 END,
                    updated_at = ?
                WHERE user_id = ? AND week_start_date = ?;
                """,
                (units_back, units_back, now_iso, user_id, week_start_date),
            )
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                logger.debug("Rollback failed during quota DB operation", exc_info=True)
            raise
        finally:
            if own_conn:
                db.close()

    _run_with_sqlite_retry(_attempt)


def add_weekly_microusd(
    *,
    user_id: str,
    week_start_date: str,
    cost_microusd: int,
    now: datetime | None = None,
    conn: DbConnection | None = None,
) -> None:
    """Concilia el costo real en microUSD sobre `weekly_quota.microusd_used`."""
    delta = max(0, int(cost_microusd))
    if delta == 0:
        return
    ref = (now or utc_now()).astimezone(UTC)
    now_iso = format_utc_iso(ref)

    def _attempt() -> None:
        own_conn = conn is None
        db = _connect() if own_conn else conn
        assert db is not None
        try:
            if db.dialect == "sqlite" and not getattr(db.raw, "in_transaction", False):
                db.execute("BEGIN IMMEDIATE;")
            db.execute(
                """
                UPDATE weekly_quota
                SET microusd_used = microusd_used + ?,
                    updated_at = ?
                WHERE user_id = ? AND week_start_date = ?;
                """,
                (delta, now_iso, user_id, week_start_date),
            )
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                logger.debug("Rollback failed during quota DB operation", exc_info=True)
            raise
        finally:
            if own_conn:
                db.close()

    _run_with_sqlite_retry(_attempt)


def record_usage_event(
    *,
    user_id: str,
    plan: UserPlan,
    action: str,
    provider: str,
    model: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_microusd: int = 0,
    quota_units: int = 0,
    cache_hit: bool = False,
    degraded: bool = False,
    course_id: str | None = None,
    node_id: str | None = None,
    now: datetime | None = None,
    conn: DbConnection | None = None,
) -> None:
    """Inserta un evento exacto en `usage_events` (compatible SQLite y PostgreSQL)."""
    ref = (now or utc_now()).astimezone(UTC)
    usage_date = usage_date_for(ref)
    created_at = format_utc_iso(ref)

    def _attempt() -> None:
        own_conn = conn is None
        db = _connect() if own_conn else conn
        assert db is not None
        try:
            if db.dialect == "sqlite" and not getattr(db.raw, "in_transaction", False):
                db.execute("BEGIN IMMEDIATE;")
            db.execute(
                """
                INSERT INTO usage_events (
                    user_id, plan, action, course_id, node_id, provider, model,
                    input_tokens, output_tokens, cost_microusd, quota_units,
                    cache_hit, degraded, usage_date, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    user_id,
                    plan,
                    canonical_action_name(action),
                    course_id,
                    node_id,
                    (provider or "none").strip() or "none",
                    (model or "").strip(),
                    max(0, int(input_tokens)),
                    max(0, int(output_tokens)),
                    max(0, int(cost_microusd)),
                    max(0, int(quota_units)),
                    1 if cache_hit else 0,
                    1 if degraded else 0,
                    usage_date,
                    created_at,
                ),
            )
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                logger.debug("Rollback failed during quota DB operation", exc_info=True)
            raise
        finally:
            if own_conn:
                db.close()

    _run_with_sqlite_retry(_attempt)


def _aggregate_recorded_calls(calls: list[RecordedLlmCall]) -> list[RecordedLlmCall]:
    """Agrupa multiples llamadas del mismo (provider, model) en 1 fila limpia manteniendo orden."""
    grouped: dict[tuple[str, str], list[int]] = {}
    order: list[tuple[str, str]] = []
    for call in calls:
        key = (call.provider, call.model)
        if key not in grouped:
            grouped[key] = [0, 0, 0]
            order.append(key)
        grouped[key][0] += call.input_tokens
        grouped[key][1] += call.output_tokens
        grouped[key][2] += call.cost_microusd
    return [
        RecordedLlmCall(
            provider=prov,
            model=mod,
            input_tokens=grouped[(prov, mod)][0],
            output_tokens=grouped[(prov, mod)][1],
            cost_microusd=grouped[(prov, mod)][2],
        )
        for prov, mod in order
    ]


# ---------------- Reservas y QuotaGuard (NoOp local vs Cloud) ----------------


class QuotaReservation:
    """Handle de una reserva atomica con conciliacion real (`record_usage`) y liberacion segura."""

    def __init__(
        self,
        *,
        active: bool,
        user_id: str,
        plan: UserPlan,
        action: str,
        units: int,
        week_start_date: str,
        degraded: bool = False,
        course_id: str | None = None,
        node_id: str | None = None,
        reserved_at: datetime | None = None,
    ) -> None:
        self.active = active
        self.user_id = user_id
        self.plan = plan
        self.action = canonical_action_name(action)
        self.units = max(0, int(units))
        self.week_start_date = week_start_date
        self.degraded = degraded
        self.course_id = course_id
        self.node_id = node_id
        self.reserved_at = reserved_at or utc_now()
        self.ctx = QuotaExecutionContext(degraded=degraded)
        self._noted_provider: str | None = None
        self._noted_model: str = ""
        self._force_refund: bool = False
        self._cache_hit: bool = False
        self._cache_provider: str = "cache"
        self._cache_model: str = ""
        self._finalized: bool = False
        self._token: contextvars.Token[QuotaExecutionContext | None] | None = None

    def note_provider(self, provider: str | None, model: str = "") -> None:
        """Registra proveedor devuelto por el servicio (respaldo si complete_chat fue mockeado)."""
        cleaned = (provider or "").strip().lower()
        if cleaned and cleaned not in _NON_LLM_PROVIDERS:
            self._noted_provider = (provider or "").strip()
            if model:
                self._noted_model = model.strip()

    def mark_refund(self) -> None:
        """Marca explicitamente que la reserva debe liberarse (no hubo consumo IA real)."""
        self._force_refund = True

    def mark_cache_hit(self, *, provider: str = "cache", model: str = "") -> None:
        """Marca un cache hit (0 unidades consumidas; libera la reserva si aplica)."""
        self._cache_hit = True
        self._cache_provider = (provider or "cache").strip() or "cache"
        self._cache_model = (model or "").strip()
        self._force_refund = True

    @contextmanager
    def activate(self) -> Iterator[QuotaReservation]:
        """Activa el ContextVar durante la ejecucion (compatible con asyncio.to_thread y SSE)."""
        if not self.active:
            yield self
            return
        token = _ACTIVE_QUOTA_CTX.set(self.ctx)
        try:
            yield self
        finally:
            _ACTIVE_QUOTA_CTX.reset(token)

    def release(self) -> None:
        """Libera la reserva en `weekly_quota` de forma idempotente (p.ej. error de proveedor LLM)."""
        if self._finalized:
            return
        self._finalized = True
        if not self.active or self.units <= 0:
            return
        refund_weekly_units(
            user_id=self.user_id,
            week_start_date=self.week_start_date,
            units=self.units,
            now=utc_now(),
        )

    def finalize(self) -> None:
        """Concilia tokens/costos reales en `usage_events` + `weekly_quota` o libera si no hubo LLM."""
        if self._finalized:
            return
        self._finalized = True
        if not self.active:
            return

        calls = self.ctx.calls
        now = utc_now()

        if self._cache_hit:
            if self.units > 0:
                refund_weekly_units(
                    user_id=self.user_id,
                    week_start_date=self.week_start_date,
                    units=self.units,
                    now=now,
                )
            record_usage_event(
                user_id=self.user_id,
                plan=self.plan,
                action=self.action,
                provider=self._cache_provider,
                model=self._cache_model,
                quota_units=0,
                cache_hit=True,
                degraded=False,
                course_id=self.course_id,
                node_id=self.node_id,
                now=now,
            )
            return

        if self._force_refund or (not calls and not self._noted_provider):
            if self.units > 0:
                refund_weekly_units(
                    user_id=self.user_id,
                    week_start_date=self.week_start_date,
                    units=self.units,
                    now=now,
                )
            return

        if calls:
            aggregated = _aggregate_recorded_calls(calls)
            total_microusd = 0
            for idx, entry in enumerate(aggregated):
                total_microusd += entry.cost_microusd
                record_usage_event(
                    user_id=self.user_id,
                    plan=self.plan,
                    action=self.action,
                    provider=entry.provider,
                    model=entry.model,
                    input_tokens=entry.input_tokens,
                    output_tokens=entry.output_tokens,
                    cost_microusd=entry.cost_microusd,
                    quota_units=self.units if idx == 0 else 0,
                    cache_hit=False,
                    degraded=self.degraded,
                    course_id=self.course_id,
                    node_id=self.node_id,
                    now=now,
                )
            if total_microusd > 0 and self.week_start_date:
                add_weekly_microusd(
                    user_id=self.user_id,
                    week_start_date=self.week_start_date,
                    cost_microusd=total_microusd,
                    now=now,
                )
            return

        assert self._noted_provider is not None
        record_usage_event(
            user_id=self.user_id,
            plan=self.plan,
            action=self.action,
            provider=self._noted_provider,
            model=self._noted_model,
            input_tokens=0,
            output_tokens=0,
            cost_microusd=0,
            quota_units=self.units,
            cache_hit=False,
            degraded=self.degraded,
            course_id=self.course_id,
            node_id=self.node_id,
            now=now,
        )

    def __enter__(self) -> Self:
        if self.active:
            self._token = _ACTIVE_QUOTA_CTX.set(self.ctx)
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        try:
            if self._token is not None:
                _ACTIVE_QUOTA_CTX.reset(self._token)
                self._token = None
        finally:
            self.finalize()


class QuotaGuard(Protocol):
    """Interfaz inyectable de cuotas consumida por routers y servicios."""

    enabled: bool

    def get_status(self, user: CurrentUser, *, conn: DbConnection | None = None) -> QuotaStatus: ...

    def check_and_reserve(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> QuotaReservation: ...

    def reserve(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> QuotaReservation: ...

    def record_usage(
        self,
        reservation: QuotaReservation,
        *,
        completion: Any | None = None,
        provider: str | None = None,
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_microusd: int = 0,
        cache_hit: bool = False,
    ) -> None: ...

    def release_reservation(self, reservation: QuotaReservation) -> None: ...

    def consume(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> AbstractContextManager[QuotaReservation]: ...

    def track_zero_unit_llm(
        self,
        *,
        user: CurrentUser,
        action: str,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> AbstractContextManager[bool]: ...

    def record_cache_hit(
        self,
        *,
        user: CurrentUser,
        action: str,
        provider: str = "cache",
        model: str = "",
        course_id: str | None = None,
        node_id: str | None = None,
        conn: DbConnection | None = None,
    ) -> None: ...


class NoOpQuotaGuard:
    """Implementacion local (APP_MODE=local): cero cuotas, cero bloqueos, cero escrituras."""

    enabled: bool = False

    def get_status(self, user: CurrentUser, *, conn: DbConnection | None = None) -> QuotaStatus:
        return QuotaStatus(
            unlimited_local=True,
            plan="local",
            remaining_pct=100,
            reset_at=None,
            plan_expires_at=None,
        )

    def check_and_reserve(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> QuotaReservation:
        return QuotaReservation(
            active=False,
            user_id=user.id,
            plan="local",
            action=action,
            units=0,
            week_start_date="",
            degraded=False,
            course_id=course_id,
            node_id=node_id,
        )

    def reserve(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> QuotaReservation:
        return self.check_and_reserve(
            user=user,
            action=action,
            units=units,
            course_id=course_id,
            node_id=node_id,
        )

    def record_usage(
        self,
        reservation: QuotaReservation,
        *,
        completion: Any | None = None,
        provider: str | None = None,
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_microusd: int = 0,
        cache_hit: bool = False,
    ) -> None:
        reservation.finalize()

    def release_reservation(self, reservation: QuotaReservation) -> None:
        reservation.release()

    def consume(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> AbstractContextManager[QuotaReservation]:
        return self.check_and_reserve(
            user=user,
            action=action,
            units=units,
            course_id=course_id,
            node_id=node_id,
        )

    @contextmanager
    def track_zero_unit_llm(
        self,
        *,
        user: CurrentUser,
        action: str,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> Iterator[bool]:
        yield True

    def record_cache_hit(
        self,
        *,
        user: CurrentUser,
        action: str,
        provider: str = "cache",
        model: str = "",
        course_id: str | None = None,
        node_id: str | None = None,
        conn: DbConnection | None = None,
    ) -> None:
        return


class CloudQuotaGuard:
    """Implementacion Cloud (APP_MODE=cloud): cuota semanal + lazy reset lunes + circuit breaker."""

    enabled: bool = True

    def get_status(self, user: CurrentUser, *, conn: DbConnection | None = None) -> QuotaStatus:
        now = utc_now()
        effective_plan = resolve_effective_plan(user, now=now)
        week_start = week_start_date_for(now)
        reset_at_iso = format_tz_iso(next_monday_reset_at(now))
        limit = weekly_limit_for_plan(effective_plan)
        microusd_cap = weekly_microusd_cap_for_plan(effective_plan)
        assert limit is not None

        row = get_weekly_quota_row(
            user.id,
            week_start,
            default_limit=limit,
            default_microusd_cap=microusd_cap,
            conn=conn,
        )
        if limit <= 0 or row.units_used >= limit or (microusd_cap > 0 and row.microusd_used >= microusd_cap):
            remaining_pct = 0
        else:
            remaining_pct = max(0, min(100, round(((limit - row.units_used) / limit) * 100)))

        return QuotaStatus(
            unlimited_local=False,
            plan=effective_plan,
            remaining_pct=remaining_pct,
            reset_at=reset_at_iso,
            plan_expires_at=user.plan_expires_at,
        )

    def check_and_reserve(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> QuotaReservation:
        now = utc_now()
        effective_plan = resolve_effective_plan(user, now=now)
        canon_action = canonical_action_name(action)
        units_cost = get_action_cost(canon_action) if units is None else max(0, int(units))

        degraded = False
        if effective_plan == "free":
            bstate = get_daily_budget_state(now=now)
            if bstate.status == "paused":
                raise ServiceBudgetPausedError(
                    action=canon_action,
                    reset_at=next_daily_reset_at(now),
                    now=now,
                )
            degraded = bstate.status == "degraded"

        _used_after, _limit_after, resolved_week = reserve_weekly_units(
            user_id=user.id,
            plan=effective_plan,
            units=units_cost,
            action=canon_action,
            now=now,
        )
        return QuotaReservation(
            active=True,
            user_id=user.id,
            plan=effective_plan,
            action=canon_action,
            units=units_cost,
            week_start_date=resolved_week,
            degraded=degraded,
            course_id=course_id,
            node_id=node_id,
            reserved_at=now,
        )

    def reserve(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> QuotaReservation:
        return self.check_and_reserve(
            user=user,
            action=action,
            units=units,
            course_id=course_id,
            node_id=node_id,
        )

    def record_usage(
        self,
        reservation: QuotaReservation,
        *,
        completion: Any | None = None,
        provider: str | None = None,
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_microusd: int = 0,
        cache_hit: bool = False,
    ) -> None:
        """Concilia una reserva con los tokens y costo real de AiCompletion (o campos explicitos)."""
        if cache_hit:
            reservation.mark_cache_hit()
            reservation.finalize()
            return
        if completion is not None:
            reservation.ctx.record(
                provider=str(getattr(completion, "provider", "") or provider or "none"),
                model=str(getattr(completion, "model", "") or model or ""),
                input_tokens=int(getattr(completion, "input_tokens", 0) or 0),
                output_tokens=int(getattr(completion, "output_tokens", 0) or 0),
                cost_microusd=int(getattr(completion, "estimated_cost_microusd", 0) or 0),
            )
        elif provider is not None:
            reservation.ctx.record(
                provider=provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_microusd=cost_microusd,
            )
        reservation.finalize()

    def release_reservation(self, reservation: QuotaReservation) -> None:
        """Libera la reserva en `weekly_quota` ante fallo del proveedor LLM."""
        reservation.release()

    def consume(
        self,
        *,
        user: CurrentUser,
        action: str,
        units: int | None = None,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> AbstractContextManager[QuotaReservation]:
        return self.check_and_reserve(
            user=user,
            action=action,
            units=units,
            course_id=course_id,
            node_id=node_id,
        )

    @contextmanager
    def track_zero_unit_llm(
        self,
        *,
        user: CurrentUser,
        action: str,
        course_id: str | None = None,
        node_id: str | None = None,
    ) -> Iterator[bool]:
        """Permite telemetria/circuit-breaker para llamadas secundarias (0 u extra al usuario)."""
        now = utc_now()
        effective_plan = resolve_effective_plan(user, now=now)
        degraded = False
        if effective_plan == "free":
            bstate = get_daily_budget_state(now=now)
            if bstate.status == "paused":
                yield False
                return
            degraded = bstate.status == "degraded"

        res = QuotaReservation(
            active=True,
            user_id=user.id,
            plan=effective_plan,
            action=action,
            units=0,
            week_start_date=week_start_date_for(now),
            degraded=degraded,
            course_id=course_id,
            node_id=node_id,
            reserved_at=now,
        )
        with res:
            yield True

    def record_cache_hit(
        self,
        *,
        user: CurrentUser,
        action: str,
        provider: str = "cache",
        model: str = "",
        course_id: str | None = None,
        node_id: str | None = None,
        conn: DbConnection | None = None,
    ) -> None:
        """Registra un cache hit en usage_events con 0 unidades de cuota y 0 microUSD."""
        now = utc_now()
        effective_plan = resolve_effective_plan(user, now=now)
        record_usage_event(
            user_id=user.id,
            plan=effective_plan,
            action=action,
            provider=(provider or "cache").strip() or "cache",
            model=(model or "").strip(),
            input_tokens=0,
            output_tokens=0,
            cost_microusd=0,
            quota_units=0,
            cache_hit=True,
            degraded=False,
            course_id=course_id,
            node_id=node_id,
            now=now,
            conn=conn,
        )


def get_quota_guard() -> QuotaGuard:
    """Dependencia FastAPI: NoOpQuotaGuard en local, CloudQuotaGuard en cloud."""
    if is_cloud_mode():
        return CloudQuotaGuard()
    return NoOpQuotaGuard()


QuotaGuardDep = Annotated[QuotaGuard, Depends(get_quota_guard)]
