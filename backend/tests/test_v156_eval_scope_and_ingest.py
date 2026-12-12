"""Tests de regresion v1.5.6 para los 6 bugs de auditoria (alcance, sync, R, replace/append, fallbacks)."""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import db_path
from app.schemas.pack import EvalPrompt
from app.services import ai_router
from app.services.ai_router import AiCompletion
from app.services.ingest import (
    ExtractedChunk,
    _audit_and_guard_node_scope,
    _fallback_nodes_from_chunks,
    _generate_nodes_with_ai,
    detect_engine_type,
)

# ---------------------------------------------------------------------------
# Bug 1: Alcance estricto en evaluate_with_ai, regenerate_questions_with_ai,
#        day_check, practice con parent_ids e ingesta
# ---------------------------------------------------------------------------


def test_bug1_evaluate_with_ai_keeps_long_story_and_enforces_strict_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, str]] = []

    def fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured.clear()
        captured.extend(messages)
        return AiCompletion(
            text=json.dumps(
                {
                    "score": 8.5,
                    "covered_points": ["q1::0"],
                    "imprecisions": [],
                    "re_explanation": "",
                    "routing_suggestion": "Buen trabajo.",
                    "prompt_reviews": [
                        {
                            "prompt_id": "q1",
                            "status": "passed",
                            "diagnosis": "Correcto.",
                            "code_fixes": [],
                            "corrected_solution": None,
                        }
                    ],
                }
            ),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_chat)

    long_story = ("Explicacion detallada de possessive adjectives my/your/his/her. " * 75) + "MARCADOR_FINAL_5000"
    assert len(long_story) > 4500

    ai_router.evaluate_with_ai(
        node_title="Possessive Adjectives",
        story_script=long_story,
        eval_prompts=[
            {
                "id": "q1",
                "question": "Complete: ___ book is on the table (de ella).",
                "rubric_points": ["Usa el posesivo her correctamente"],
                "challenge_type": "fill_blank",
                "language": "en",
            }
        ],
        answers_by_prompt={"q1": "Her book is on the table."},
        engine_type="language_studio",
    )

    sys_msg = captured[0]["content"]
    user_payload = json.loads(captured[1]["content"])

    assert "MARCADOR_FINAL_5000" in user_payload["reference_story"]
    assert "REGLA DE ALCANCE ESTRICTO" in sys_msg
    assert "PROHIBIDO" in sys_msg
    assert "reference_story" in sys_msg
    # No debe exigir el checklist global completo como obligatorio para cualquier nodo
    assert "PROHIBIDO exigir o penalizar reglas ajenas como `quantifiers`" in sys_msg

    # Tambien verificar code_lab: no exige globalmente JOIN/try-catch cuando el nodo es basico
    ai_router.evaluate_with_ai(
        node_title="Variables y Bucles Basicos",
        story_script="En Python un ciclo for itera sobre una lista simple.",
        eval_prompts=[
            {
                "id": "q1",
                "question": "Imprime los elementos de una lista.",
                "rubric_points": ["Usa ciclo for en Python"],
                "challenge_type": "implement",
                "language": "python",
            }
        ],
        answers_by_prompt={"q1": "for x in nums:\n    print(x)"},
        engine_type="code_lab",
    )
    code_sys = captured[0]["content"]
    assert "REGLA DE ALCANCE ESTRICTO" in code_sys
    assert "PROHIBIDO exigir o penalizar construcciones avanzadas o ajenas al nodo" in code_sys


def test_bug1_regenerate_questions_no_1500_truncation_and_strict_expand_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, str]] = []

    def fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured.clear()
        captured.extend(messages)
        return AiCompletion(
            text=json.dumps(
                {
                    "eval_prompts": [
                        {
                            "id": f"q{i}",
                            "question": f"Pregunta aplicada {i} sobre posesivos.",
                            "rubric_points": ["Usa my/your/his/her correctamente"],
                            "challenge_type": "translate",
                            "language": "en",
                            "starter_code": None,
                        }
                        for i in range(1, 5)
                    ]
                }
            ),
            provider="groq",
            model="llama-3.3-70b-versatile",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_chat)

    long_story = ("Regla de possessive adjectives en ingles universitario. " * 60) + "MARCADOR_HISTORIA_3200"
    assert len(long_story) > 3000

    for lvl in (1, 2):
        ai_router.regenerate_questions_with_ai(
            course_title="Ingles 1",
            world_metaphor="Campus",
            node_title="Possessive Adjectives",
            node_summary="Uso de my, your, his, her, our, their",
            story_script=long_story,
            eval_prompts=[
                {
                    "id": "q1",
                    "question": "Traduce: Su libro es azul.",
                    "rubric_points": ["Usa his/her"],
                    "challenge_type": "translate",
                    "language": "en",
                }
            ],
            engine_type="language_studio",
            branch="theory",
            difficulty_level=lvl,
        )
        sys_msg = captured[0]["content"]
        user_payload = json.loads(captured[1]["content"])
        assert "MARCADOR_HISTORIA_3200" in user_payload["story_script"]
        assert "PROHIBIDO" in sys_msg
        assert "story_script" in sys_msg


