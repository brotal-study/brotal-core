"""Tests v1.5.5: pulido de estudio de idiomas (dedupe, find_error, translate, dictation, oral exam)."""
from __future__ import annotations

import json
import sqlite3

from fastapi.testclient import TestClient

from app.config import db_path, fixtures_dir
from app.services.ai_router import (
    dedupe_eval_prompts_by_id_readonly,
    finalize_eval_prompts,
    normalize_language_interaction_data,
    normalize_prompt_text,
    sanitize_translate_question,
    strip_question_numbering,
)

COURSE = "cl-pucv-inf2324-ccna1"
NODE = "B1-P2"


def _install(client: TestClient) -> None:
    pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    assert client.post("/api/v1/courses/install-pack", json=pack).status_code == 200


def test_dedupe_by_normalized_text_and_numbering_strip() -> None:
    assert strip_question_numbering("5. Translate this") == "Translate this"
    assert strip_question_numbering("  2) Hola") == "Hola"
    assert normalize_prompt_text("1. What's your NAME?") == normalize_prompt_text("what s your name")

    prompts = [
        {"id": "q1", "question": "What is your name?", "challenge_type": "speaking_prompt"},
        {"id": "q2", "question": "3. what is your name", "challenge_type": "speaking_prompt"},
        {"id": "q1", "question": "Describe your house.", "challenge_type": "speaking_prompt"},
    ]
    out = finalize_eval_prompts(prompts)
    assert len(out) == 2
    assert len({p["id"] for p in out}) == 2
    assert all(not p["question"][0].isdigit() for p in out)


def test_read_time_dedupe_ids_is_non_destructive() -> None:
    legacy = [{"id": "q1", "question": "a"}, {"id": "q1", "question": "b"}]
    out = dedupe_eval_prompts_by_id_readonly(legacy)
    assert len({p["id"] for p in out}) == 2
    assert legacy[1]["id"] == "q1"


def test_tree_dedupes_legacy_colliding_ids(client: TestClient) -> None:
    _install(client)
    conn = sqlite3.connect(db_path())
    conn.execute(
        "UPDATE course_nodes SET eval_prompts_json = ? WHERE course_id = ? AND id = ?;",
        (
            json.dumps(
                [
                    {"id": "q1", "question": "uno", "rubric_points": ["x"]},
                    {"id": "q1", "question": "dos", "rubric_points": ["y"]},
                ]
            ),
            COURSE,
            NODE,
        ),
    )
    conn.commit()
    conn.close()
    tree = client.get(f"/api/v1/courses/{COURSE}/tree").json()
    node = next(n for n in tree["nodes"] if n["id"] == NODE)
    ids = [p["id"] for p in node["eval_prompts"]]
    assert len(ids) == 2 and len(set(ids)) == 2
    conn = sqlite3.connect(db_path())
    raw = conn.execute(
        "SELECT eval_prompts_json FROM course_nodes WHERE course_id = ? AND id = ?;", (COURSE, NODE)
    ).fetchone()[0]
    conn.close()
    assert [p["id"] for p in json.loads(raw)] == ["q1", "q1"]


def test_find_error_allow_no_error_forced_true() -> None:
    data = normalize_language_interaction_data(
        "find_error",
        {
            "sentence": "She don't study English today",
            "tokens": ["She", "don't", "study", "English", "today"],
            "allow_no_error": False,
            "error_token": "don't",
            "correction": "doesn't",
        },
    )
    assert data is not None
    assert data["allow_no_error"] is True
    assert normalize_language_interaction_data("find_error", None)["allow_no_error"] is True  # type: ignore[index]


def test_translate_guardrail_requires_spanish_source() -> None:
    bad = sanitize_translate_question("Translate: 'I study English every afternoon.'")
    assert "I study English" not in bad
    assert bad.startswith("Traduce al inglés")
    ok = "Traduce al inglés: \"Estudio inglés todas las tardes.\""
    assert sanitize_translate_question(ok) == ok


def test_dictation_vocab_hints_and_speaking_question_es_preserved() -> None:
    di = normalize_language_interaction_data(
        "dictation",
        {
            "audio_text": "My roommate studies here.",
            "accent": "us",
            "hint_es": "Escucha",
            "vocab_hints": ["roommate", " ", 5, "a", "b", "c"],
        },
    )
    assert di is not None
    assert di["vocab_hints"] == ["roommate", "5", "a"]
    no_hints = normalize_language_interaction_data(
        "dictation", {"audio_text": "My roommate studies here.", "vocab_hints": "bad"}
    )
    assert no_hints is not None and "vocab_hints" not in no_hints

    sp = normalize_language_interaction_data(
        "speaking_prompt", {"question_es": "  ¿Cómo es tu rutina?  "}
    )
    assert sp == {"question_es": "¿Cómo es tu rutina?"}
    assert normalize_language_interaction_data("speaking_prompt", None) is None


def test_oral_exam_registers_progress(client: TestClient) -> None:
    _install(client)
    url = f"/api/v1/study/{COURSE}/{NODE}/oral-exam/register"

    low = client.post(url, json={"score_10": 5.0})
    assert low.status_code == 200
    d = low.json()
    assert d["passed"] is False and d["counted_mastery"] is False
    assert d["progress"]["mastery_level"] == 0
    assert d["progress"]["consecutive_fails"] == 1

    ok = client.post(url, json={"score_10": 8.5})
    assert ok.status_code == 200
    d = ok.json()
    assert d["passed"] is True and d["counted_mastery"] is True
    assert d["progress"]["mastery_level"] == 1
    assert d["progress"]["best_score"] == 8.5
    assert d["progress"]["consecutive_fails"] == 0

    assert client.post(url, json={"score_10": 0.5}).status_code == 422
    assert client.post(f"/api/v1/study/{COURSE}/NOPE/oral-exam/register", json={"score_10": 8}).status_code == 404
