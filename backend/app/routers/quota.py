"""Router de estado de cuota semanal /api/v1/quota (Fase 2)."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.cloud.auth import CurrentUserDep
from app.cloud.quota import QuotaGuardDep, QuotaStatus
from app.db.adapter import DbConnection
from app.db.database import get_conn

router = APIRouter(tags=["quota"])

DbConn = Annotated[DbConnection, Depends(get_conn)]


@router.get("/quota", response_model=QuotaStatus)
def get_quota_status(
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> QuotaStatus:
    """Devuelve el estado de la cuota semanal del usuario actual (ilimitada en modo local)."""
    return quota_guard.get_status(current_user, conn=conn)