def test_bug1_day_check_generate_and_evaluate_include_reference_story_and_scope(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_story = ("Regla explicada en detalle sobre busqueda heuristica A*. " * 25) + "CLAVE_DAY_CHECK_1400"
    assert 1200 < len(long_story) < 2000

    pack = {
        "schema_version": "1.0",
        "id": "local-ia-dc",
        "course_code": "INF3233",
        "title": "Inteligencia Artificial",
        "language": "es",
        "engine_type": "concept_tree",
        "metadata": {
            "university_id": "local",
            "career_ids": [],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
        },
        "nodes": [
            {
                "id": "T1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Bloque 1",
                "title": "Busqueda A*",
                "summary": "Funcion f(n)=g(n)+h(n) y admisibilidad",
                "story_script": long_story,
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Define f(n) en A*.",
                        "rubric_points": ["Define g(n) y h(n)", "Explica admisibilidad"],
                    }
                ],
            }
        ],
    }
    assert client.post("/api/v1/courses/install-pack", json=pack).status_code == 200

    gen_captured: list[dict[str, str]] = []

    def fake_gen_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        gen_captured.clear()
        gen_captured.extend(messages)
        return AiCompletion(
            text=json.dumps(
                {
                    "questions": [
                        {
                            "id": f"dc{i}",
                            "node_id": "T1",
                            "node_title": "Busqueda A*",
                            "question": f"Pregunta {i} sobre A*",
                            "challenge_type": "concept",
                            "rubric_points": ["Explica f(n)=g(n)+h(n)", "Admisibilidad"],
                        }
                        for i in range(1, 5)
                    ]
                }
            ),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_gen_chat)
    gen_res = client.post(
        "/api/v1/courses/INF3233/exam-route/day-check",
        json={"node_ids": ["T1"], "day_label": "Dia 1"},
    )
    assert gen_res.status_code == 200
    assert "ALCANCE ESTRICTO" in gen_captured[0]["content"]
    gen_user = json.loads(gen_captured[1]["content"])
    assert "CLAVE_DAY_CHECK_1400" in gen_user["nodes"][0]["story_script"]

    eval_captured: list[dict[str, str]] = []

    def fake_eval_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        eval_captured.clear()
        eval_captured.extend(messages)
        return AiCompletion(
            text=json.dumps(
                {
                    "score": 8.5,
                    "summary": "Buen dominio.",
                    "weak_nodes": [],
                    "recommend_extra_round": True,
                }
            ),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_eval_chat)
    ev_res = client.post(
        "/api/v1/courses/INF3233/exam-route/day-check/evaluate",
        json={
            "day_label": "Dia 1",
            "questions": gen_res.json()["questions"],
            "answers": [{"prompt_id": q["id"], "text": "f(n)=g(n)+h(n) con h admisible"} for q in gen_res.json()["questions"]],
        },
    )
    assert ev_res.status_code == 200
    assert "ALCANCE ESTRICTO" in eval_captured[0]["content"]
    eval_user = json.loads(eval_captured[1]["content"])
    assert "CLAVE_DAY_CHECK_1400" in eval_user["items"][0]["reference_story"]


