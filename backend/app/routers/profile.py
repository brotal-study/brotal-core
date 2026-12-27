"""Router de perfil /api/v1/profile (Issue #2 / multiusuario)."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException

from app.cloud.auth import CurrentUserDep
from app.config import configured_providers, is_cloud_mode
from app.db.adapter import DbConnection, DbRowLike
from app.db.database import ensure_user_profile, get_conn
from app.schemas.profile import Profile, ProfilePatch, ProvidersStatus

router = APIRouter(tags=["profile"])

DbConn = Annotated[DbConnection, Depends(get_conn)]


def _providers_for_mode() -> ProvidersStatus:
    status = configured_providers()
    if is_cloud_mode():
        status["ollama"] = False
    return ProvidersStatus(**status)


def _row_to_profile(row: DbRowLike) -> Profile:
    row_keys = set(row.keys())
    return Profile(
        id=int(row["id"]) if "id" in row_keys else 1,
        user_id=str(row["user_id"]) if "user_id" in row_keys else "local",
        display_name=row["display_name"],
        career_id=row["career_id"],
        curriculum_mode=row["curriculum_mode"],
        cooldown_mode=row["cooldown_mode"],
        theme=row["theme"],
        ai_provider=row["ai_provider"],
        explanation_style=row["explanation_style"] if "explanation_style" in row_keys else "narrative",
        question_style=row["question_style"] if "question_style" in row_keys else "direct",
        created_at=row["created_at"],
        providers=_providers_for_mode(),
    )


@router.get("/profile", response_model=Profile)
def get_profile(conn: DbConn, current_user: CurrentUserDep) -> Profile:
    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    row = conn.execute(
        "SELECT * FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    assert row is not None
    return _row_to_profile(row)


@router.patch("/profile", response_model=Profile)
def patch_profile(
    patch: ProfilePatch,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> Profile:
    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    updates: dict[str, Any] = {}
    for field in patch.model_fields_set:
        val = getattr(patch, field)
        if field != "career_id" and val is None:
            raise HTTPException(status_code=422, detail=f"Field '{field}' cannot be null")
        if field == "display_name" and isinstance(val, str):
            val = val.strip()
            if not val:
                raise HTTPException(status_code=422, detail="display_name cannot be empty")
        if field == "ai_provider" and val == "ollama" and is_cloud_mode():
            raise HTTPException(
                status_code=403,
                detail="Ollama is disabled in cloud mode.",
            )
        updates[field] = val

    if updates:
        cols = ", ".join(f"{col} = ?" for col in updates)
        params = [*updates.values(), current_user.id]
        conn.execute(f"UPDATE user_profile SET {cols} WHERE user_id = ?;", params)
        if "display_name" in updates:
            conn.execute(
                "UPDATE users SET display_name = ? WHERE id = ?;",
                (updates["display_name"], current_user.id),
            )
        conn.commit()

    row = conn.execute(
        "SELECT * FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    assert row is not None
    return _row_to_profile(row)
