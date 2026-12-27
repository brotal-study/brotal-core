"""Router de ramos y packs /api/v1/courses (Issue #3 / multiusuario)."""
from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Annotated, Any, Literal

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.cloud.auth import CurrentUser, CurrentUserDep
from app.cloud.cache import (
    INGEST_PIPELINE_VERSION,
    CloudUploadError,
    compute_ingest_cache_key,
    create_ingest_job,
    get_ai_artifact_cache,
    get_catalog_pack,
    update_ingest_job,
    upsert_catalog_pack,
    validate_cloud_upload_files,
)
from app.cloud.quota import (
    QuotaGuard,
    QuotaGuardDep,
    QuotaReservation,
    estimate_ingest_units,
    resolve_effective_plan,
)
from app.config import get_cloud_max_upload_bytes, is_cloud_mode
from app.db.adapter import DbConnection, DbRowLike
from app.db.chunk_store import ChunkSearchStore
from app.db.database import _connect, ensure_user_profile, get_conn
from app.schemas.career import CourseStatus
from app.schemas.pack import CourseOut, CoursePack, CoursePatch, ManualCourseCreate
from app.services.ingest import (
    ExtractedChunk,
    delete_course_file,
    extract_all_chunks,
    ingest_local_files,
    list_course_files,
    resolve_effective_engine_and_language,
)
from app.services.pack_manager import (
    archive_course,
    ensure_career_installed,
    export_pack,
    install_pack,
    load_fixture_career,
    load_fixture_pack,
    resolve_course_row,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["courses"])

DbConn = Annotated[DbConnection, Depends(get_conn)]


def _row_to_course_out(row: DbRowLike) -> CourseOut:
    meta: dict[str, Any] = {}
    if row["pack_metadata_json"]:
        try:
            parsed = json.loads(row["pack_metadata_json"])
            if isinstance(parsed, dict):
                meta = parsed
        except json.JSONDecodeError:
            meta = {}
    code = row["course_code"] or row["id"]
    return CourseOut(
        id=row["id"],
        career_id=row["career_id"],
        course_code=row["course_code"],
        code=code,
        title=row["title"],
        name=row["title"],
        credits=int(meta.get("credits", 0)),
        category=str(meta.get("category", "inf")),
        engine_type=row["engine_type"],
        status=row["status"],
        source_type=row["source_type"],
        pack_version=row["pack_version"],
        created_year=row["created_year"],
        updated_year=row["updated_year"],
        manual=bool(meta.get("manual", False)),
        updated_at=row["updated_at"],
    )


def _ensure_course_from_career(
    conn: DbConnection,
    course_code: str,
    *,
    user_id: str,
) -> DbRowLike | None:
    row = resolve_course_row(conn, course_code, user_id=user_id)
    if row is not None:
        return row

    prof = conn.execute(
        "SELECT career_id FROM user_profile WHERE user_id = ?;",
        (user_id,),
    ).fetchone()
    career_id = prof["career_id"] if prof and prof["career_id"] else load_fixture_career().id
    manifest = ensure_career_installed(conn, career_id, user_id=user_id)
    if manifest is None:
        manifest = load_fixture_career()

    for sem in manifest.semesters:
        for c in sem.courses:
            if c.code == course_code:
                meta = json.dumps({"credits": c.credits, "category": c.category, "semester": sem.number})
                conn.execute(
                    """
                    INSERT INTO courses (
                        user_id, id, career_id, course_code, title, engine_type, status, source_type, pack_metadata_json
                    )
                    VALUES (?, ?, ?, ?, ?, 'concept_tree', 'pending', 'local', ?);
                    """,
                    (user_id, c.code, manifest.id, c.code, c.name, meta),
                )
                conn.commit()
                return resolve_course_row(conn, c.code, user_id=user_id)
    return None


@router.get("/courses", response_model=list[CourseOut])
def list_courses(
    conn: DbConn,
    current_user: CurrentUserDep,
    status: Annotated[CourseStatus | None, Query()] = None,
) -> list[CourseOut]:
    if status is not None:
        rows = conn.execute(
            "SELECT * FROM courses WHERE user_id = ? AND status = ? ORDER BY updated_at DESC, id ASC;",
            (current_user.id, status),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM courses WHERE user_id = ? ORDER BY updated_at DESC, id ASC;",
            (current_user.id,),
        ).fetchall()
    return [_row_to_course_out(r) for r in rows]


