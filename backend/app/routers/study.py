"""Router de estudio, evaluacion socratica, regeneracion de historia y TTS (v1.0)."""
from __future__ import annotations

import asyncio
import io
import json
import wave
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from app.cloud.auth import CurrentUserDep
from app.cloud.cache import (
    catalog_node_matches_story,
    get_catalog_artifact,
    put_catalog_artifact,
)
from app.cloud.quota import QuotaGuardDep, QuotaReservation
from app.config import (
    get_cloud_max_stt_bytes,
    get_cloud_max_stt_seconds,
    is_cloud_mode,
    provider_models,
)
from app.db.adapter import DbConnection, DbRowLike
from app.db.database import _connect, ensure_user_profile, get_conn
from app.schemas.pack import EvalPrompt, PackNode
from app.schemas.study import (
    CourseTreeResponse,
    DayCheckEvalRequest,
    DayCheckEvalResponse,
    DayCheckQuestion,
    DayCheckRequest,
    DayCheckResponse,
    DayCheckWeakNode,
    EvaluateRequest,
    EvaluateResponse,
    ExamRouteRequest,
    ExamRouteResponse,
    LanguageChatRequest,
    LanguageChatResponse,
    NodeCinemaReelResponse,
    NodeProgress,
    NodeStoryboardResponse,
    PhraseTtsRequest,
    PointFeedback,
    PromptReviewItem,
    RegenerateQuestionsResponse,
    RegenerateStoryResponse,
    normalize_answers,
)
from app.services.ai_router import (
    LANGUAGE_INTERACTIVE_CHALLENGE_TYPES,
    MATH_CHALLENGE_TYPES,
    AiProviderError,
    build_prompt_reviews_and_routing,
    dedupe_eval_prompts_by_id_readonly,
    evaluate_day_check_with_ai,
    evaluate_language_fallback_deterministic,
    evaluate_math_fallback_deterministic,
    evaluate_prompts_deterministic,
    evaluate_with_ai,
    generate_cinema_reel_with_ai,
    generate_code_storyboard_with_ai,
    generate_day_check_with_ai,
    generate_exam_route_with_ai,
    is_evaluation_deterministic,
    regenerate_questions_with_ai,
    regenerate_story_with_ai,
    run_language_practice_chat_with_ai,
    transcribe_audio_with_groq,
)
from app.services.evaluator import (
    PASS_SCORE,
    apply_evaluation,
    evaluate_rubric,
    score_from_feedback,
)
from app.services.pack_manager import resolve_course_row
from app.services.tts import (
    TtsSynthesisError,
    cinema_act_audio_path,
    clear_node_tts_cache,
    get_cinema_act_audio_bytes,
    get_node_tts_timings_data,
    has_cinema_act_audio,
    synthesize_cinema_act_audios,
    synthesize_node_tts_media,
    synthesize_phrase_tts_media,
)

router = APIRouter(tags=["study"])