def test_bug1_practice_node_evaluation_attaches_parent_story_scripts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pack = {
        "schema_version": "1.0",
        "id": "local-practice-scope",
        "course_code": "PRAC101",
        "title": "Taller Integrado",
        "language": "es",
        "engine_type": "concept_tree",
        "metadata": {
            "university_id": "local",
            "career_ids": [],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
        },
        "nodes": [
            {
                "id": "T1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Bloque 1",
                "title": "Busqueda BFS",
                "summary": "Cola FIFO",
                "story_script": "BFS explora por niveles usando una cola FIFO. TOKEN_PADRE_T1.",
                "eval_prompts": [{"id": "q1", "question": "Define BFS", "rubric_points": ["Cola FIFO"]}],
            },
            {
                "id": "T2",
                "parent_ids": ["T1"],
                "branch": "theory",
                "block": "Bloque 1",
                "title": "Busqueda DFS",
                "summary": "Pila LIFO",
                "story_script": "DFS profundiza primero usando una pila LIFO. TOKEN_PADRE_T2.",
                "eval_prompts": [{"id": "q1", "question": "Define DFS", "rubric_points": ["Pila LIFO"]}],
            },
            {
                "id": "P1",
                "parent_ids": ["T1", "T2"],
                "branch": "practice",
                "block": "Practica",
                "title": "Taller Busquedas",
                "summary": "Integra BFS y DFS",
                "story_script": "Briefing corto del taller integrador. TOKEN_BRIEFING_P1.",
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Compara BFS y DFS",
                        "rubric_points": ["BFS usa cola FIFO", "DFS usa pila LIFO"],
                    }
                ],
            },
        ],
    }
    assert client.post("/api/v1/courses/install-pack", json=pack).status_code == 200

    captured_stories: list[str] = []

    def fake_eval_with_ai(**kwargs: Any) -> dict[str, Any]:
        captured_stories.append(str(kwargs.get("story_script") or ""))
        return {
            "score": 8.0,
            "covered_points": ["q1::0", "q1::1"],
            "imprecisions": [],
            "re_explanation": None,
            "prompt_reviews": [
                {
                    "prompt_id": "q1",
                    "status": "passed",
                    "diagnosis": "Bien.",
                    "code_fixes": [],
                    "corrected_solution": None,
                }
            ],
            "routing_suggestion": "Avanza.",
            "provider": "gemini",
            "model": "gemini-3.1-flash-lite",
        }

    from app.routers import study as study_router

    monkeypatch.setattr(study_router, "evaluate_with_ai", fake_eval_with_ai)
    res = client.post(
        "/api/v1/study/PRAC101/P1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "BFS usa FIFO y DFS usa LIFO"}]},
    )
    assert res.status_code == 200
    assert len(captured_stories) == 1
    ctx = captured_stories[0]
    assert "TOKEN_BRIEFING_P1" in ctx
    assert "TOKEN_PADRE_T1" in ctx
    assert "TOKEN_PADRE_T2" in ctx


def test_bug1_ingest_scope_contract_and_post_generation_leak_guard() -> None:
    # Nodo theory de posesivos con 1 pregunta valida + 1 pregunta fugada de quantifiers
    nodes = [
        {
            "id": "T1",
            "parent_ids": [],
            "branch": "theory",
            "title": "Possessive Adjectives",
            "summary": "Uso de my, your, his, her, our, their",
            "story_script": "En esta unidad estudiamos los **possessive adjectives** (my, your, his, her, our, their) antes de sustantivos.",
            "eval_prompts": [
                {
                    "id": "q1",
                    "question": "Translate: Su mochila esta en la silla.",
                    "rubric_points": ["Usa possessive adjective his/her"],
                    "challenge_type": "translate",
                    "language": "en",
                },
                {
                    "id": "q2",
                    "question": "Complete with quantifiers (how much / how many) for uncountable nouns.",
                    "rubric_points": ["Distingue countable vs uncountable con quantifiers"],
                    "challenge_type": "fill_blank",
                    "language": "en",
                },
            ],
        }
    ]
    warnings = _audit_and_guard_node_scope(nodes, engine_type="language_studio")
    assert len(warnings) == 1
    assert "quantifiers/contables" in warnings[0]
    assert len(nodes[0]["eval_prompts"]) == 1
    assert nodes[0]["eval_prompts"][0]["id"] == "q1"
    assert "mochila" in nodes[0]["eval_prompts"][0]["question"]

    # En nodo practice, si un parent_id enseña JOIN, NO debe reportarse fuga
    sql_nodes = [
        {
            "id": "T1",
            "parent_ids": [],
            "branch": "theory",
            "title": "Consultas con INNER JOIN",
            "summary": "Union de tablas",
            "story_script": "Para combinar dos tablas usamos **INNER JOIN** indicando la condicion ON.",
            "eval_prompts": [
                {
                    "id": "q1",
                    "question": "Escribe un INNER JOIN entre clientes y pedidos.",
                    "rubric_points": ["Usa INNER JOIN con ON"],
                    "challenge_type": "implement",
                    "language": "sql",
                }
            ],
        },
        {
            "id": "P1",
            "parent_ids": ["T1"],
            "branch": "practice",
            "title": "Taller SQL",
            "summary": "Practica integrada",
            "story_script": "Briefing breve del taller practico.",
            "eval_prompts": [
                {
                    "id": "q1",
                    "question": "Resuelve el cruce usando INNER JOIN ON.",
                    "rubric_points": ["Aplica INNER JOIN correctamente"],
                    "challenge_type": "implement",
                    "language": "sql",
                }
            ],
        },
    ]
    assert _audit_and_guard_node_scope(sql_nodes, engine_type="code_lab") == []


