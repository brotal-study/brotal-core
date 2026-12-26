"""Router de configuracion de proveedores IA /api/v1/settings/providers (v1.0 / cloud guard).

Contrato:
- GET /api/v1/settings/providers: devuelve solo booleanos + proveedor seleccionado + modelo activo (nunca las keys).
- PUT /api/v1/settings/providers:
  - En APP_MODE=local: guarda keys en ~/.brotal/.env con permisos 0600 y actualiza ai_provider.
  - En APP_MODE=cloud: responde 403 Forbidden (nunca escribe .env del servidor ni habilita Ollama).
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.cloud.auth import CurrentUserDep
from app.config import (
    configured_providers,
    is_cloud_mode,
    provider_models,
    write_dotenv_keys,
)
from app.db.adapter import DbConnection
from app.db.database import ensure_user_profile, get_conn
from app.schemas.profile import AiProvider, ProvidersStatus
from app.services.ai_router import resolve_active_model

router = APIRouter(tags=["settings"])

DbConn = Annotated[DbConnection, Depends(get_conn)]


class ProvidersModels(BaseModel):
    groq: str
    gemini: str
    ollama: str
    ollama_url: str


class ProvidersSettingsResponse(BaseModel):
    ai_provider: AiProvider
    active_provider: str
    active_model: str
    providers: ProvidersStatus
    models: ProvidersModels


class ProvidersSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ai_provider: AiProvider | None = None
    groq_api_key: str | None = Field(default=None, max_length=512)
    gemini_api_key: str | None = Field(default=None, max_length=512)
    ollama_url: str | None = Field(default=None, max_length=256)
    groq_model: str | None = Field(default=None, max_length=128)
    gemini_model: str | None = Field(default=None, max_length=128)
    ollama_model: str | None = Field(default=None, max_length=128)


def _build_settings_response(conn: DbConnection, user_id: str) -> ProvidersSettingsResponse:
    ensure_user_profile(conn, user_id)
    row = conn.execute(
        "SELECT ai_provider FROM user_profile WHERE user_id = ?;",
        (user_id,),
    ).fetchone()
    ai_provider: AiProvider = row["ai_provider"] if row else "auto"
    cloud = is_cloud_mode()
    if cloud and ai_provider == "ollama":
        ai_provider = "auto"

    providers_status = configured_providers()
    models_map = provider_models()
    if cloud:
        providers_status["ollama"] = False
        models_map["ollama_url"] = ""

    active_provider, active_model = resolve_active_model(ai_provider)
    if cloud and active_provider == "ollama":
        active_provider, active_model = resolve_active_model("auto")
        if active_provider == "ollama":
            active_provider, active_model = "local_fallback", "offline-deterministic"

    return ProvidersSettingsResponse(
        ai_provider=ai_provider,
        active_provider=active_provider,
        active_model=active_model,
        providers=ProvidersStatus(**providers_status),
        models=ProvidersModels(**models_map),
    )


@router.get("/settings/providers", response_model=ProvidersSettingsResponse)
def get_providers_settings(
    conn: DbConn,
    current_user: CurrentUserDep,
) -> ProvidersSettingsResponse:
    return _build_settings_response(conn, current_user.id)


@router.put("/settings/providers", response_model=ProvidersSettingsResponse)
def put_providers_settings(
    body: ProvidersSettingsUpdate,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> ProvidersSettingsResponse:
    if is_cloud_mode():
        raise HTTPException(
            status_code=403,
            detail="Provider settings and local Ollama cannot be modified in cloud mode.",
        )

    env_updates: dict[str, str | None] = {}
    if "groq_api_key" in body.model_fields_set:
        env_updates["GROQ_API_KEY"] = body.groq_api_key or ""
    if "gemini_api_key" in body.model_fields_set:
        env_updates["GEMINI_API_KEY"] = body.gemini_api_key or ""
    if "ollama_url" in body.model_fields_set:
        env_updates["OLLAMA_URL"] = body.ollama_url or ""
    if "groq_model" in body.model_fields_set and body.groq_model is not None:
        env_updates["GROQ_MODEL"] = body.groq_model
    if "gemini_model" in body.model_fields_set and body.gemini_model is not None:
        env_updates["GEMINI_MODEL"] = body.gemini_model
    if "ollama_model" in body.model_fields_set and body.ollama_model is not None:
        env_updates["OLLAMA_MODEL"] = body.ollama_model

    if env_updates:
        write_dotenv_keys(env_updates)

    if body.ai_provider is not None:
        ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
        conn.execute(
            "UPDATE user_profile SET ai_provider = ? WHERE user_id = ?;",
            (body.ai_provider, current_user.id),
        )
        conn.commit()

    return _build_settings_response(conn, current_user.id)