@router.post("/courses/manual", response_model=CourseOut, status_code=201)
def create_manual_course(
    body: ManualCourseCreate,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> CourseOut:
    course_id = (body.id.strip() if body.id else "") or f"manual-{uuid.uuid4().hex[:8]}"
    code = body.code.strip() or "LIBRE"
    name = body.name.strip()
    meta = json.dumps(
        {"manual": True, "credits": body.credits, "category": body.category},
        ensure_ascii=False,
    )
    conn.execute(
        """
        INSERT INTO courses (
            user_id, id, career_id, course_code, title, engine_type, status, source_type, pack_metadata_json
        )
        VALUES (?, ?, NULL, ?, ?, 'concept_tree', 'pending', 'local', ?);
        """,
        (current_user.id, course_id, code, name, meta),
    )
    conn.commit()
    row = resolve_course_row(conn, course_id, user_id=current_user.id)
    assert row is not None
    return _row_to_course_out(row)


@router.post("/courses/install-pack")
def post_install_pack(
    payload: Annotated[dict[str, Any], Body()],
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> dict[str, Any]:
    cloud_mode = is_cloud_mode()
    catalog_hit = False
    pack_dict: dict[str, Any] | None = None

    if "schema_version" in payload or "nodes" in payload or "course_code" in payload:
        pack_dict = payload
    elif isinstance(payload.get("pack"), dict):
        pack_dict = payload["pack"]
    elif isinstance(payload.get("pack_id"), str):
        pack_id = payload["pack_id"]
        if cloud_mode:
            cached_pack = get_catalog_pack(conn, pack_id)
            if cached_pack is not None:
                pack_dict = cached_pack
                catalog_hit = True
        if pack_dict is None:
            demo = load_fixture_pack()
            if pack_id in (demo.id, demo.course_code):
                pack_dict = demo.model_dump()
            else:
                raise HTTPException(status_code=404, detail=f"Pack '{pack_id}' not found")
    elif isinstance(payload.get("url") or payload.get("pack_url"), str):
        url = str(payload.get("url") or payload.get("pack_url"))
        demo = load_fixture_pack()
        if demo.id in url or url.startswith("fixtures/"):
            pack_dict = demo.model_dump()
        else:
            try:
                resp = httpx.get(url, timeout=10.0)
                resp.raise_for_status()
                pack_dict = resp.json()
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Could not fetch pack URL: {exc}") from exc
    else:
        pack_dict = payload

    if cloud_mode:
        try:
            validated_pack = CoursePack.model_validate(pack_dict)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc

        if not catalog_hit:
            _cat_course_id, already_cached = upsert_catalog_pack(conn, validated_pack, curated=True)
            if already_cached:
                catalog_hit = True
                served_from_catalog = get_catalog_pack(conn, validated_pack.id)
                if served_from_catalog is not None:
                    pack_dict = served_from_catalog

    try:
        course_id = install_pack(conn, pack_dict, user_id=current_user.id)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    if cloud_mode and catalog_hit:
        conn.commit()
        quota_guard.record_cache_hit(
            user=current_user,
            action="install_pack",
            provider="catalog_cache",
            course_id=course_id,
        )

    row = resolve_course_row(conn, course_id, user_id=current_user.id)
    assert row is not None
    return {
        "course_id": row["id"],
        "id": row["id"],
        "pack_id": row["id"],
        "course_code": row["course_code"],
        "title": row["title"],
        "status": row["status"],
        "version": row["pack_version"],
        "cache_hit": catalog_hit,
    }


async def _read_upload_files_with_limit(
    files: list[UploadFile],
    *,
    max_total_bytes: int | None,
    plan_label: str,
    max_pages: int,
) -> list[tuple[str, bytes]]:
    file_tuples: list[tuple[str, bytes]] = []
    total_read = 0
    chunk_size = 256 * 1024
    for up in files:
        fname = up.filename or "apunte.txt"
        if max_total_bytes is None:
            raw = await up.read()
            file_tuples.append((fname, raw))
            continue

        buf = bytearray()
        while True:
            chunk = await up.read(chunk_size)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > max_total_bytes:
                max_mb = max_total_bytes / (1024 * 1024)
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"El tamano de la subida supera el limite maximo del plan {plan_label} "
                        f"({max_mb:.0f} MB / {max_pages} paginas)."
                    ),
                )
            buf.extend(chunk)
        file_tuples.append((fname, bytes(buf)))
    return file_tuples