# ---------------------------------------------------------------------------
# Bug 2: EvaluateResponse con questions_upgraded=True devuelve updated_eval_prompts
# ---------------------------------------------------------------------------


def test_bug2_evaluate_returns_updated_eval_prompts_on_upgrade_and_demotion(client: TestClient) -> None:
    pack = {
        "schema_version": "1.0",
        "id": "local-sync-test",
        "course_code": "SYNC101",
        "title": "Sincronizacion Eval",
        "language": "es",
        "engine_type": "concept_tree",
        "metadata": {
            "university_id": "local",
            "career_ids": [],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
        },
        "nodes": [
            {
                "id": "N1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Bloque 1",
                "title": "Maquina de Estados",
                "summary": "Estados y transiciones",
                "story_script": "Una maquina de estados finita define estados, alfabeto y funcion de transicion.",
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Pregunta inicial nivel 0",
                        "rubric_points": ["Define estados y transiciones"],
                    }
                ],
            }
        ],
    }
    assert client.post("/api/v1/courses/install-pack", json=pack).status_code == 200

    # 1. Aprobar 0/3 -> 1/3: questions_upgraded=True y updated_eval_prompts sincronizado con SQLite
    ev_up = client.post(
        "/api/v1/study/SYNC101/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Estados y transiciones"}], "score": 9.0},
    )
    assert ev_up.status_code == 200
    body_up = ev_up.json()
    assert body_up["questions_upgraded"] is True
    assert isinstance(body_up["updated_eval_prompts"], list)
    assert len(body_up["updated_eval_prompts"]) >= 3  # Nivel 1/3 genera 3..4 preguntas

    tree_after_up = client.get("/api/v1/courses/SYNC101/tree").json()
    db_prompts_lvl1 = tree_after_up["nodes"][0]["eval_prompts"]
    assert body_up["updated_eval_prompts"] == db_prompts_lvl1

    # 2. Repeticion en cooldown sin cambio de nivel: questions_upgraded=False, updated_eval_prompts=None
    ev_rep = client.post(
        "/api/v1/study/SYNC101/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Practica"}], "score": 8.5},
    )
    assert ev_rep.status_code == 200
    body_rep = ev_rep.json()
    assert body_rep["questions_upgraded"] is False
    assert body_rep["updated_eval_prompts"] is None

    # 3. Dos fallos seguidos en 1/3 -> degrada a 0/3 y devuelve las preguntas degradadas
    ev_f1 = client.post(
        "/api/v1/study/SYNC101/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Mal 1"}], "score": 4.0},
    )
    assert ev_f1.status_code == 200
    assert ev_f1.json()["questions_upgraded"] is False

    ev_f2 = client.post(
        "/api/v1/study/SYNC101/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Mal 2"}], "score": 3.5},
    )
    assert ev_f2.status_code == 200
    body_dem = ev_f2.json()
    assert body_dem["demoted"] is True
    assert body_dem["questions_upgraded"] is True
    assert isinstance(body_dem["updated_eval_prompts"], list)
    tree_after_dem = client.get("/api/v1/courses/SYNC101/tree").json()
    assert body_dem["updated_eval_prompts"] == tree_after_dem["nodes"][0]["eval_prompts"]


# ---------------------------------------------------------------------------
# Bug 3: Lenguaje "r" en code_lab + NO inyectar procesar_registros/acumular
#        en nodos teoricos conceptuales
# ---------------------------------------------------------------------------