DbConn = Annotated[DbConnection, Depends(get_conn)]


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    cleaned = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _format_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _read_eval_prompts(raw_json: str | None) -> list[dict[str, Any]]:
    """Lee eval_prompts_json de SQLite deduplicando ids colisionados (filas legacy) sin escribir en DB."""
    try:
        parsed = json.loads(raw_json or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return dedupe_eval_prompts_by_id_readonly(parsed)


def _extract_world_metaphor(course_row: DbRowLike) -> str | None:
    if course_row["pack_metadata_json"]:
        try:
            meta = json.loads(course_row["pack_metadata_json"])
            if isinstance(meta, dict):
                return meta.get("world_metaphor")
        except json.JSONDecodeError:
            return None
    return None


@router.get("/courses/{course_id}/tree", response_model=CourseTreeResponse)
def get_course_tree(
    course_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> CourseTreeResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_id = str(course_row["id"])
    node_rows = conn.execute(
        """
        SELECT * FROM course_nodes
        WHERE user_id = ? AND course_id = ?
        ORDER BY position ASC, id ASC;
        """,
        (current_user.id, real_id),
    ).fetchall()
    if not node_rows:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' has no skill tree installed")

    prog_rows = conn.execute(
        "SELECT * FROM node_progress WHERE user_id = ? AND course_id = ?;",
        (current_user.id, real_id),
    ).fetchall()
    prog_by_id = {r["node_id"]: r for r in prog_rows}

    world_metaphor = _extract_world_metaphor(course_row)

    nodes: list[PackNode] = []
    progress: dict[str, NodeProgress] = {}

    for r in node_rows:
        nid = r["id"]
        storyboard_ref = None
        if r["storyboard_json"]:
            try:
                storyboard_ref = json.loads(r["storyboard_json"])
            except json.JSONDecodeError:
                storyboard_ref = None

        nodes.append(
            PackNode(
                id=nid,
                parent_ids=json.loads(r["parent_ids_json"] or "[]"),
                branch=r["branch"],
                block=r["block_label"] or "",
                title=r["title"],
                summary=r["summary"] or "",
                story_script=r["story_script"] or "",
                eval_prompts=_read_eval_prompts(r["eval_prompts_json"]),
                storyboard_ref=storyboard_ref,
            )
        )

        pr = prog_by_id.get(nid)
        if pr is not None:
            pr_keys = set(pr.keys())
            progress[nid] = NodeProgress(
                node_id=nid,
                mastery_level=pr["mastery_level"],
                next_review_at=pr["next_review_at"],
                training_reps=pr["training_reps"],
                best_score=pr["best_score"],
                last_score=pr["last_score"],
                last_practiced_at=pr["last_practiced_at"],
                consecutive_fails=int(pr["consecutive_fails"]) if "consecutive_fails" in pr_keys else 0,
            )
        else:
            progress[nid] = NodeProgress(node_id=nid)

    return CourseTreeResponse(
        course_id=real_id,
        course_code=course_row["course_code"] or real_id,
        title=course_row["title"],
        engine_type=course_row["engine_type"] or "concept_tree",
        world_metaphor=world_metaphor,
        nodes=nodes,
        progress=progress,
    )


def _build_evaluation_story_context(
    conn: DbConnection,
    course_id: str,
    node_row: DbRowLike,
    *,
    user_id: str = "local",
) -> str:
    """Devuelve el story_script permitido para evaluar/regenerar; en practice adjunta los parent_ids."""
    base_story = str(node_row["story_script"] or "").strip()
    branch = str(node_row["branch"] or "theory").strip().lower()
    if branch != "practice":
        return base_story

    try:
        raw_parents = json.loads(node_row["parent_ids_json"] or "[]")
    except json.JSONDecodeError:
        raw_parents = []
    parent_ids = [str(p).strip() for p in raw_parents if str(p).strip()]
    if not parent_ids:
        return base_story

    placeholders = ",".join("?" for _ in parent_ids)
    parent_rows = conn.execute(
        f"SELECT id, title, story_script FROM course_nodes WHERE user_id = ? AND course_id = ? AND id IN ({placeholders});",
        (user_id, course_id, *parent_ids),
    ).fetchall()
    by_id = {str(r["id"]): r for r in parent_rows}

    parent_sections: list[str] = []
    for pid in parent_ids:
        prow = by_id.get(pid)
        if prow is None:
            continue
        p_story = str(prow["story_script"] or "").strip()
        if not p_story:
            continue
        p_title = str(prow["title"] or pid).strip()
        parent_sections.append(f"[Nodo base: {p_title} ({pid})]\n{p_story}")

    if not parent_sections:
        return base_story

    joined_parents = "\n\n".join(parent_sections)
    if base_story:
        return f"{base_story}\n\n--- Contexto permitido de nodos base (parent_ids) ---\n{joined_parents}"
    return f"--- Contexto permitido de nodos base (parent_ids) ---\n{joined_parents}"


@router.post("/study/{course_id}/{node_id}/evaluate", response_model=EvaluateResponse)
def post_evaluate_node(
    course_id: str,
    node_id: str,
    req: EvaluateRequest,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> EvaluateResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_row = conn.execute(
        "SELECT * FROM course_nodes WHERE user_id = ? AND course_id = ? AND id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    if node_row is None:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found in course '{course_id}'")

    eval_prompts: list[dict[str, Any]] = _read_eval_prompts(node_row["eval_prompts_json"])
    ordered_answers, answers_by_prompt = normalize_answers(req.answers, eval_prompts)

    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    prof_row = conn.execute(
        "SELECT cooldown_mode, ai_provider FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    cooldown_mode = req.cooldown_mode or (prof_row["cooldown_mode"] if prof_row else "semester")
    ai_provider = prof_row["ai_provider"] if prof_row else "auto"
    if req.cooldown_mode and prof_row and prof_row["cooldown_mode"] != req.cooldown_mode:
        conn.execute(
            "UPDATE user_profile SET cooldown_mode = ? WHERE user_id = ?;",
            (req.cooldown_mode, current_user.id),
        )

    imprecisions: list[str] = []
    re_explanation: str | None = None
    evaluated_by = "local_fallback"
    prompt_reviews_raw: list[dict[str, Any]] = []
    routing_suggestion: str | None = None

    eval_story_context = _build_evaluation_story_context(
        conn, real_course_id, node_row, user_id=current_user.id
    )
    used_deterministic_bypass = False

    # Si no se inyectaron covered_points ni score explicito, evaluar con bypass determinista (Cloud) o ai_router
    if req.covered_points is None and req.score is None:
        if quota_guard.enabled and is_evaluation_deterministic(eval_prompts):
            det_res = evaluate_prompts_deterministic(
                node_title=node_row["title"],
                eval_prompts=eval_prompts,
                answers_by_prompt=answers_by_prompt,
            )
            raw_feedback = evaluate_rubric(eval_prompts, answers_by_prompt, det_res["covered_points"])
            computed_score = float(det_res["score"])
            imprecisions = list(det_res.get("imprecisions") or [])
            re_explanation = det_res.get("re_explanation")
            evaluated_by = "deterministic"
            prompt_reviews_raw = list(det_res.get("prompt_reviews") or [])
            routing_suggestion = det_res.get("routing_suggestion")
            used_deterministic_bypass = True
        else:
            # Liberar cualquier transaccion implicita (ensure_user_profile / cooldown_mode) antes de reservar cuota
            conn.commit()
            with quota_guard.consume(
                user=current_user,
                action="evaluate_llm",
                course_id=real_course_id,
                node_id=node_id,
            ) as reservation:
                try:
                    ai_res = evaluate_with_ai(
                        node_title=node_row["title"],
                        story_script=eval_story_context,
                        eval_prompts=eval_prompts,
                        answers_by_prompt=answers_by_prompt,
                        preferred_provider=ai_provider,
                        engine_type=course_row["engine_type"] or "concept_tree",
                    )
                    raw_feedback = evaluate_rubric(eval_prompts, answers_by_prompt, ai_res["covered_points"])
                    computed_score = float(ai_res["score"])
                    imprecisions = list(ai_res.get("imprecisions") or [])
                    re_explanation = ai_res.get("re_explanation")
                    evaluated_by = str(ai_res.get("provider") or "ai")
                    prompt_reviews_raw = list(ai_res.get("prompt_reviews") or [])
                    routing_suggestion = ai_res.get("routing_suggestion")
                    reservation.note_provider(evaluated_by, str(ai_res.get("model") or ""))
                except (AiProviderError, ValueError, KeyError):
                    is_lang_fallback = (course_row["engine_type"] or "") == "language_studio" or any(
                        str(q.get("challenge_type") or "").strip().lower() in LANGUAGE_INTERACTIVE_CHALLENGE_TYPES
                        for q in eval_prompts
                    )
                    is_math_fallback = not is_lang_fallback and (
                        (course_row["engine_type"] or "") == "math_lab"
                        or any(
                            str(q.get("challenge_type") or "").strip().lower() in MATH_CHALLENGE_TYPES
                            for q in eval_prompts
                        )
                    )
                    if is_lang_fallback:
                        fb_res = evaluate_language_fallback_deterministic(
                            node_title=node_row["title"],
                            eval_prompts=eval_prompts,
                            answers_by_prompt=answers_by_prompt,
                        )
                        raw_feedback = evaluate_rubric(eval_prompts, answers_by_prompt, fb_res["covered_points"])
                        computed_score = float(fb_res["score"])
                        imprecisions = list(fb_res.get("imprecisions") or [])
                        re_explanation = fb_res.get("re_explanation")
                        evaluated_by = "local_fallback"
                        prompt_reviews_raw = list(fb_res.get("prompt_reviews") or [])
                        routing_suggestion = fb_res.get("routing_suggestion")
                    elif is_math_fallback:
                        fb_res = evaluate_math_fallback_deterministic(
                            node_title=node_row["title"],
                            eval_prompts=eval_prompts,
                            answers_by_prompt=answers_by_prompt,
                        )
                        raw_feedback = evaluate_rubric(eval_prompts, answers_by_prompt, fb_res["covered_points"])
                        computed_score = float(fb_res["score"])
                        imprecisions = list(fb_res.get("imprecisions") or [])
                        re_explanation = fb_res.get("re_explanation")
                        evaluated_by = "local_fallback"
                        prompt_reviews_raw = list(fb_res.get("prompt_reviews") or [])
                        routing_suggestion = fb_res.get("routing_suggestion")
                    else:
                        raw_feedback = evaluate_rubric(eval_prompts, answers_by_prompt, None)
                        computed_score = score_from_feedback(raw_feedback)
                        evaluated_by = "local_fallback"
                        if computed_score < PASS_SCORE:
                            missed_pts = [f["point"] for f in raw_feedback if not f["covered"]]
                            if missed_pts:
                                re_explanation = (
                                    "Repasemos lo que falto en tu respuesta: "
                                    + "; ademas, ".join(missed_pts[:3])
                                    + "."
                                )
    else:
        raw_feedback = evaluate_rubric(eval_prompts, answers_by_prompt, req.covered_points)
        if req.score is not None:
            computed_score = float(req.score)
            if req.covered_points is None:
                for item in raw_feedback:
                    item["covered"] = computed_score >= PASS_SCORE
        else:
            computed_score = score_from_feedback(raw_feedback)
        if computed_score < PASS_SCORE:
            missed_pts = [f["point"] for f in raw_feedback if not f["covered"]]
            if missed_pts:
                re_explanation = (
                    "Repasemos lo que falto en tu respuesta: "
                    + "; ademas, ".join(missed_pts[:3])
                    + "."
                )

    if not prompt_reviews_raw or not routing_suggestion:
        fb_covered = [f"{f['prompt_id']}::{f['point_index']}" for f in raw_feedback if f["covered"]]
        fallback_reviews, fallback_routing = build_prompt_reviews_and_routing(
            node_title=node_row["title"],
            eval_prompts=eval_prompts,
            answers_by_prompt=answers_by_prompt,
            covered_points=fb_covered,
            score=computed_score,
            imprecisions=imprecisions,
            raw_prompt_reviews=prompt_reviews_raw or None,
            raw_routing_suggestion=routing_suggestion,
        )
        if not prompt_reviews_raw:
            prompt_reviews_raw = fallback_reviews
        if not routing_suggestion:
            routing_suggestion = fallback_routing

    conn.execute(
        """
        INSERT INTO node_progress (
            user_id, course_id, node_id, mastery_level, next_review_at, training_reps, best_score, consecutive_fails
        )
        VALUES (?, ?, ?, 0, NULL, 0, 0, 0)
        ON CONFLICT(user_id, course_id, node_id) DO NOTHING;
        """,
        (current_user.id, real_course_id, node_id),
    )
    prog_row = conn.execute(
        "SELECT * FROM node_progress WHERE user_id = ? AND course_id = ? AND node_id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    assert prog_row is not None

    prog_keys = set(prog_row.keys())
    current_mastery = int(prog_row["mastery_level"])
    current_fails = int(prog_row["consecutive_fails"]) if "consecutive_fails" in prog_keys else 0

    now = datetime.now(UTC)
    result = apply_evaluation(
        mastery_level=current_mastery,
        training_reps=int(prog_row["training_reps"]),
        best_score=float(prog_row["best_score"]),
        next_review_at=_parse_iso(prog_row["next_review_at"]),
        score=computed_score,
        cooldown_mode=cooldown_mode,
        now=now,
        consecutive_fails=current_fails,
    )

    now_iso = _format_iso(now)
    next_review_iso = _format_iso(result.next_review_at)

    conn.execute(
        """
        UPDATE node_progress
        SET mastery_level = ?,
            next_review_at = ?,
            training_reps = ?,
            best_score = ?,
            last_score = ?,
            last_practiced_at = ?,
            consecutive_fails = ?
        WHERE user_id = ? AND course_id = ? AND node_id = ?;
        """,
        (
            result.mastery_level,
            next_review_iso,
            result.training_reps,
            result.best_score,
            result.score,
            now_iso,
            result.consecutive_fails,
            current_user.id,
            real_course_id,
            node_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO evaluation_attempts (
            user_id, course_id, node_id, answers_json, score, passed, counted_mastery, feedback_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            current_user.id,
            real_course_id,
            node_id,
            json.dumps(ordered_answers, ensure_ascii=False),
            result.score,
            1 if result.passed else 0,
            1 if result.counted_mastery else 0,
            json.dumps(raw_feedback, ensure_ascii=False),
            now_iso,
        ),
    )

    questions_upgraded = False
    updated_eval_prompts: list[EvalPrompt] | None = None
    leveled_up = (
        result.counted_mastery
        and result.mastery_level > current_mastery
        and result.mastery_level in (1, 2)
    )
    skip_cloud_auto_upgrade = quota_guard.enabled and (
        used_deterministic_bypass or req.covered_points is not None or req.score is not None
    )
    conn.commit()
    if (leveled_up or result.demoted) and not skip_cloud_auto_upgrade:
        try:
            q_style_row = conn.execute(
                "SELECT question_style FROM user_profile WHERE user_id = ?;",
                (current_user.id,),
            ).fetchone()
            question_style = (
                str(q_style_row["question_style"])
                if (q_style_row and "question_style" in set(q_style_row.keys()) and q_style_row["question_style"])
                else "direct"
            )
            upgraded_raw: list[dict[str, Any]] | None = None
            with quota_guard.track_zero_unit_llm(
                user=current_user,
                action="auto_upgrade_questions",
                course_id=real_course_id,
                node_id=node_id,
            ) as allow_auto_upgrade:
                if allow_auto_upgrade:
                    upgraded_raw, _q_prov = regenerate_questions_with_ai(
                        course_title=course_row["title"],
                        world_metaphor=_extract_world_metaphor(course_row),
                        node_title=node_row["title"],
                        node_summary=node_row["summary"] or "",
                        story_script=eval_story_context,
                        eval_prompts=eval_prompts,
                        preferred_provider=ai_provider,
                        question_style=question_style,
                        engine_type=course_row["engine_type"] or "concept_tree",
                        branch=node_row["branch"] or "theory",
                        difficulty_level=result.mastery_level,
                    )
            if upgraded_raw:
                validated_upgraded = [EvalPrompt.model_validate(p) for p in upgraded_raw]
                if validated_upgraded:
                    conn.execute(
                        "UPDATE course_nodes SET eval_prompts_json = ? WHERE user_id = ? AND course_id = ? AND id = ?;",
                        (
                            json.dumps([p.model_dump() for p in validated_upgraded], ensure_ascii=False),
                            current_user.id,
                            real_course_id,
                            node_id,
                        ),
                    )
                    questions_upgraded = True
                    updated_eval_prompts = validated_upgraded
        except Exception:  # noqa: BLE001 - conservar preguntas existentes si falla la IA
            questions_upgraded = False
            updated_eval_prompts = None

    conn.commit()

    updated_progress = NodeProgress(
        node_id=node_id,
        mastery_level=result.mastery_level,
        next_review_at=next_review_iso,
        training_reps=result.training_reps,
        best_score=result.best_score,
        last_score=result.score,
        last_practiced_at=now_iso,
        consecutive_fails=result.consecutive_fails,
    )

    return EvaluateResponse(
        score=result.score,
        passed=result.passed,
        counted_mastery=result.counted_mastery,
        feedback=[PointFeedback(**f) for f in raw_feedback],
        progress=updated_progress,
        imprecisions=imprecisions,
        re_explanation=re_explanation,
        evaluated_by=evaluated_by,
        prompt_reviews=[PromptReviewItem.model_validate(pr) for pr in prompt_reviews_raw],
        routing_suggestion=routing_suggestion,
        demoted=result.demoted,
        demotion_warning=result.demotion_warning,
        questions_upgraded=questions_upgraded,
        updated_eval_prompts=updated_eval_prompts,
    )


@router.post("/study/{course_id}/{node_id}/regenerate-story", response_model=RegenerateStoryResponse)
def post_regenerate_story(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> RegenerateStoryResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_row = conn.execute(
        "SELECT * FROM course_nodes WHERE user_id = ? AND course_id = ? AND id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    if node_row is None:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found in course '{course_id}'")

    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    prof_row = conn.execute(
        "SELECT ai_provider, explanation_style FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    ai_provider = prof_row["ai_provider"] if prof_row else "auto"
    explanation_style = (
        prof_row["explanation_style"]
        if (prof_row and "explanation_style" in set(prof_row.keys()))
        else "narrative"
    )

    eval_prompts: list[dict[str, Any]] = _read_eval_prompts(node_row["eval_prompts_json"])
    world_metaphor = _extract_world_metaphor(course_row)

    old_story = node_row["story_script"] or ""
    conn.commit()
    with quota_guard.consume(
        user=current_user,
        action="regenerate_story",
        course_id=real_course_id,
        node_id=node_id,
    ) as reservation:
        new_story, provider = regenerate_story_with_ai(
            course_title=course_row["title"],
            world_metaphor=world_metaphor,
            node_title=node_row["title"],
            node_summary=node_row["summary"] or "",
            current_story=old_story,
            eval_prompts=eval_prompts,
            preferred_provider=ai_provider,
            explanation_style=explanation_style,
            engine_type=course_row["engine_type"] or "concept_tree",
            branch=node_row["branch"] or "theory",
        )
        reservation.note_provider(provider)

    if current_user.id == "local":
        clear_node_tts_cache(real_course_id, old_story)
    conn.execute(
        "UPDATE course_nodes SET story_script = ? WHERE user_id = ? AND course_id = ? AND id = ?;",
        (new_story, current_user.id, real_course_id, node_id),
    )
    conn.commit()

    return RegenerateStoryResponse(
        course_id=real_course_id,
        node_id=node_id,
        story_script=new_story,
        provider=provider,
    )


@router.post("/study/{course_id}/{node_id}/regenerate-questions", response_model=RegenerateQuestionsResponse)
def post_regenerate_questions(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> RegenerateQuestionsResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_row = conn.execute(
        "SELECT * FROM course_nodes WHERE user_id = ? AND course_id = ? AND id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    if node_row is None:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found in course '{course_id}'")

    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    prof_row = conn.execute(
        "SELECT ai_provider, question_style FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    ai_provider = prof_row["ai_provider"] if prof_row else "auto"
    question_style = (
        prof_row["question_style"]
        if (prof_row and "question_style" in set(prof_row.keys()))
        else "direct"
    )

    eval_prompts: list[dict[str, Any]] = _read_eval_prompts(node_row["eval_prompts_json"])
    world_metaphor = _extract_world_metaphor(course_row)
    prog_row = conn.execute(
        "SELECT mastery_level FROM node_progress WHERE user_id = ? AND course_id = ? AND node_id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    current_mastery = int(prog_row["mastery_level"]) if prog_row is not None else 0
    eval_story_context = _build_evaluation_story_context(
        conn, real_course_id, node_row, user_id=current_user.id
    )
    conn.commit()

    with quota_guard.consume(
        user=current_user,
        action="regenerate_questions",
        course_id=real_course_id,
        node_id=node_id,
    ) as reservation:
        new_prompts_raw, provider = regenerate_questions_with_ai(
            course_title=course_row["title"],
            world_metaphor=world_metaphor,
            node_title=node_row["title"],
            node_summary=node_row["summary"] or "",
            story_script=eval_story_context,
            eval_prompts=eval_prompts,
            preferred_provider=ai_provider,
            question_style=question_style,
            engine_type=course_row["engine_type"] or "concept_tree",
            branch=node_row["branch"] or "theory",
            difficulty_level=current_mastery,
        )
        reservation.note_provider(provider)
    validated_prompts = [EvalPrompt.model_validate(p) for p in new_prompts_raw]

    conn.execute(
        "UPDATE course_nodes SET eval_prompts_json = ? WHERE user_id = ? AND course_id = ? AND id = ?;",
        (
            json.dumps([p.model_dump() for p in validated_prompts], ensure_ascii=False),
            current_user.id,
            real_course_id,
            node_id,
        ),
    )
    conn.commit()

    return RegenerateQuestionsResponse(
        course_id=real_course_id,
        node_id=node_id,
        eval_prompts=validated_prompts,
        provider=provider,
    )


# ---------------- Animaciones explicativas auto-adaptativas (v1.2.2) ----------------


def _load_course_and_node(
    conn: DbConnection,
    course_id: str,
    node_id: str,
    *,
    user_id: str = "local",
) -> tuple[DbRowLike, DbRowLike]:
    course_row = resolve_course_row(conn, course_id, user_id=user_id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")
    node_row = conn.execute(
        "SELECT * FROM course_nodes WHERE user_id = ? AND course_id = ? AND id = ?;",
        (user_id, course_row["id"], node_id),
    ).fetchone()
    if node_row is None:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found in course '{course_id}'")
    return course_row, node_row


def _storyboard_from_row(row: DbRowLike) -> NodeStoryboardResponse | None:
    """Reconstruye la respuesta desde node_storyboards; None si la fila esta corrupta."""
    try:
        payload = json.loads(row["storyboard_json"] or "{}")
        if not isinstance(payload, dict):
            return None
        return NodeStoryboardResponse.model_validate(
            {
                **payload,
                "course_id": row["course_id"],
                "node_id": row["node_id"],
                "variant": row["variant"],
                "provider": row["provider"] or "local_fallback",
                "updated_at": row["updated_at"],
            }
        )
    except (json.JSONDecodeError, ValueError):
        return None


def _read_cached_storyboard(
    conn: DbConnection,
    course_id: str,
    node_id: str,
    *,
    user_id: str = "local",
) -> NodeStoryboardResponse | None:
    row = conn.execute(
        "SELECT * FROM node_storyboards WHERE user_id = ? AND course_id = ? AND node_id = ?;",
        (user_id, course_id, node_id),
    ).fetchone()
    return _storyboard_from_row(row) if row is not None else None


def _profile_ai_provider(conn: DbConnection, *, user_id: str = "local") -> str:
    ensure_user_profile(conn, user_id)
    prof_row = conn.execute(
        "SELECT ai_provider FROM user_profile WHERE user_id = ?;",
        (user_id,),
    ).fetchone()
    return prof_row["ai_provider"] if prof_row else "auto"


def _build_and_persist_storyboard(
    conn: DbConnection,
    *,
    user_id: str = "local",
    course_id: str,
    node_id: str,
    data: dict[str, Any],
    provider: str,
) -> NodeStoryboardResponse:
    now_iso = _format_iso(datetime.now(UTC)) or datetime.now(UTC).isoformat()
    response = NodeStoryboardResponse.model_validate(
        {
            **data,
            "course_id": course_id,
            "node_id": node_id,
            "provider": provider,
            "updated_at": now_iso,
        }
    )
    stored = response.model_dump(exclude={"course_id", "node_id", "provider", "updated_at"})
    conn.execute(
        """
        INSERT INTO node_storyboards (user_id, course_id, node_id, variant, storyboard_json, provider, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, course_id, node_id) DO UPDATE SET
            variant = excluded.variant,
            storyboard_json = excluded.storyboard_json,
            provider = excluded.provider,
            updated_at = excluded.updated_at;
        """,
        (
            user_id,
            course_id,
            node_id,
            response.variant,
            json.dumps(stored, ensure_ascii=False),
            provider,
            now_iso,
        ),
    )
    conn.commit()
    return response


def _is_catalog_eligible_pack_node(
    conn: DbConnection,
    course_row: DbRowLike,
    node_row: DbRowLike,
) -> bool:
    """Retorna True si el nodo pertenece a un CoursePack en Cloud y su historia coincide con el catalogo base."""
    if not is_cloud_mode():
        return False
    if str(course_row["source_type"] or "") != "pack":
        return False
    return catalog_node_matches_story(
        conn,
        str(course_row["id"]),
        str(node_row["id"]),
        str(node_row["story_script"] or ""),
    )


def _is_cacheable_ai_provider(provider: str | None) -> bool:
    cleaned = (provider or "").strip().lower()
    return bool(cleaned) and cleaned not in ("none", "local_fallback", "deterministic", "cache")


def _reservation_model_name(reservation: QuotaReservation | None, provider: str) -> str:
    if reservation is not None and reservation.ctx.calls:
        last_model = reservation.ctx.calls[-1].model
        if last_model:
            return last_model
    return provider_models().get((provider or "").strip().lower(), "")


@router.get("/study/{course_id}/{node_id}/storyboard", response_model=NodeStoryboardResponse)
def get_node_storyboard(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> NodeStoryboardResponse:
    course_row, _node_row = _load_course_and_node(conn, course_id, node_id, user_id=current_user.id)
    cached = _read_cached_storyboard(conn, str(course_row["id"]), node_id, user_id=current_user.id)
    if cached is None:
        raise HTTPException(status_code=404, detail="Storyboard not generated yet")
    return cached


@router.post("/study/{course_id}/{node_id}/storyboard", response_model=NodeStoryboardResponse)
def post_node_storyboard(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
    force: bool = False,
) -> NodeStoryboardResponse:
    course_row, node_row = _load_course_and_node(conn, course_id, node_id, user_id=current_user.id)
    real_course_id = str(course_row["id"])
    catalog_eligible = _is_catalog_eligible_pack_node(conn, course_row, node_row)

    if not force:
        cached = _read_cached_storyboard(conn, real_course_id, node_id, user_id=current_user.id)
        if cached is not None:
            if quota_guard.enabled:
                conn.commit()
                quota_guard.record_cache_hit(
                    user=current_user,
                    action="storyboard",
                    provider="user_cache",
                    course_id=real_course_id,
                    node_id=node_id,
                )
            return cached

        if catalog_eligible:
            cat_art = get_catalog_artifact(conn, real_course_id, node_id, "storyboard", increment_hit=True)
            if cat_art is not None:
                response = _build_and_persist_storyboard(
                    conn,
                    user_id=current_user.id,
                    course_id=real_course_id,
                    node_id=node_id,
                    data=cat_art.payload,
                    provider=cat_art.provider,
                )
                conn.commit()
                quota_guard.record_cache_hit(
                    user=current_user,
                    action="storyboard",
                    provider="catalog_cache",
                    model=cat_art.model,
                    course_id=real_course_id,
                    node_id=node_id,
                )
                return response

    preferred_provider = _profile_ai_provider(conn, user_id=current_user.id)
    conn.commit()
    with quota_guard.consume(
        user=current_user,
        action="storyboard",
        course_id=real_course_id,
        node_id=node_id,
    ) as reservation:
        data, provider = generate_code_storyboard_with_ai(
            course_title=course_row["title"],
            node_title=node_row["title"],
            node_summary=node_row["summary"] or "",
            story_script=node_row["story_script"] or "",
            engine_type=course_row["engine_type"] or "code_lab",
            preferred_provider=preferred_provider,
        )
        reservation.note_provider(provider)
        model_used = _reservation_model_name(reservation, provider)

    response = _build_and_persist_storyboard(
        conn,
        user_id=current_user.id,
        course_id=real_course_id,
        node_id=node_id,
        data=data,
        provider=provider,
    )
    if catalog_eligible and _is_cacheable_ai_provider(provider) and (
        not force or get_catalog_artifact(conn, real_course_id, node_id, "storyboard", increment_hit=False) is None
    ):
        stored = response.model_dump(exclude={"course_id", "node_id", "provider", "updated_at"})
        put_catalog_artifact(
            conn,
            course_id=real_course_id,
            node_id=node_id,
            artifact_type="storyboard",
            payload=stored,
            variant=response.variant,
            provider=provider,
            model=model_used,
        )
    return response


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/study/{course_id}/{node_id}/storyboard/stream")
def stream_node_storyboard(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
    force: bool = False,
) -> StreamingResponse:
    # Validacion y lectura sincronas: 404/429 limpio antes de abrir el stream.
    user_id = current_user.id
    course_row, node_row = _load_course_and_node(conn, course_id, node_id, user_id=user_id)
    real_course_id = str(course_row["id"])
    catalog_eligible = _is_catalog_eligible_pack_node(conn, course_row, node_row)
    gen_kwargs: dict[str, Any] = {
        "course_title": course_row["title"],
        "node_title": node_row["title"],
        "node_summary": node_row["summary"] or "",
        "story_script": node_row["story_script"] or "",
        "engine_type": course_row["engine_type"] or "code_lab",
        "preferred_provider": _profile_ai_provider(conn, user_id=user_id),
    }
    cached: NodeStoryboardResponse | None = None
    if not force:
        cached = _read_cached_storyboard(conn, real_course_id, node_id, user_id=user_id)
        if cached is not None and quota_guard.enabled:
            conn.commit()
            quota_guard.record_cache_hit(
                user=current_user,
                action="storyboard",
                provider="user_cache",
                course_id=real_course_id,
                node_id=node_id,
            )
        elif cached is None and catalog_eligible:
            cat_art = get_catalog_artifact(conn, real_course_id, node_id, "storyboard", increment_hit=True)
            if cat_art is not None:
                cached = _build_and_persist_storyboard(
                    conn,
                    user_id=user_id,
                    course_id=real_course_id,
                    node_id=node_id,
                    data=cat_art.payload,
                    provider=cat_art.provider,
                )
                conn.commit()
                quota_guard.record_cache_hit(
                    user=current_user,
                    action="storyboard",
                    provider="catalog_cache",
                    model=cat_art.model,
                    course_id=real_course_id,
                    node_id=node_id,
                )
    # Libera cualquier transaccion implicita (ensure_user_profile) antes de reservar cuota o abrir el stream.
    conn.commit()
    reservation: QuotaReservation | None = (
        None
        if cached is not None
        else quota_guard.reserve(
            user=current_user,
            action="storyboard",
            course_id=real_course_id,
            node_id=node_id,
        )
    )

    def event_generator() -> Iterator[str]:
        try:
            yield _sse({"stage": "analyzing", "pct": 18, "label": "Analizando explicación y eligiendo visualización..."})
            if cached is not None:
                yield _sse({"stage": "validating", "pct": 86, "label": "Validando traza y checkpoints..."})
                yield _sse({"stage": "done", "pct": 100, "label": "Animación lista", "storyboard": cached.model_dump()})
                return

            yield _sse({"stage": "generating", "pct": 52, "label": "Construyendo pasos y estado en memoria..."})
            assert reservation is not None
            with reservation.activate():
                data, provider = generate_code_storyboard_with_ai(**gen_kwargs)
                reservation.note_provider(provider)
                model_used = _reservation_model_name(reservation, provider)
            reservation.finalize()
            yield _sse({"stage": "validating", "pct": 86, "label": "Validando traza y checkpoints..."})
            # Conexion dedicada: la inyectada por Depends puede cerrarse antes de terminar el stream.
            write_conn = _connect()
            try:
                response = _build_and_persist_storyboard(
                    write_conn,
                    user_id=user_id,
                    course_id=real_course_id,
                    node_id=node_id,
                    data=data,
                    provider=provider,
                )
                if catalog_eligible and _is_cacheable_ai_provider(provider) and (
                    not force
                    or get_catalog_artifact(write_conn, real_course_id, node_id, "storyboard", increment_hit=False)
                    is None
                ):
                    stored = response.model_dump(exclude={"course_id", "node_id", "provider", "updated_at"})
                    put_catalog_artifact(
                        write_conn,
                        course_id=real_course_id,
                        node_id=node_id,
                        artifact_type="storyboard",
                        payload=stored,
                        variant=response.variant,
                        provider=provider,
                        model=model_used,
                    )
            finally:
                write_conn.close()
            yield _sse({"stage": "done", "pct": 100, "label": "Animación lista", "storyboard": response.model_dump()})
        except Exception as exc:  # noqa: BLE001 - el stream debe cerrar con un evento de error limpio
            yield _sse({"stage": "error", "pct": 0, "label": "No se pudo generar la animación", "detail": str(exc)})
        finally:
            if reservation is not None:
                reservation.finalize()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------- Mini-Video Narrado Modo Cine de 5 Actos (v1.2.4) ----------------


def _cinema_audio_url(course_id: str, node_id: str, act_index: int) -> str:
    return f"/api/v1/study/{course_id}/{node_id}/cinema-reel/audio/{act_index}"


def _attach_cinema_audio_urls(
    course_id: str,
    node_id: str,
    raw_acts: list[dict[str, Any]],
    audio_paths: list[Path | None] | None = None,
) -> list[dict[str, Any]]:
    updated: list[dict[str, Any]] = []
    for i, raw_act in enumerate(raw_acts):
        act = dict(raw_act)
        act_idx = int(act.get("index", i))
        narration = str(act.get("narration_es") or "")
        if audio_paths is not None and i < len(audio_paths):
            has_audio = audio_paths[i] is not None
        else:
            has_audio = has_cinema_act_audio(course_id, narration)
        act["audio_url"] = _cinema_audio_url(course_id, node_id, act_idx) if has_audio else None
        updated.append(act)
    return updated


def _cinema_reel_from_row(row: DbRowLike) -> NodeCinemaReelResponse | None:
    """Reconstruye NodeCinemaReelResponse desde node_cinema_reels recalculando audio_url en disco."""
    try:
        payload = json.loads(row["reel_json"] or "{}")
        if not isinstance(payload, dict):
            return None
        raw_acts = payload.get("acts")
        if not isinstance(raw_acts, list) or not raw_acts:
            return None
        course_id = str(row["course_id"])
        node_id = str(row["node_id"])
        acts_with_audio = _attach_cinema_audio_urls(course_id, node_id, raw_acts)
        return NodeCinemaReelResponse.model_validate(
            {
                **payload,
                "acts": acts_with_audio,
                "course_id": course_id,
                "node_id": node_id,
                "provider": row["provider"] or "local_fallback",
                "updated_at": row["updated_at"],
            }
        )
    except (json.JSONDecodeError, ValueError):
        return None


def _read_cached_cinema_reel(
    conn: DbConnection,
    course_id: str,
    node_id: str,
    *,
    user_id: str = "local",
) -> NodeCinemaReelResponse | None:
    row = conn.execute(
        "SELECT * FROM node_cinema_reels WHERE user_id = ? AND course_id = ? AND node_id = ?;",
        (user_id, course_id, node_id),
    ).fetchone()
    return _cinema_reel_from_row(row) if row is not None else None


def _build_and_persist_cinema_reel(
    conn: DbConnection,
    *,
    user_id: str = "local",
    course_id: str,
    node_id: str,
    data: dict[str, Any],
    provider: str,
    audio_paths: list[Path | None] | None = None,
) -> NodeCinemaReelResponse:
    now_iso = _format_iso(datetime.now(UTC)) or datetime.now(UTC).isoformat()
    raw_acts = data.get("acts") if isinstance(data.get("acts"), list) else []
    acts_with_audio = _attach_cinema_audio_urls(course_id, node_id, raw_acts, audio_paths=audio_paths)
    response = NodeCinemaReelResponse.model_validate(
        {
            **data,
            "acts": acts_with_audio,
            "course_id": course_id,
            "node_id": node_id,
            "provider": provider,
            "updated_at": now_iso,
        }
    )
    stored_acts = [a.model_dump(exclude={"audio_url"}) for a in response.acts]
    stored_payload = {
        "title": response.title,
        "acts": stored_acts,
    }
    conn.execute(
        """
        INSERT INTO node_cinema_reels (user_id, course_id, node_id, reel_json, provider, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, course_id, node_id) DO UPDATE SET
            reel_json = excluded.reel_json,
            provider = excluded.provider,
            updated_at = excluded.updated_at;
        """,
        (
            user_id,
            course_id,
            node_id,
            json.dumps(stored_payload, ensure_ascii=False),
            provider,
            now_iso,
        ),
    )
    conn.commit()
    return response


@router.get("/study/{course_id}/{node_id}/cinema-reel", response_model=NodeCinemaReelResponse)
def get_node_cinema_reel(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> NodeCinemaReelResponse:
    course_row, _node_row = _load_course_and_node(conn, course_id, node_id, user_id=current_user.id)
    cached = _read_cached_cinema_reel(conn, str(course_row["id"]), node_id, user_id=current_user.id)
    if cached is None:
        raise HTTPException(status_code=404, detail="Cinema reel not generated yet")
    return cached


@router.post("/study/{course_id}/{node_id}/cinema-reel", response_model=NodeCinemaReelResponse)
async def post_node_cinema_reel(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
    force: bool = False,
) -> NodeCinemaReelResponse:
    course_row, node_row = _load_course_and_node(conn, course_id, node_id, user_id=current_user.id)
    real_course_id = str(course_row["id"])
    catalog_eligible = _is_catalog_eligible_pack_node(conn, course_row, node_row)

    if not force:
        cached = _read_cached_cinema_reel(conn, real_course_id, node_id, user_id=current_user.id)
        if cached is not None:
            if quota_guard.enabled:
                conn.commit()
                quota_guard.record_cache_hit(
                    user=current_user,
                    action="cinema_reel",
                    provider="user_cache",
                    course_id=real_course_id,
                    node_id=node_id,
                )
            if all(act.audio_url is not None for act in cached.acts):
                return cached
            audio_paths = await synthesize_cinema_act_audios(
                real_course_id,
                [act.narration_es for act in cached.acts],
            )
            updated_acts = [
                act.model_copy(
                    update={
                        "audio_url": (
                            _cinema_audio_url(real_course_id, node_id, act.index)
                            if (i < len(audio_paths) and audio_paths[i] is not None)
                            else act.audio_url
                        )
                    }
                )
                for i, act in enumerate(cached.acts)
            ]
            return cached.model_copy(update={"acts": updated_acts})

        if catalog_eligible:
            cat_art = get_catalog_artifact(conn, real_course_id, node_id, "cinema_reel", increment_hit=True)
            if cat_art is not None:
                raw_acts = cat_art.payload.get("acts") if isinstance(cat_art.payload.get("acts"), list) else []
                audio_paths = await synthesize_cinema_act_audios(
                    real_course_id,
                    [str(act.get("narration_es") or "") for act in raw_acts],
                )
                response = _build_and_persist_cinema_reel(
                    conn,
                    user_id=current_user.id,
                    course_id=real_course_id,
                    node_id=node_id,
                    data=cat_art.payload,
                    provider=cat_art.provider,
                    audio_paths=audio_paths,
                )
                conn.commit()
                quota_guard.record_cache_hit(
                    user=current_user,
                    action="cinema_reel",
                    provider="catalog_cache",
                    model=cat_art.model,
                    course_id=real_course_id,
                    node_id=node_id,
                )
                return response

    preferred_provider = _profile_ai_provider(conn, user_id=current_user.id)
    conn.commit()
    with quota_guard.consume(
        user=current_user,
        action="cinema_reel",
        course_id=real_course_id,
        node_id=node_id,
    ) as reservation:
        data, provider = await asyncio.to_thread(
            generate_cinema_reel_with_ai,
            course_title=course_row["title"],
            engine_type=course_row["engine_type"] or "concept_tree",
            node_title=node_row["title"],
            node_summary=node_row["summary"] or "",
            story_script=node_row["story_script"] or "",
            preferred_provider=preferred_provider,
        )
        reservation.note_provider(provider)
        model_used = _reservation_model_name(reservation, provider)

    raw_acts = data.get("acts") if isinstance(data.get("acts"), list) else []
    audio_paths = await synthesize_cinema_act_audios(
        real_course_id,
        [str(act.get("narration_es") or "") for act in raw_acts],
    )
    response = _build_and_persist_cinema_reel(
        conn,
        user_id=current_user.id,
        course_id=real_course_id,
        node_id=node_id,
        data=data,
        provider=provider,
        audio_paths=audio_paths,
    )
    if catalog_eligible and _is_cacheable_ai_provider(provider) and (
        not force or get_catalog_artifact(conn, real_course_id, node_id, "cinema_reel", increment_hit=False) is None
    ):
        stored_acts = [a.model_dump(exclude={"audio_url"}) for a in response.acts]
        put_catalog_artifact(
            conn,
            course_id=real_course_id,
            node_id=node_id,
            artifact_type="cinema_reel",
            payload={"title": response.title, "acts": stored_acts},
            provider=provider,
            model=model_used,
        )
    return response


@router.get("/study/{course_id}/{node_id}/cinema-reel/stream")
async def stream_node_cinema_reel(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
    force: bool = False,
) -> StreamingResponse:
    # Validacion y lectura sincronas: 404/429 limpio antes de abrir el stream.
    user_id = current_user.id
    course_row, node_row = _load_course_and_node(conn, course_id, node_id, user_id=user_id)
    real_course_id = str(course_row["id"])
    catalog_eligible = _is_catalog_eligible_pack_node(conn, course_row, node_row)
    gen_kwargs: dict[str, Any] = {
        "course_title": course_row["title"],
        "engine_type": course_row["engine_type"] or "concept_tree",
        "node_title": node_row["title"],
        "node_summary": node_row["summary"] or "",
        "story_script": node_row["story_script"] or "",
        "preferred_provider": _profile_ai_provider(conn, user_id=user_id),
    }
    cached: NodeCinemaReelResponse | None = None
    if not force:
        cached = _read_cached_cinema_reel(conn, real_course_id, node_id, user_id=user_id)
        if cached is not None and quota_guard.enabled:
            conn.commit()
            quota_guard.record_cache_hit(
                user=current_user,
                action="cinema_reel",
                provider="user_cache",
                course_id=real_course_id,
                node_id=node_id,
            )
        elif cached is None and catalog_eligible:
            cat_art = get_catalog_artifact(conn, real_course_id, node_id, "cinema_reel", increment_hit=True)
            if cat_art is not None:
                cached = _build_and_persist_cinema_reel(
                    conn,
                    user_id=user_id,
                    course_id=real_course_id,
                    node_id=node_id,
                    data=cat_art.payload,
                    provider=cat_art.provider,
                )
                conn.commit()
                quota_guard.record_cache_hit(
                    user=current_user,
                    action="cinema_reel",
                    provider="catalog_cache",
                    model=cat_art.model,
                    course_id=real_course_id,
                    node_id=node_id,
                )
    # Libera cualquier transaccion implicita antes de reservar cuota o abrir el stream.
    conn.commit()
    reservation: QuotaReservation | None = (
        None
        if cached is not None
        else quota_guard.reserve(
            user=current_user,
            action="cinema_reel",
            course_id=real_course_id,
            node_id=node_id,
        )
    )

    async def event_generator() -> AsyncIterator[str]:
        try:
            yield _sse(
                {
                    "stage": "analyzing",
                    "pct": 15,
                    "label": "Analizando concepto y diseñando arco de 5 actos...",
                }
            )
            if cached is not None:
                reel_to_return = cached
                if any(act.audio_url is None for act in cached.acts):
                    yield _sse(
                        {
                            "stage": "synthesizing_audio",
                            "pct": 88,
                            "label": "Sintetizando narración neural por acto...",
                        }
                    )
                    audio_paths = await synthesize_cinema_act_audios(
                        real_course_id,
                        [act.narration_es for act in cached.acts],
                    )
                    updated_acts = [
                        act.model_copy(
                            update={
                                "audio_url": (
                                    _cinema_audio_url(real_course_id, node_id, act.index)
                                    if (i < len(audio_paths) and audio_paths[i] is not None)
                                    else act.audio_url
                                )
                            }
                        )
                        for i, act in enumerate(cached.acts)
                    ]
                    reel_to_return = cached.model_copy(update={"acts": updated_acts})
                yield _sse(
                    {
                        "stage": "done",
                        "pct": 100,
                        "label": "Mini-video listo",
                        "reel": reel_to_return.model_dump(),
                    }
                )
                return

            yield _sse(
                {
                    "stage": "scripting",
                    "pct": 55,
                    "label": "Escribiendo guion narrativo y escenas visuales...",
                }
            )
            assert reservation is not None
            with reservation.activate():
                data, provider = await asyncio.to_thread(generate_cinema_reel_with_ai, **gen_kwargs)
                reservation.note_provider(provider)
                model_used = _reservation_model_name(reservation, provider)
            reservation.finalize()
            yield _sse(
                {
                    "stage": "synthesizing_audio",
                    "pct": 88,
                    "label": "Sintetizando narración neural por acto...",
                }
            )
            raw_acts = data.get("acts") if isinstance(data.get("acts"), list) else []
            audio_paths = await synthesize_cinema_act_audios(
                real_course_id,
                [str(act.get("narration_es") or "") for act in raw_acts],
            )
            write_conn = _connect()
            try:
                response = _build_and_persist_cinema_reel(
                    write_conn,
                    user_id=user_id,
                    course_id=real_course_id,
                    node_id=node_id,
                    data=data,
                    provider=provider,
                    audio_paths=audio_paths,
                )
                if catalog_eligible and _is_cacheable_ai_provider(provider) and (
                    not force
                    or get_catalog_artifact(write_conn, real_course_id, node_id, "cinema_reel", increment_hit=False)
                    is None
                ):
                    stored_acts = [a.model_dump(exclude={"audio_url"}) for a in response.acts]
                    put_catalog_artifact(
                        write_conn,
                        course_id=real_course_id,
                        node_id=node_id,
                        artifact_type="cinema_reel",
                        payload={"title": response.title, "acts": stored_acts},
                        provider=provider,
                        model=model_used,
                    )
            finally:
                write_conn.close()
            yield _sse(
                {
                    "stage": "done",
                    "pct": 100,
                    "label": "Mini-video listo",
                    "reel": response.model_dump(),
                }
            )
        except Exception as exc:  # noqa: BLE001 - el stream debe cerrar con un evento de error limpio
            yield _sse(
                {
                    "stage": "error",
                    "pct": 0,
                    "label": "No se pudo generar el mini-video",
                    "detail": str(exc),
                }
            )
        finally:
            if reservation is not None:
                reservation.finalize()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/study/{course_id}/{node_id}/cinema-reel/audio/{act_index}", response_model=None)
def get_node_cinema_reel_audio(
    course_id: str,
    node_id: str,
    act_index: int,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> FileResponse | Response:
    course_row, _node_row = _load_course_and_node(conn, course_id, node_id, user_id=current_user.id)
    real_course_id = str(course_row["id"])
    if act_index < 0 or act_index > 4:
        raise HTTPException(status_code=404, detail="Cinema act index out of range")

    cached = _read_cached_cinema_reel(conn, real_course_id, node_id, user_id=current_user.id)
    if cached is None or act_index >= len(cached.acts):
        raise HTTPException(status_code=404, detail="Cinema reel not found")

    act = cached.acts[act_index]
    filename = f"{real_course_id}_{node_id}_act_{act_index}.mp3"
    if is_cloud_mode():
        audio_bytes = get_cinema_act_audio_bytes(real_course_id, act.narration_es)
        if not audio_bytes:
            raise HTTPException(status_code=404, detail="Cinema act audio not available")
        return Response(
            content=audio_bytes,
            media_type="audio/mpeg",
            headers={
                "Content-Disposition": f'inline; filename="{filename}"',
                "Cache-Control": "public, max-age=86400",
            },
        )

    mp3_path = cinema_act_audio_path(real_course_id, act.narration_es)
    if not mp3_path.is_file() or mp3_path.stat().st_size <= 0:
        raise HTTPException(status_code=404, detail="Cinema act audio not available")

    return FileResponse(
        path=mp3_path,
        media_type="audio/mpeg",
        filename=filename,
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/study/{course_id}/{node_id}/tts", response_model=None)
async def post_node_tts(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
    voice: str | None = None,
) -> FileResponse | Response:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_row = conn.execute(
        "SELECT story_script FROM course_nodes WHERE user_id = ? AND course_id = ? AND id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    if node_row is None:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found in course '{course_id}'")

    story_script = (node_row["story_script"] or "").strip()
    if not story_script:
        raise HTTPException(status_code=400, detail="Node has no story_script")

    try:
        tts_res = await synthesize_node_tts_media(
            course_id=real_course_id,
            text=story_script,
            voice=voice,
        )
    except TtsSynthesisError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if tts_res.cache_hit and quota_guard.enabled:
        conn.commit()
        quota_guard.record_cache_hit(
            user=current_user,
            action="tts",
            provider=tts_res.backend,
            course_id=real_course_id,
            node_id=node_id,
        )

    filename = f"{real_course_id}_{node_id}.mp3"
    if tts_res.local_path is not None and tts_res.local_path.is_file():
        return FileResponse(
            path=tts_res.local_path,
            media_type="audio/mpeg",
            filename=filename,
        )
    return Response(
        content=tts_res.audio_bytes,
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "public, max-age=86400",
        },
    )


_ALLOWED_STT_EXTENSIONS = {".webm", ".ogg", ".mp3", ".wav", ".m4a"}
_MIN_STT_BYTES = 400
_MAX_STT_BYTES = 10 * 1024 * 1024


def _extract_wav_duration_seconds(audio_bytes: bytes) -> float | None:
    """Extrae la duracion real en segundos si el archivo es un WAV valido; None si no aplica."""
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate > 0:
                return frames / float(rate)
    except (wave.Error, EOFError, OSError, ValueError):
        return None
    return None


@router.post("/study/stt")
async def post_study_stt(
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
    file: Annotated[UploadFile, File(...)],
    language: Annotated[str, Form()] = "en",
    prompt_hint: Annotated[str, Form()] = "",
    duration_seconds: Annotated[float | None, Form()] = None,
) -> dict[str, str]:
    filename = Path(file.filename or "speech.webm").name or "speech.webm"
    ext = Path(filename).suffix.lower()
    if ext not in _ALLOWED_STT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Formato de audio no soportado '{ext}'. Usa .webm, .ogg, .mp3, .wav o .m4a.",
        )

    audio_bytes = await file.read()
    if len(audio_bytes) <= _MIN_STT_BYTES:
        raise HTTPException(
            status_code=400,
            detail="El audio grabado es demasiado corto o está vacío (mínimo 401 bytes).",
        )
    max_stt_bytes = get_cloud_max_stt_bytes() if quota_guard.enabled else _MAX_STT_BYTES
    if len(audio_bytes) > max_stt_bytes:
        if quota_guard.enabled:
            max_mb = max_stt_bytes / (1024 * 1024)
            max_sec = get_cloud_max_stt_seconds()
            raise HTTPException(
                status_code=413,
                detail=(
                    f"El audio supera el límite máximo permitido en Cloud "
                    f"({max_mb:.1f} MB / {max_sec} s)."
                ),
            )
        raise HTTPException(
            status_code=413,
            detail="El audio supera el límite máximo permitido de 10 MB.",
        )

    if quota_guard.enabled:
        max_sec = get_cloud_max_stt_seconds()
        measured_sec = _extract_wav_duration_seconds(audio_bytes) if ext == ".wav" else None
        effective_sec = measured_sec if measured_sec is not None else duration_seconds
        if effective_sec is not None and effective_sec > max_sec:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"La duración del audio ({effective_sec:.1f} s) supera el límite máximo "
                    f"permitido en Cloud ({max_sec} s)."
                ),
            )

    with quota_guard.consume(user=current_user, action="stt") as reservation:
        try:
            transcript = await asyncio.to_thread(
                transcribe_audio_with_groq,
                audio_bytes,
                filename=filename,
                language=language,
                prompt_hint=prompt_hint,
            )
        except AiProviderError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        reservation.note_provider("groq-whisper")

    return {"text": transcript, "provider": "groq-whisper"}


@router.post("/study/{course_id}/tts-phrase", response_model=None)
async def post_phrase_tts(
    course_id: str,
    req: PhraseTtsRequest,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> FileResponse | Response:
    cleaned_text = req.text.strip()
    if not cleaned_text:
        raise HTTPException(status_code=422, detail="Text cannot be empty")
    if len(req.text) > 1200:
        raise HTTPException(status_code=422, detail="Text exceeds 1200 character limit")

    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    real_course_id = str(course_row["id"]) if course_row is not None else course_id

    try:
        tts_res = await synthesize_phrase_tts_media(
            course_id=real_course_id,
            text=cleaned_text,
            lang=req.lang,
            accent=req.accent,
            voice_role=req.voice_role,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except TtsSynthesisError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if tts_res.cache_hit and quota_guard.enabled:
        conn.commit()
        quota_guard.record_cache_hit(
            user=current_user,
            action="tts",
            provider=tts_res.backend,
            course_id=real_course_id,
        )

    filename = Path(tts_res.storage_key).name
    if tts_res.local_path is not None and tts_res.local_path.is_file():
        return FileResponse(
            path=tts_res.local_path,
            media_type="audio/mpeg",
            filename=filename,
        )
    return Response(
        content=tts_res.audio_bytes,
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "public, max-age=86400",
        },
    )


@router.get("/study/{course_id}/{node_id}/tts-timings")
def get_node_tts_timings_endpoint(
    course_id: str,
    node_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
    voice: str | None = None,
) -> dict[str, Any]:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_row = conn.execute(
        "SELECT story_script FROM course_nodes WHERE user_id = ? AND course_id = ? AND id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    if node_row is None:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found in course '{course_id}'")

    story_script = (node_row["story_script"] or "").strip()
    data = get_node_tts_timings_data(
        course_id=real_course_id,
        text=story_script,
        voice=voice,
    )
    return {
        "course_id": real_course_id,
        "node_id": node_id,
        "sentences": data["sentences"],
        "words": data["words"],
        "timings": data["sentences"],
    }


@router.post("/courses/{course_id}/reset-progress")
def reset_course_progress(
    course_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> dict[str, Any]:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    conn.execute(
        """
        UPDATE node_progress
        SET mastery_level = 0,
            next_review_at = NULL,
            training_reps = 0,
            best_score = 0,
            last_score = NULL,
            last_practiced_at = NULL,
            consecutive_fails = 0
        WHERE user_id = ? AND course_id = ?;
        """,
        (current_user.id, real_course_id),
    )
    conn.execute(
        "DELETE FROM evaluation_attempts WHERE user_id = ? AND course_id = ?;",
        (current_user.id, real_course_id),
    )
    conn.commit()
    return {"course_id": real_course_id, "reset": True}


@router.get("/courses/{course_id}/exam-route", response_model=ExamRouteResponse)
def get_exam_route(
    course_id: str,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> ExamRouteResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    row = conn.execute(
        "SELECT * FROM exam_routes WHERE user_id = ? AND course_id = ?;",
        (current_user.id, real_course_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"No exam route saved for '{course_id}'")

    try:
        payload = json.loads(row["route_json"] or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="Stored exam route is corrupted") from exc

    try:
        exam_dt = date.fromisoformat(str(row["exam_date"])[:10])
        days_left = max(0, (exam_dt - date.today()).days)
    except ValueError:
        days_left = 0

    raw_days = payload.get("days") or []
    normalized_days: list[dict[str, Any]] = []
    for d in raw_days:
        if isinstance(d, dict):
            day_copy = dict(d)
            if "total_minutes" not in day_copy or day_copy["total_minutes"] is None:
                steps_list = day_copy.get("steps") or []
                day_copy["total_minutes"] = sum(
                    int(s.get("estimated_minutes") or 0) for s in steps_list if isinstance(s, dict)
                )
            normalized_days.append(day_copy)

    return ExamRouteResponse(
        course_id=real_course_id,
        course_title=course_row["title"],
        exam_date=row["exam_date"],
        days_left=days_left,
        hours_per_day=float(row["hours_per_day"] or 3.0),
        goal=row["goal"] or "",
        exam_topics=row["exam_topics"] or "",
        strategy_summary=str(payload.get("strategy_summary") or ""),
        recommended_cooldown_mode="urgency"
        if payload.get("recommended_cooldown_mode") == "urgency"
        else "semester",
        days=normalized_days,
        uncovered_topics=payload.get("uncovered_topics") or [],
        provider=row["provider"] or "local_fallback",
        updated_at=row["updated_at"],
    )


@router.post("/courses/{course_id}/exam-route", response_model=ExamRouteResponse)
def post_exam_route(
    course_id: str,
    req: ExamRouteRequest,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> ExamRouteResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_rows = conn.execute(
        """
        SELECT * FROM course_nodes
        WHERE user_id = ? AND course_id = ?
        ORDER BY position ASC, id ASC;
        """,
        (current_user.id, real_course_id),
    ).fetchall()
    if not node_rows:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' has no skill tree installed")

    prog_rows = conn.execute(
        "SELECT * FROM node_progress WHERE user_id = ? AND course_id = ?;",
        (current_user.id, real_course_id),
    ).fetchall()
    prog_by_id = {r["node_id"]: r for r in prog_rows}

    nodes_payload: list[dict[str, Any]] = []
    for r in node_rows:
        pr = prog_by_id.get(r["id"])
        pr_keys = set(pr.keys()) if pr is not None else set()
        nodes_payload.append(
            {
                "id": r["id"],
                "title": r["title"],
                "block": r["block_label"] or "",
                "branch": r["branch"],
                "summary": r["summary"] or "",
                "story_script": (r["story_script"] or "")[:1500],
                "parent_ids": json.loads(r["parent_ids_json"] or "[]"),
                "mastery_level": int(pr["mastery_level"]) if pr else 0,
                "best_score": float(pr["best_score"]) if pr else 0.0,
                "last_score": float(pr["last_score"]) if (pr and pr["last_score"] is not None) else None,
                "consecutive_fails": int(pr["consecutive_fails"]) if (pr and "consecutive_fails" in pr_keys) else 0,
            }
        )

    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    prof_row = conn.execute(
        "SELECT ai_provider FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    ai_provider = prof_row["ai_provider"] if prof_row else "auto"
    conn.commit()

    with quota_guard.consume(
        user=current_user,
        action="exam_route",
        course_id=real_course_id,
    ) as reservation:
        route_data, exam_dt, days_left, provider = generate_exam_route_with_ai(
            course_title=course_row["title"],
            engine_type=course_row["engine_type"] or "concept_tree",
            nodes=nodes_payload,
            exam_date=req.exam_date,
            hours_per_day=req.hours_per_day,
            goal=req.goal,
            exam_topics=req.exam_topics,
            preferred_provider=ai_provider,
            extra_round=req.extra_round,
        )
        reservation.note_provider(provider)

    now_iso = _format_iso(datetime.now(UTC)) or datetime.now(UTC).isoformat()
    exam_date_iso = exam_dt.isoformat()
    conn.execute(
        """
        INSERT INTO exam_routes (
            user_id, course_id, exam_date, hours_per_day, goal, exam_topics, route_json, provider, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, course_id) DO UPDATE SET
            exam_date = excluded.exam_date,
            hours_per_day = excluded.hours_per_day,
            goal = excluded.goal,
            exam_topics = excluded.exam_topics,
            route_json = excluded.route_json,
            provider = excluded.provider,
            updated_at = excluded.updated_at;
        """,
        (
            current_user.id,
            real_course_id,
            exam_date_iso,
            req.hours_per_day,
            req.goal.strip(),
            req.exam_topics.strip(),
            json.dumps(route_data, ensure_ascii=False),
            provider,
            now_iso,
        ),
    )
    conn.commit()

    return ExamRouteResponse(
        course_id=real_course_id,
        course_title=course_row["title"],
        exam_date=exam_date_iso,
        days_left=days_left,
        hours_per_day=req.hours_per_day,
        goal=req.goal.strip(),
        exam_topics=req.exam_topics.strip(),
        strategy_summary=route_data["strategy_summary"],
        recommended_cooldown_mode=route_data["recommended_cooldown_mode"],
        days=route_data["days"],
        uncovered_topics=route_data["uncovered_topics"],
        provider=provider,
        updated_at=now_iso,
    )


@router.post("/courses/{course_id}/exam-route/day-check", response_model=DayCheckResponse)
def post_exam_route_day_check(
    course_id: str,
    req: DayCheckRequest,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> DayCheckResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_rows = conn.execute(
        """
        SELECT * FROM course_nodes
        WHERE user_id = ? AND course_id = ?
        ORDER BY position ASC, id ASC;
        """,
        (current_user.id, real_course_id),
    ).fetchall()
    if not node_rows:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' has no skill tree installed")

    rows_by_id = {str(r["id"]): r for r in node_rows}
    selected_rows: list[DbRowLike] = []
    if req.node_ids:
        seen: set[str] = set()
        for nid in req.node_ids:
            if nid in rows_by_id and nid not in seen:
                seen.add(nid)
                selected_rows.append(rows_by_id[nid])
    if not selected_rows:
        selected_rows = list(node_rows[:4])

    nodes_payload = [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "summary": str(r["summary"] or ""),
            "story_script": str(r["story_script"] or ""),
            "eval_prompts": _read_eval_prompts(r["eval_prompts_json"]),
        }
        for r in selected_rows
    ]

    preferred_provider = _profile_ai_provider(conn, user_id=current_user.id)
    conn.commit()
    with quota_guard.consume(
        user=current_user,
        action="day_check",
        course_id=real_course_id,
    ) as reservation:
        questions_raw, provider = generate_day_check_with_ai(
            course_title=course_row["title"],
            engine_type=course_row["engine_type"] or "concept_tree",
            day_label=req.day_label,
            nodes=nodes_payload,
            preferred_provider=preferred_provider,
        )
        reservation.note_provider(provider)

    return DayCheckResponse(
        day_label=req.day_label,
        questions=[DayCheckQuestion.model_validate(q) for q in questions_raw],
        provider=provider,
    )


@router.post("/courses/{course_id}/exam-route/day-check/evaluate", response_model=DayCheckEvalResponse)
def post_exam_route_day_check_evaluate(
    course_id: str,
    req: DayCheckEvalRequest,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> DayCheckEvalResponse:
    course_row = resolve_course_row(conn, course_id, user_id=current_user.id)
    if course_row is None:
        raise HTTPException(status_code=404, detail=f"Course '{course_id}' not found")

    real_course_id = str(course_row["id"])
    node_rows = conn.execute(
        "SELECT id, title, summary, story_script FROM course_nodes WHERE user_id = ? AND course_id = ?;",
        (current_user.id, real_course_id),
    ).fetchall()
    nodes_by_id = {
        str(r["id"]): {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "summary": str(r["summary"] or ""),
            "story_script": str(r["story_script"] or ""),
        }
        for r in node_rows
    }

    answers_by_prompt = {str(a.prompt_id): str(a.text or "") for a in req.answers}
    questions_dicts = [q.model_dump() for q in req.questions]
    preferred_provider = _profile_ai_provider(conn, user_id=current_user.id)
    conn.commit()

    with quota_guard.consume(
        user=current_user,
        action="day_check",
        course_id=real_course_id,
    ) as reservation:
        eval_res = evaluate_day_check_with_ai(
            course_title=course_row["title"],
            engine_type=course_row["engine_type"] or "concept_tree",
            day_label=req.day_label,
            questions=questions_dicts,
            answers_by_prompt=answers_by_prompt,
            nodes_by_id=nodes_by_id,
            preferred_provider=preferred_provider,
        )
        reservation.note_provider(str(eval_res.get("provider") or ""))

    return DayCheckEvalResponse(
        score=float(eval_res["score"]),
        passed=bool(eval_res["passed"]),
        summary=str(eval_res["summary"]),
        weak_nodes=[DayCheckWeakNode.model_validate(w) for w in (eval_res.get("weak_nodes") or [])],
        recommend_extra_round=bool(eval_res.get("recommend_extra_round", False)),
        provider=str(eval_res.get("provider") or "local_fallback"),
    )


@router.post("/study/{course_id}/{node_id}/language-chat", response_model=LanguageChatResponse)
def post_language_practice_chat(
    course_id: str,
    node_id: str,
    req: LanguageChatRequest,
    conn: DbConn,
    current_user: CurrentUserDep,
    quota_guard: QuotaGuardDep,
) -> LanguageChatResponse:
    course_row, node_row = _load_course_and_node(conn, course_id, node_id, user_id=current_user.id)
    preferred_provider = _profile_ai_provider(conn, user_id=current_user.id)
    conn.commit()
    with quota_guard.consume(
        user=current_user,
        action="language_chat",
        course_id=str(course_row["id"]),
        node_id=node_id,
    ) as reservation:
        result = run_language_practice_chat_with_ai(
            course_title=course_row["title"],
            node_title=node_row["title"],
            node_summary=node_row["summary"] or "",
            story_script=node_row["story_script"] or "",
            message=req.message,
            history=req.history,
            missions=req.missions,
            turn_index=req.turn_index,
            start=req.start,
            finish=req.finish,
            preferred_provider=preferred_provider,
            mode=req.mode,
        )
        reservation.note_provider(str(result.get("provider") or ""))
    return LanguageChatResponse.model_validate(result)



class OralExamRegisterRequest(BaseModel):
    score_10: float = Field(..., ge=1.0, le=10.0)
    cooldown_mode: str | None = None


class OralExamRegisterResponse(BaseModel):
    score: float
    passed: bool
    counted_mastery: bool
    progress: NodeProgress
    demoted: bool = False
    demotion_warning: bool = False


@router.post(
    "/study/{course_id}/{node_id}/oral-exam/register",
    response_model=OralExamRegisterResponse,
)
def post_register_oral_exam(
    course_id: str,
    node_id: str,
    req: OralExamRegisterRequest,
    conn: DbConn,
    current_user: CurrentUserDep,
) -> OralExamRegisterResponse:
    """Registra el resultado de la simulacion oral exam_3parts como intento valido del nodo (>= 7.0 cuenta)."""
    course_row, _node_row = _load_course_and_node(conn, course_id, node_id, user_id=current_user.id)
    real_course_id = str(course_row["id"])

    ensure_user_profile(conn, current_user.id, display_name=current_user.display_name)
    prof_row = conn.execute(
        "SELECT cooldown_mode FROM user_profile WHERE user_id = ?;",
        (current_user.id,),
    ).fetchone()
    cooldown_mode = req.cooldown_mode or (prof_row["cooldown_mode"] if prof_row else "semester")

    conn.execute(
        """
        INSERT INTO node_progress (
            user_id, course_id, node_id, mastery_level, next_review_at, training_reps, best_score, consecutive_fails
        )
        VALUES (?, ?, ?, 0, NULL, 0, 0, 0)
        ON CONFLICT(user_id, course_id, node_id) DO NOTHING;
        """,
        (current_user.id, real_course_id, node_id),
    )
    prog_row = conn.execute(
        "SELECT * FROM node_progress WHERE user_id = ? AND course_id = ? AND node_id = ?;",
        (current_user.id, real_course_id, node_id),
    ).fetchone()
    assert prog_row is not None
    prog_keys = set(prog_row.keys())
    current_fails = int(prog_row["consecutive_fails"]) if "consecutive_fails" in prog_keys else 0

    now = datetime.now(UTC)
    result = apply_evaluation(
        mastery_level=int(prog_row["mastery_level"]),
        training_reps=int(prog_row["training_reps"]),
        best_score=float(prog_row["best_score"]),
        next_review_at=_parse_iso(prog_row["next_review_at"]),
        score=float(req.score_10),
        cooldown_mode=cooldown_mode,
        now=now,
        consecutive_fails=current_fails,
    )
    now_iso = _format_iso(now)
    next_review_iso = _format_iso(result.next_review_at)

    conn.execute(
        """
        UPDATE node_progress
        SET mastery_level = ?, next_review_at = ?, training_reps = ?, best_score = ?,
            last_score = ?, last_practiced_at = ?, consecutive_fails = ?
        WHERE user_id = ? AND course_id = ? AND node_id = ?;
        """,
        (
            result.mastery_level,
            next_review_iso,
            result.training_reps,
            result.best_score,
            result.score,
            now_iso,
            result.consecutive_fails,
            current_user.id,
            real_course_id,
            node_id,
        ),
    )
    conn.execute(
        """
        INSERT INTO evaluation_attempts (
            user_id, course_id, node_id, answers_json, score, passed, counted_mastery, feedback_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            current_user.id,
            real_course_id,
            node_id,
            json.dumps(["[oral_exam_3parts]"], ensure_ascii=False),
            result.score,
            1 if result.passed else 0,
            1 if result.counted_mastery else 0,
            json.dumps([{"source": "oral_exam_3parts", "score_10": req.score_10}], ensure_ascii=False),
            now_iso,
        ),
    )
    conn.commit()

    return OralExamRegisterResponse(
        score=result.score,
        passed=result.passed,
        counted_mastery=result.counted_mastery,
        progress=NodeProgress(
            node_id=node_id,
            mastery_level=result.mastery_level,
            next_review_at=next_review_iso,
            training_reps=result.training_reps,
            best_score=result.best_score,
            last_score=result.score,
            last_practiced_at=now_iso,
            consecutive_fails=result.consecutive_fails,
        ),
        demoted=result.demoted,
        demotion_warning=result.demotion_warning,
    )
