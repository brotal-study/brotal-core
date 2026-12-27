"""Router de informacion de sistema, capacidades y actualizaciones (/api/system/version, /api/v1/capabilities)."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.config import get_app_mode, get_app_version
from app.services.version_check import check_for_updates

router = APIRouter(prefix="/system", tags=["system"])
capabilities_router = APIRouter(tags=["system"])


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


class CapabilitiesResponse(BaseModel):
    mode: Literal["local", "cloud"]
    auth_required: bool
    byok_enabled: bool
    ollama_enabled: bool
    updater_enabled: bool
    quota_enabled: bool
    version: str


@router.get("/version", response_model=SystemVersionResponse)
async def get_system_version() -> SystemVersionResponse:
    """Devuelve la version local instalada y si existe una release mas nueva en GitHub."""
    data = await check_for_updates()
    return SystemVersionResponse(**data)


@capabilities_router.get("/capabilities", response_model=CapabilitiesResponse)
def get_capabilities() -> CapabilitiesResponse:
    """Expone las capacidades habilitadas segun el modo de ejecucion (local vs cloud)."""
    mode = get_app_mode()
    cloud = mode == "cloud"
    return CapabilitiesResponse(
        mode=mode,
        auth_required=cloud,
        byok_enabled=not cloud,
        ollama_enabled=not cloud,
        updater_enabled=not cloud,
        quota_enabled=cloud,
        version=get_app_version(),
    )