def test_bug3_r_language_detection_schema_ingest_and_regeneration(client: TestClient) -> None:
    r_chunks = [
        ExtractedChunk(
            source_file="01_intro_r.md",
            section_title="Simulacion Monte Carlo y data.frame en R",
            content=(
                "```r\n"
                "set.seed(123)\n"
                "x <- rnorm(100, mean = 50, sd = 10)\n"
                "df <- data.frame(id = 1:100, valor = x)\n"
                "summary(df$valor)\n"
                "ggplot(df, aes(x = valor)) + geom_histogram()\n"
                "```"
            ),
        )
    ]
    # Ramo de programacion en R puro -> code_lab + r (INF2121 Estadistica Computacional ahora entra a math_lab + r)
    assert detect_engine_type("RPROG101", "Programación Aplicada en R", r_chunks) == ("code_lab", "r")
    assert detect_engine_type("INF2121", "Estadística Computacional con R", r_chunks) == ("math_lab", "r")

    # Validacion Pydantic de EvalPrompt con language='r' y alias 'rlang'
    p_r = EvalPrompt.model_validate(
        {
            "id": "q1",
            "question": "Calcula la media omitiendo NA.",
            "rubric_points": ["Usa na.rm = TRUE"],
            "challenge_type": "debug",
            "language": "r",
            "starter_code": "x <- c(1, NA, 3)\nmean(x)",
        }
    )
    assert p_r.language == "r"
    p_alias = EvalPrompt.model_validate(
        {
            "id": "q2",
            "question": "Grafica con ggplot.",
            "rubric_points": ["Usa aes()"],
            "challenge_type": "implement",
            "language": "rlang",
        }
    )
    assert p_alias.language == "r"

    # Ingesta completa de ramo de programacion R offline -> engine code_lab, language r, sin codigo Java
    r_notes = (
        b"# Vectores, Data Frames y Distribuciones en R\n"
        b"```r\nset.seed(10)\nmuestra <- rnorm(50, mean = 12, sd = 3)\n"
        b"df <- data.frame(x = muestra)\nsummary(df$x)\n```\n\n"
        b"# Visualizacion con ggplot2\n"
        b"```r\nlibrary(ggplot2)\nggplot(df, aes(x = x)) + geom_boxplot()\n```\n"
    )
    res = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "RPROG101",
            "title": "Programación Aplicada en R",
            "mode": "replace",
        },
        files=[("files", ("programacion_r.md", r_notes, "text/markdown"))],
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["engine_type"] == "code_lab"
    assert body["detected_language"] == "r"

    tree = client.get("/api/v1/courses/RPROG101/tree").json()
    all_prompts = [p for n in tree["nodes"] for p in n["eval_prompts"]]
    assert any(p["language"] == "r" for p in all_prompts)
    assert all(p["language"] != "java" for p in all_prompts)
    for p in all_prompts:
        if p.get("starter_code"):
            assert "public class" not in p["starter_code"]

    # Regenerar preguntas conserva lenguaje R y produce codigo R alternativo
    first_node = tree["nodes"][0]
    regen = client.post(f"/api/v1/study/RPROG101/{first_node['id']}/regenerate-questions")
    assert regen.status_code == 200
    regen_prompts = regen.json()["eval_prompts"]
    assert all(p["language"] == "r" for p in regen_prompts)
    for p in regen_prompts:
        if p.get("starter_code"):
            assert "public class" not in p["starter_code"]


