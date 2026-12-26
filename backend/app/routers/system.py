"""Router de informacion de sistema y actualizaciones (/api/system/version)."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.services.version_check import check_for_updates

router = APIRouter(prefix="/system", tags=["system"])


class SystemVersionResponse(BaseModel):
    current_version: str
    latest_version: str | None = None
    update_available: bool = False
    release_url: str
    release_name: str | None = None
    published_at: str | None = None
    checked_at: str | None = None
    cached: bool = False
    install_method: Literal["git", "zip"]
    platform: Literal["windows", "macos", "linux"]


@router.get("/version", response_model=SystemVersionResponse)
async def get_system_version() -> SystemVersionResponse:
    """Devuelve la version local instalada y si existe una release mas nueva en GitHub."""
    data = await check_for_updates()
    return SystemVersionResponse(**data)
