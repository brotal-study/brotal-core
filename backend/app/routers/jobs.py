"""Router de consulta de trabajos asincronos (/api/v1/jobs/{job_id}, Fase 3)."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.cloud.auth import CurrentUserDep
from app.cloud.cache import IngestJobOut, get_ingest_job
from app.db.adapter import DbConnection
from app.db.database import get_conn

router = APIRouter(tags=["jobs"])

DbConn = Annotated[DbConnection, Depends(get_conn)]


@router.get("/jobs/{job_id}", response_model=IngestJobOut)
def get_job_status(
    job_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> IngestJobOut:
    """Devuelve el estado y progreso de un trabajo de ingesta aislado por user_id."""
    job = get_ingest_job(conn, job_id, user_id=current_user.id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    return job