def test_bug3_code_lab_theory_nodes_not_overwritten_with_generic_fallback_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Cuando el LLM entrega nodos theory puramente conceptuales en un ramo code_lab (Python),
    # NO debe sobreescribir ni inyectar procesar_registros / acumular / ComponenteBase.
    captured_sys: list[str] = []

    def fake_ai(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured_sys.append(messages[0]["content"])
        nodes = [
            {
                "id": f"T{i}",
                "parent_ids": [] if i in (1, 3) else [f"T{i - 1}"],
                "branch": "theory",
                "block": f"Bloque {1 if i <= 2 else 2}",
                "title": f"Teoria de Agentes {i}",
                "summary": f"Fundamento conceptual {i}",
                "story_script": f"Un **agente racional** percibe su entorno y maximiza su **medida de rendimiento** (tema {i}).",
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": f"Explica el modelo PEAS para el agente {i}.",
                        "rubric_points": ["Identifica Performance, Environment, Actuators y Sensors"],
                        "challenge_type": "concept",
                        "language": "python",
                        "starter_code": None,
                    },
                    {
                        "id": "q2",
                        "question": f"Distingue un entorno determinista de uno estocastico ({i}).",
                        "rubric_points": ["Contrasta transiciones predecibles vs aleatorias"],
                        "challenge_type": "concept",
                        "language": "python",
                        "starter_code": None,
                    },
                ],
            }
            for i in range(1, 6)
        ]
        nodes.append(
            {
                "id": "P1",
                "parent_ids": ["T1", "T3"],
                "branch": "practice",
                "block": "Practica",
                "title": "Taller Agentes",
                "summary": "Caso aplicado",
                "story_script": "Briefing corto del taller sobre agentes racionales.",
                "eval_prompts": [
                    {
                        "id": f"q{k}",
                        "question": f"Caso {k}: clasifica el entorno del agente.",
                        "rubric_points": ["Justifica observabilidad y determinismo"],
                        "challenge_type": "concept",
                        "language": "python",
                        "starter_code": None,
                    }
                    for k in range(1, 7)
                ],
            }
        )
        return AiCompletion(
            text=json.dumps({"nodes": nodes}, ensure_ascii=False),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_ai)
    chunks = [
        ExtractedChunk("ia_teoria.md", "Agentes Racionales", "Definicion formal de agente racional y entorno PEAS.")
    ]
    nodes, provider = _generate_nodes_with_ai(
        course_code="INF3233",
        course_title="Inteligencia Artificial en Python",
        world_metaphor="Lab IA",
        chunks=chunks,
        engine_type="code_lab",
        default_language="python",
    )
    assert provider == "gemini"
    serialized = json.dumps(nodes, ensure_ascii=False)
    assert "procesar_registros" not in serialized
    assert "acumular" not in serialized
    assert "ComponenteBase" not in serialized
    theory_nodes = [n for n in nodes if n["branch"] == "theory"]
    assert all(len(n["eval_prompts"]) == 2 for n in theory_nodes)
    assert all(p["challenge_type"] == "concept" for n in theory_nodes for p in n["eval_prompts"])
    # Verificar contrato de alcance en el prompt de ingesta (ESTE nodo / parent_ids, no "en el arbol")
    assert "story_script` de ESTE nodo" in captured_sys[0]
    assert "no aparezcan en el arbol" not in captured_sys[0]

    # Tambien verificar que el fallback offline sobre chunks puramente conceptuales en code_lab
    # no inyecta procesar_registros / acumular / ComponenteBase en nodos theory
    fb_nodes = _fallback_nodes_from_chunks(
        course_title="Inteligencia Artificial en Python",
        world_metaphor="Lab IA",
        chunks=[
            ExtractedChunk("01_agentes.md", "Agentes Racionales", "Un agente racional maximiza su medida de rendimiento."),
            ExtractedChunk("02_entornos.md", "Tipos de Entornos", "Los entornos pueden ser observables, deterministas y episódicos."),
        ],
        engine_type="code_lab",
        default_language="python",
    )
    fb_serialized = json.dumps(fb_nodes, ensure_ascii=False)
    assert "procesar_registros" not in fb_serialized
    assert "acumular" not in fb_serialized
    assert "ComponenteBase" not in fb_serialized
    assert all(
        p["challenge_type"] == "concept"
        for n in fb_nodes
        if n["branch"] == "theory"
        for p in n["eval_prompts"]
    )


# ---------------------------------------------------------------------------
# Bug 4 & Bug 5: replace limpia caches/progreso vs append preserva progreso
#                y preserva el lenguaje dominante del curso
# ---------------------------------------------------------------------------