def _execute_cloud_ingest_job(
    *,
    job_id: str,
    user: CurrentUser,
    quota_guard: QuotaGuard,
    reservation: QuotaReservation | None,
    course_code: str,
    title: str,
    career_id: str | None,
    world_metaphor: str | None,
    file_tuples: list[tuple[str, bytes]],
    preextracted: tuple[list[ExtractedChunk], list[dict[str, Any]], list[dict[str, str]]],
    preferred_provider: str,
    mode: Literal["append", "replace"],
    explanation_style: str,
    question_style: str,
    engine_type: Literal["auto", "concept_tree", "code_lab", "language_studio", "math_lab"],
) -> None:
    """Ejecuta una ingesta BYOF en segundo plano actualizando ingest_jobs y conciliando cuota/cache."""
    job_conn = _connect()
    try:
        update_ingest_job(
            job_conn,
            job_id,
            status="running",
            progress_pct=10,
            stage_label="Iniciando procesamiento de apuntes...",
        )

        def _on_progress(pct: int, label: str) -> None:
            update_ingest_job(
                job_conn,
                job_id,
                status="running",
                progress_pct=min(95, max(10, pct)),
                stage_label=label,
            )

        if reservation is not None:
            try:
                with reservation:
                    result = ingest_local_files(
                        job_conn,
                        course_code=course_code,
                        title=title,
                        career_id=career_id,
                        world_metaphor=world_metaphor,
                        files=file_tuples,
                        preferred_provider=preferred_provider,
                        mode=mode,
                        explanation_style=explanation_style,
                        question_style=question_style,
                        engine_type=engine_type,
                        user_id=user.id,
                        use_artifact_cache=True,
                        progress_cb=_on_progress,
                        preextracted=preextracted,
                    )
                    job_conn.commit()
                    if result.get("course_id"):
                        reservation.course_id = str(result["course_id"])
                    if result.get("cache_hit"):
                        reservation.mark_cache_hit(
                            provider="artifact_cache",
                            model=str(result.get("cache_model") or ""),
                        )
                    else:
                        reservation.note_provider(str(result.get("provider") or ""))
            except Exception:
                reservation.release()
                raise
        else:
            result = ingest_local_files(
                job_conn,
                course_code=course_code,
                title=title,
                career_id=career_id,
                world_metaphor=world_metaphor,
                files=file_tuples,
                preferred_provider=preferred_provider,
                mode=mode,
                explanation_style=explanation_style,
                question_style=question_style,
                engine_type=engine_type,
                user_id=user.id,
                use_artifact_cache=True,
                progress_cb=_on_progress,
                preextracted=preextracted,
            )
            job_conn.commit()
            if result.get("cache_hit"):
                quota_guard.record_cache_hit(
                    user=user,
                    action="ingest",
                    provider="artifact_cache",
                    model=str(result.get("cache_model") or ""),
                    course_id=str(result.get("course_id") or course_code),
                )

        update_ingest_job(
            job_conn,
            job_id,
            status="completed",
            course_id=str(result.get("course_id") or "") or None,
            progress_pct=100,
            stage_label="Ingesta completada",
            result=result,
        )
    except Exception as exc:
        logger.exception("Error ejecutando ingest job %s para usuario %s", job_id, user.id)
        try:
            job_conn.rollback()
        except Exception:
            logger.debug("Rollback fallo tras error en ingest job %s", job_id, exc_info=True)
        try:
            update_ingest_job(
                job_conn,
                job_id,
                status="failed",
                stage_label="Error en el procesamiento",
                error_message=str(exc),
            )
        except Exception:
            logger.exception("No se pudo marcar failed el ingest job %s", job_id)
    finally:
        job_conn.close()