def test_bug4_replace_clears_progress_and_caches_while_append_preserves_them(client: TestClient) -> None:
    initial_md = (
        b"# Unidad 1: Busqueda No Informada\n"
        b"BFS y DFS exploran grafos de estados sin heuristica.\n\n"
        b"# Unidad 2: Busqueda Heuristica\n"
        b"A* usa f(n) = g(n) + h(n) con heuristicas admisibles.\n"
    )
    r1 = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "INF3233", "title": "Inteligencia Artificial", "mode": "replace"},
        files=[("files", ("u1_ia.md", initial_md, "text/markdown"))],
    )
    assert r1.status_code == 200, r1.text
    cid = r1.json()["course_id"]

    # Avanzar progreso de N1 y poblar caches derivados (storyboard, cinema_reel, exam_route)
    ev = client.post(
        f"/api/v1/study/{cid}/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta completa"}], "score": 9.2},
    )
    assert ev.status_code == 200
    assert ev.json()["progress"]["mastery_level"] == 1

    with sqlite3.connect(str(db_path())) as conn:
        conn.execute(
            "INSERT INTO node_storyboards (course_id, node_id, variant, storyboard_json, provider) VALUES (?, 'N1', 'execution_trace', '{}', 'local_fallback');",
            (cid,),
        )
        conn.execute(
            "INSERT INTO node_cinema_reels (course_id, node_id, reel_json, provider) VALUES (?, 'N1', '{}', 'local_fallback');",
            (cid,),
        )
        conn.execute(
            "INSERT INTO exam_routes (course_id, exam_date, hours_per_day, route_json, provider) VALUES (?, '2026-12-20', 3.0, '{}', 'local_fallback');",
            (cid,),
        )
        conn.commit()

    # 1. mode='append': conserva progreso y caches existentes
    extra_md = b"# Unidad 3: Satisfaccion de Restricciones\nBacktracking y consistencia de arcos AC-3.\n"
    r_app = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "INF3233", "title": "Inteligencia Artificial", "mode": "append"},
        files=[("files", ("u3_csp.md", extra_md, "text/markdown"))],
    )
    assert r_app.status_code == 200, r_app.text
    tree_app = client.get(f"/api/v1/courses/{cid}/tree").json()
    assert tree_app["progress"]["N1"]["mastery_level"] == 1
    assert tree_app["progress"]["N1"]["best_score"] == 9.2

    with sqlite3.connect(str(db_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM node_storyboards WHERE course_id = ?;", (cid,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM node_cinema_reels WHERE course_id = ?;", (cid,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM exam_routes WHERE course_id = ?;", (cid,)).fetchone()[0] == 1

    # 2. mode='replace': reinicia node_progress aunque se repita N1 y limpia storyboards, cinema_reels y exam_routes
    new_md = (
        b"# Nuevo Temario: Redes Neuronales\n"
        b"Perceptron multicapa y retropropagacion del error por gradiente descendente.\n\n"
        b"# Regularizacion y Validacion\n"
        b"Dropout, L2 y validacion cruzada previenen sobreajuste.\n"
    )
    r_rep = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "INF3233", "title": "Inteligencia Artificial", "mode": "replace"},
        files=[("files", ("nuevo_temario.md", new_md, "text/markdown"))],
    )
    assert r_rep.status_code == 200, r_rep.text
    tree_rep = client.get(f"/api/v1/courses/{cid}/tree").json()
    assert "N1" in tree_rep["progress"]
    assert tree_rep["progress"]["N1"]["mastery_level"] == 0
    assert tree_rep["progress"]["N1"]["best_score"] == 0.0
    assert tree_rep["progress"]["N1"]["training_reps"] == 0

    with sqlite3.connect(str(db_path())) as conn:
        assert conn.execute("SELECT COUNT(*) FROM node_storyboards WHERE course_id = ?;", (cid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM node_cinema_reels WHERE course_id = ?;", (cid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM exam_routes WHERE course_id = ?;", (cid,)).fetchone()[0] == 0


def test_bug5_append_preserves_non_java_language_in_python_r_and_legacy_sql(client: TestClient) -> None:
    # Caso A: Ramo Python + append con archivo puramente teorico (sin codigo) -> sigue siendo python (NO java)
    py_md = (
        b"# Funciones y Clases en Python\n"
        b"```python\ndef entrenar_modelo(datos):\n    return sum(datos) / len(datos)\n```\n"
    )
    r_py = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "PY301", "title": "Ciencia de Datos", "mode": "replace"},
        files=[("files", ("01_py.md", py_md, "text/markdown"))],
    )
    assert r_py.status_code == 200
    assert r_py.json()["engine_type"] == "code_lab"
    assert r_py.json()["detected_language"] == "python"

    theory_only_md = (
        b"# Etica y Sesgo Algoritmico\n"
        b"Los modelos entrenados con datos historicos sesgados pueden amplificar desigualdades sociales.\n\n"
        b"# Gobernanza de Datos\n"
        b"Auditoria, trazabilidad y explicabilidad son requisitos claves en sistemas productivos.\n"
    )
    r_py_app = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "PY301", "title": "Ciencia de Datos", "mode": "append", "engine_type": "auto"},
        files=[("files", ("02_etica.md", theory_only_md, "text/markdown"))],
    )
    assert r_py_app.status_code == 200
    assert r_py_app.json()["engine_type"] == "code_lab"
    assert r_py_app.json()["detected_language"] == "python"

    py_tree = client.get("/api/v1/courses/PY301/tree").json()
    appended_nodes = [n for n in py_tree["nodes"] if n["id"].startswith("A")]
    assert appended_nodes
    for n in appended_nodes:
        for p in n["eval_prompts"]:
            assert p["language"] != "java"

    # Caso B: Ramo R + append teorico -> sigue siendo 'r'
    r_md = (
        b"# Regresion Lineal en R\n"
        b"```r\ndf <- data.frame(x = rnorm(20), y = rnorm(20))\nmodelo <- lm(y ~ x, data = df)\nsummary(modelo)\n```\n"
    )
    r_init = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "INF2121", "title": "Estadística Computacional con R", "mode": "replace"},
        files=[("files", ("01_reg.md", r_md, "text/markdown"))],
    )
    assert r_init.status_code == 200
    assert r_init.json()["detected_language"] == "r"

    r_theory = b"# Supuestos de Gauss-Markov\nLinealidad, homocedasticidad e independencia de los errores.\n"
    r_app = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "INF2121", "title": "Estadística Computacional con R", "mode": "append"},
        files=[("files", ("02_teoria.md", r_theory, "text/markdown"))],
    )
    assert r_app.status_code == 200
    assert r_app.json()["detected_language"] == "r"

    # Caso C: Ramo legado con dominant_language=NULL en SQLite -> inferido desde eval_prompts_json ('sql')
    sql_md = (
        b"# Consultas Relacionales\n"
        b"SELECT id, nombre FROM alumnos WHERE activo = 1;\n"
    )
    r_sql = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "BD201", "title": "Modelamiento de Datos", "mode": "replace"},
        files=[("files", ("01_sql.md", sql_md, "text/markdown"))],
    )
    assert r_sql.status_code == 200
    sql_cid = r_sql.json()["course_id"]
    with sqlite3.connect(str(db_path())) as conn:
        conn.execute("UPDATE courses SET dominant_language = NULL WHERE id = ?;", (sql_cid,))
        conn.commit()

    r_sql_app = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "BD201", "title": "Modelamiento de Datos", "mode": "append"},
        files=[("files", ("02_norm.md", b"# Normalizacion\nPrimera, segunda y tercera forma normal.\n", "text/markdown"))],
    )
    assert r_sql_app.status_code == 200
    assert r_sql_app.json()["detected_language"] == "sql"