@router.post("/courses/ingest-local", response_model=None)
async def post_ingest_local(
    background_tasks: BackgroundTasks,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
    course_code: Annotated[str, Form()],
    title: Annotated[str, Form()],
    files: Annotated[list[UploadFile], File()],
    career_id: Annotated[str | None, Form()] = None,
    world_metaphor: Annotated[str | None, Form()] = None,
    mode: Annotated[Literal["append", "replace"], Form()] = "replace",
    engine_type: Annotated[
        Literal["auto", "concept_tree", "code_lab", "language_studio", "math_lab"],
        Form(),
    ] = "auto",
) -> dict[str, Any] | JSONResponse:
    if not files:
        raise HTTPException(status_code=400, detail="Debes adjuntar al menos un archivo.")

    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    prof = conn.execute(
        "SELECT ai_provider, career_id, explanation_style, question_style FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    ai_provider = prof["ai_provider"] if prof else "auto"
    effective_career_id = career_id if career_id is not None else (prof["career_id"] if prof else None)
    prof_keys = set(prof.keys()) if prof else set()
    explanation_style = prof["explanation_style"] if "explanation_style" in prof_keys else "narrative"
    question_style = prof["question_style"] if "question_style" in prof_keys else "direct"

    if is_cloud_mode():
        from app.config import get_cloud_max_pages

        effective_plan = resolve_effective_plan(current_user)
        max_bytes = get_cloud_max_upload_bytes(effective_plan)
        max_pages = get_cloud_max_pages(effective_plan)
        plan_label = "Plus" if effective_plan == "plus" else "Free"
        file_tuples = await _read_upload_files_with_limit(
            files,
            max_total_bytes=max_bytes,
            plan_label=plan_label,
            max_pages=max_pages,
        )
        try:
            validate_cloud_upload_files(file_tuples, plan=effective_plan)
        except CloudUploadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        try:
            preextracted = extract_all_chunks(file_tuples)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        all_chunks = preextracted[0]
        clean_code = course_code.strip().upper() or "LOCAL101"
        clean_title = title.strip() or clean_code
        slug = re.sub(r"[^a-z0-9]+", "-", clean_code.lower()).strip("-") or "course"
        planned_course_id = f"local-{slug}"

        existing_row = resolve_course_row(conn, clean_code, user_id=current_user.id) or resolve_course_row(
            conn, planned_course_id, user_id=current_user.id
        )
        has_existing_nodes = False
        if existing_row is not None:
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM course_nodes WHERE user_id = ? AND course_id = ?;",
                (current_user.id, existing_row["id"]),
            ).fetchone()
            has_existing_nodes = bool(cnt_row is not None and int(cnt_row["cnt"]) > 0)
            planned_course_id = str(existing_row["id"])

        pre_cached = None
        if not (mode == "append" and has_existing_nodes):
            eff_engine, eff_lang = resolve_effective_engine_and_language(
                clean_code,
                clean_title,
                all_chunks,
                engine_type=engine_type,
            )
            cache_key = compute_ingest_cache_key(
                all_chunks,
                engine_type=eff_engine,
                dominant_language=eff_lang,
                pipeline_version=INGEST_PIPELINE_VERSION,
            )
            pre_cached = get_ai_artifact_cache(
                conn,
                cache_key,
                artifact_type="ingest_tree",
                increment_hit=False,
            )

        # Liberar cualquier transaccion implicita antes de reservar cuota
        conn.commit()
        reservation: QuotaReservation | None = None
        if pre_cached is None:
            est_units = estimate_ingest_units(file_tuples, mode=mode)
            reservation = quota_guard.check_and_reserve(
                user=current_user,
                action="ingest",
                units=est_units,
                course_id=clean_code,
            )

        job = create_ingest_job(
            conn,
            user_id=current_user.id,
            course_id=planned_course_id,
            stage_label="En cola para procesamiento...",
            progress_pct=5,
        )
        background_tasks.add_task(
            _execute_cloud_ingest_job,
            job_id=job.job_id,
            user=current_user,
            quota_guard=quota_guard,
            reservation=reservation,
            course_code=course_code,
            title=title,
            career_id=effective_career_id,
            world_metaphor=world_metaphor,
            file_tuples=file_tuples,
            preextracted=preextracted,
            preferred_provider=ai_provider,
            mode=mode,
            explanation_style=explanation_style,
            question_style=question_style,
            engine_type=engine_type,
        )
        return JSONResponse(
            status_code=202,
            content={
                "job_id": job.job_id,
                "id": job.job_id,
                "status": job.status,
                "course_id": job.course_id,
                "progress_pct": job.progress_pct,
                "stage_label": job.stage_label,
                "poll_url": f"/api/v1/jobs/{job.job_id}",
            },
        )

    file_tuples = await _read_upload_files_with_limit(
        files,
        max_total_bytes=None,
        plan_label="Local",
        max_pages=0,
    )

    # Liberar cualquier transaccion implicita (ensure_user_profile) antes de reservar cuota
    conn.commit()
    est_units = estimate_ingest_units(file_tuples, mode=mode)
    with quota_guard.consume(
        user=current_user,
        action="ingest",
        units=est_units,
        course_id=course_code,
    ) as reservation:
        try:
            result = ingest_local_files(
                conn,
                course_code=course_code,
                title=title,
                career_id=effective_career_id,
                world_metaphor=world_metaphor,
                files=file_tuples,
                preferred_provider=ai_provider,
                mode=mode,
                explanation_style=explanation_style,
                question_style=question_style,
                engine_type=engine_type,
                user_id=current_user.id,
            )
            conn.commit()
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
        reservation.note_provider(str(result.get("provider") or ""))
        if result.get("course_id"):
            reservation.course_id = str(result["course_id"])
    return result


@router.patch("/courses/{course_id}", response_model=CourseOut)
def patch_course(
    course_id: str,
    patch: CoursePatch,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> CourseOut:
    row = _ensure_course_from_career(conn, course_id, user_id=current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_id = str(row["id"])
    if patch.status == "archived":
        archive_course(conn, real_id, user_id=current_user.id)
    elif patch.status is not None:
        conn.execute(
            "UPDATE courses SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND id = ?;",
            (patch.status, current_user.id, real_id),
        )
        conn.commit()

    if patch.title is not None:
        conn.execute(
            "UPDATE courses SET title = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND id = ?;",
            (patch.title.strip(), current_user.id, real_id),
        )
        conn.commit()

    updated = resolve_course_row(conn, real_id, user_id=current_user.id)
    assert updated is not None
    return _row_to_course_out(updated)


@router.delete("/courses/{course_id}")
def delete_course(
    course_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> dict[str, str]:
    import shutil

    from app.config import tts_cache_dir

    row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")
    real_id = str(row["id"])
    # Limpiar chunks, intentos y cache TTS local asociados al ramo del usuario
    chunk_keys = [real_id, course_id]
    if row["course_code"]:
        chunk_keys.append(str(row["course_code"]))
    ChunkSearchStore(conn).delete_course_chunks(user_id=current_user.id, course_keys=chunk_keys)
    conn.execute(
        "DELETE FROM evaluation_attempts WHERE user_id = ? AND course_id = ?;",
        (current_user.id, real_id),
    )
    conn.execute(
        "DELETE FROM courses WHERE user_id = ? AND id = ?;",
        (current_user.id, real_id),
    )
    conn.commit()
    if current_user.id == "local":
        cache_path = tts_cache_dir() / real_id
        if cache_path.exists():
            shutil.rmtree(cache_path, ignore_errors=True)
    return {"deleted": real_id}


@router.get("/courses/{course_id}/export")
def get_export_pack(
    course_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> dict[str, Any]:
    try:
        return export_pack(conn, course_id, user_id=current_user.id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/courses/{course_id}/files")
def get_course_files(
    course_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> dict[str, Any]:
    return list_course_files(conn, course_id, user_id=current_user.id)


@router.delete("/courses/{course_id}/files/{filename}")
def remove_course_file(
    course_id: str,
    filename: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> dict[str, Any]:
    res = delete_course_file(conn, course_id, filename, user_id=current_user.id)
    if res["deleted_chunks"] == 0:
        raise HTTPException(status_code=404, detail=f"File '{filename}' not found in course '{course_id}'")
    return res