# ---------------------------------------------------------------------------
# Bug 6: Reporte honesto de fallbacks y logging explicito en multi-pasada
# ---------------------------------------------------------------------------


def test_bug6_multipass_reports_fallback_batches_warnings_and_honest_provider(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 12 archivos grandes (~90k chars) para activar multi-pasada (>= 3 lotes)
    files_payload: list[tuple[str, tuple[str, bytes, str]]] = []
    for f_idx in range(1, 13):
        sections = [
            f"## Unidad {f_idx:02d} Seccion {s_idx:02d}\n"
            + (
                f"Contenido conceptual de inteligencia artificial unidad {f_idx:02d} seccion {s_idx:02d} "
                "sobre heuristicas, planificacion clasica, logica proposicional y aprendizaje supervisado. "
                * 5
            )
            for s_idx in range(1, 11)
        ]
        files_payload.append(("files", (f"{f_idx:02d}_ia.md", "\n\n".join(sections).encode("utf-8"), "text/markdown")))

    call_count = 0

    def flaky_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return AiCompletion(
                text=json.dumps(
                    {
                        "nodes": [
                            {
                                "id": "B1_T1",
                                "parent_ids": [],
                                "branch": "theory",
                                "block": "Bloque 1",
                                "title": "Agentes y Entornos",
                                "summary": "Resumen B1_T1",
                                "story_script": "Un **agente racional** maximiza rendimiento esperado.",
                                "eval_prompts": [
                                    {
                                        "id": "q1",
                                        "question": "Explica racionalidad.",
                                        "rubric_points": ["Define medida de rendimiento"],
                                    }
                                ],
                            },
                            {
                                "id": "B1_P1",
                                "parent_ids": ["B1_T1"],
                                "branch": "practice",
                                "block": "Bloque 1 · Practica",
                                "title": "Taller Agentes",
                                "summary": "Practica B1",
                                "story_script": "Briefing corto del taller.",
                                "eval_prompts": [
                                    {
                                        "id": f"q{k}",
                                        "question": f"Caso {k}",
                                        "rubric_points": ["Justifica criterio"],
                                    }
                                    for k in range(1, 7)
                                ],
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                provider="gemini",
                model="gemini-3.1-flash-lite",
            )
        if call_count == 2:
            raise ai_router.AiProviderError("HTTP 429 rate limit exceeded on gemini")
        return AiCompletion(text="{json truncado sin cerrar", provider="gemini", model="gemini-3.1-flash-lite")

    monkeypatch.setattr(ai_router, "complete_chat", flaky_chat)
    monkeypatch.setattr(ai_router, "configured_providers", lambda: {"groq": True, "gemini": False, "ollama": False})

    with caplog.at_level(logging.WARNING, logger="app.services.ingest"):
        res = client.post(
            "/api/v1/courses/ingest-local",
            data={"course_code": "INF3233", "title": "Inteligencia Artificial", "mode": "replace"},
            files=files_payload,
        )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["multi_pass"] is True
    assert body["batches_processed"] >= 3
    # No puede reportar "gemini" limpio cuando la mayoria de los lotes cayeron a fallback
    assert body["provider"] == "partial_fallback"
    assert body["fallback_used"] is True
    assert 2 in body["fallback_batches"]
    assert 3 in body["fallback_batches"]
    assert 1 not in body["fallback_batches"]
    assert any("rate_limit_429" in w for w in body["warnings"])
    assert any("invalid_or_truncated_json" in w for w in body["warnings"])
    assert any("Lote 2/" in rec.message and "rate_limit_429" in rec.message for rec in caplog.records)
