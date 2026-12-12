"""Tests integrales v1.6.0: KaTeX anti-moneda, motor math_lab y verificador determinista neuro-simbolico."""
from __future__ import annotations

import json
import math
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.schemas.pack import CoursePack, EvalPrompt
from app.services import ai_router
from app.services.ai_router import (
    AiCompletion,
    AiProviderError,
    _strip_bullets,
    extract_json_object,
    normalize_math_interaction_data,
)
from app.services.ingest import (
    ExtractedChunk,
    _audit_and_guard_node_scope,
    _build_fallback_story,
    _deduplicate_node_titles,
    _math_lab_architect_rules,
    _normalize_prompt_item,
    _strip_bullet_lists,
    _truncate_clean,
    detect_engine_type,
)
from app.services.math_verifier import (
    normalize_latex_delimiters,
    parse_numeric_expression,
    preprocess_math_markdown,
    verify_math_error_answer,
    verify_numeric_answer,
)
from app.services.tts import strip_code_blocks_and_markdown_for_tts

# ---------------------------------------------------------------------------
# 1. Verificador numerico determinista (math_verifier)
# ---------------------------------------------------------------------------


def test_math_verifier_parses_fractions_percentages_scientific_chilean_and_functions() -> None:
    assert parse_numeric_expression("3/4") == pytest.approx(0.75)
    assert parse_numeric_expression("75%") == pytest.approx(0.75)
    assert parse_numeric_expression("12,5%") == pytest.approx(0.125)
    assert parse_numeric_expression("0.75") == pytest.approx(0.75)
    assert parse_numeric_expression("0,75") == pytest.approx(0.75)
    assert parse_numeric_expression("1.5e-3") == pytest.approx(0.0015)
    assert parse_numeric_expression("1,5e-3") == pytest.approx(0.0015)
    assert parse_numeric_expression("1.5 * 10^-3") == pytest.approx(0.0015)
    assert parse_numeric_expression("$120.000") == pytest.approx(120000.0)
    assert parse_numeric_expression("120.000") == pytest.approx(120000.0)
    assert parse_numeric_expression("12.500") == pytest.approx(12500.0)
    assert parse_numeric_expression("1.250.000,50") == pytest.approx(1250000.5)
    assert parse_numeric_expression("0.125") == pytest.approx(0.125)
    assert parse_numeric_expression("sqrt(2)") == pytest.approx(math.sqrt(2.0))
    assert parse_numeric_expression("ln(10)") == pytest.approx(math.log(10.0))
    assert parse_numeric_expression("log(10)") == pytest.approx(1.0)
    assert parse_numeric_expression("exp(-2)") == pytest.approx(math.exp(-2.0))
    assert parse_numeric_expression("2*pi") == pytest.approx(2.0 * math.pi)
    assert parse_numeric_expression("e^2") == pytest.approx(math.e**2)
    assert parse_numeric_expression(r"\frac{3}{4}") == pytest.approx(0.75)
    assert parse_numeric_expression("Respuesta final: 120.000 CLP\nDesarrollo:\n100.000 * 1.2") == pytest.approx(
        120000.0
    )


@pytest.mark.parametrize(
    "malicious_expr",
    [
        "__import__('os').system('echo pwned')",
        "open('/etc/passwd').read()",
        "eval('1 + 1')",
        "exec('x = 1')",
        "(lambda x: x + 1)(2)",
        "().__class__.__base__.__subclasses__()",
        "[1, 2, 3][0]",
        "{'a': 1}['a']",
        "True + 1",
        "9**9**9",
        "math.sqrt(4)",
        "__builtins__",
    ],
)
def test_math_verifier_rejects_arbitrary_code_in_ast(malicious_expr: str) -> None:
    assert parse_numeric_expression(malicious_expr) is None


def test_math_verifier_tolerances_and_error_hints() -> None:
    ok_rel = verify_numeric_answer("101.5", 100.0, tolerance_rel=0.02, tolerance_abs=1e-4)
    assert ok_rel["is_close"] is True
    assert ok_rel["error_hint"] is None

    fail_rel = verify_numeric_answer("105", 100.0, tolerance_rel=0.02, tolerance_abs=1e-4)
    assert fail_rel["is_close"] is False
    assert fail_rel["abs_error"] == pytest.approx(5.0)
    assert fail_rel["rel_error"] == pytest.approx(0.05)
    assert fail_rel["error_hint"] is not None

    ok_abs = verify_numeric_answer("0.00005", 0.0, tolerance_rel=0.02, tolerance_abs=1e-4)
    assert ok_abs["is_close"] is True

    sign_flip = verify_numeric_answer("-42.5", 42.5)
    assert sign_flip["is_close"] is False
    assert "signo" in (sign_flip["error_hint"] or "").lower()

    pct_scale = verify_numeric_answer("0.15", 15.0)
    assert pct_scale["is_close"] is False
    assert "100" in (pct_scale["error_hint"] or "")

    pct_with_unit = verify_numeric_answer("75%", 75.0, unit="%")
    assert pct_with_unit["is_close"] is True
    assert pct_with_unit["parsed_value"] == pytest.approx(75.0)

    # Ambiguedad 3 decimales vs miles chilenos resuelta con expected_value
    dec_3 = verify_numeric_answer("12.345", 12.345)
    assert dec_3["is_close"] is True
    assert dec_3["parsed_value"] == pytest.approx(12.345)


# ---------------------------------------------------------------------------
# 2. Deteccion hibrida detect_engine_type + preservacion de INF2121 en R
# ---------------------------------------------------------------------------


def test_detect_engine_type_quantitative_courses_and_inf2121_precedence() -> None:
    calc_chunks = [
        ExtractedChunk(
            "01_derivadas.md",
            "Derivadas Parciales y Gradiente",
            "Sea $f(x,y) = x^2 + y^2$. La derivada parcial y el gradiente $\\nabla f$ determinan la direccion de maximo crecimiento.",
        )
    ]
    assert detect_engine_type("MAT1002", "Cálculo en Varias Variables", calc_chunks) == ("math_lab", "text")

    fis_chunks = [
        ExtractedChunk(
            "01_dinamica.md",
            "Segunda Ley de Newton",
            "La fuerza neta cumple $$\\sum F = m \\cdot a$$ con aceleración en $m/s^2$.",
        )
    ]
    assert detect_engine_type("FIS1002", "Física Mecánica", fis_chunks) == ("math_lab", "text")

    eco_chunks = [
        ExtractedChunk(
            "01_van_tir.md",
            "Evaluación de Proyectos: VAN y TIR",
            "Inviertes $100.000 hoy y recibes $120.000 en 1 año. El VAN con tasa de descuento $r$ es $$VAN = -I_0 + \\frac{F_1}{1+r}$$.",
        )
    ]
    assert detect_engine_type("INF3132", "Economía y Finanzas", eco_chunks) == ("math_lab", "text")

    opt_chunks = [
        ExtractedChunk(
            "01_simplex.md",
            "Método Simplex y Programación Lineal",
            "Maximizar la función objetivo $Z = 3x_1 + 5x_2$ sujeto a restricciones lineales usando tablas Simplex y dualidad.",
        )
    ]
    assert detect_engine_type("INF3136", "Optimización", opt_chunks) == ("math_lab", "text")

    # Regla de precedencia cuantitativa (v1.6.0-polish):
    # INF2121 ("Estadística Computacional con R") entra a ("math_lab", "r") preservando el lenguaje auxiliar R
    r_strong_chunks = [
        ExtractedChunk(
            "01_r.md",
            "Distribuciones y ggplot2 en R",
            (
                "La varianza muestral es $s^2 = \\frac{1}{n-1}\\sum (x_i - \\bar{x})^2$.\n"
                "```r\n"
                "set.seed(42)\n"
                "x <- rnorm(200, mean = 10, sd = 2)\n"
                "df <- data.frame(valor = x)\n"
                "ggplot(df, aes(x = valor)) + geom_histogram()\n"
                "```"
            ),
        )
    ]
    assert detect_engine_type("INF2121", "Estadística Computacional con R", r_strong_chunks) == ("math_lab", "r")

    # Ramo de programación en R puro sigue entrando a ("code_lab", "r")
    assert detect_engine_type("RPROG101", "Programación Aplicada en R", r_strong_chunks) == ("code_lab", "r")

    # Ramos CS/programación con Python o Java siguen entrando a ("code_lab", lang)
    py_chunks = [
        ExtractedChunk(
            "01_ia.md",
            "Búsqueda Heurística en Python",
            "```python\ndef a_star(grafo, inicio, meta):\n    abiertos = [inicio]\n    return abiertos\n```",
        )
    ]
    assert detect_engine_type("INF3233", "Inteligencia Artificial", py_chunks) == ("code_lab", "python")

    java_chunks = [
        ExtractedChunk(
            "01_poo.md",
            "Herencia y Polimorfismo en Java",
            "```java\npublic class Servicio extends Base {\n    @Override\n    public void ejecutar() { System.out.println(\"ok\"); }\n}\n```",
        )
    ]
    assert detect_engine_type("INF2236", "Programación Orientada a Objetos", java_chunks) == ("code_lab", "java")

    # Prosa normal con verbo "van" NO debe activar falsamente math_lab
    net_chunks = [
        ExtractedChunk(
            "01_redes.md",
            "Enrutamiento IP",
            "Los paquetes van desde el router de borde hacia la subred destino usando tablas de reenvío.",
        )
    ]
    assert detect_engine_type("INF2324", "Redes de Computadores", net_chunks) == ("concept_tree", "text")


# ---------------------------------------------------------------------------
# 3. Preservacion de math_lab en append + proteccion $$...$$ y TTS + anti-moneda
# ---------------------------------------------------------------------------


def test_math_lab_preserved_in_append_and_manual_hybrid_language(client: TestClient) -> None:
    eco_md = (
        b"# Valor Actual Neto (VAN)\n"
        b"Inviertes $100.000 hoy y recibes $120.000 al final del periodo 1.\n"
        b"$$\nVAN = -100.000 + \\frac{120.000}{1 + r}\n$$\n\n"
        b"# Tasa Interna de Retorno (TIR)\n"
        b"La TIR es la tasa de descuento $r$ que hace $VAN = 0$.\n"
    )
    r1 = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "INF3132", "title": "Economía y Finanzas", "mode": "replace", "engine_type": "auto"},
        files=[("files", ("u1_finanzas.md", eco_md, "text/markdown"))],
    )
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["engine_type"] == "math_lab"

    # Append con texto conceptual sin formulas y engine_type='auto' -> debe preservar math_lab
    extra_md = b"# Riesgo de Mercado\nEl riesgo sistematico afecta a todos los activos de la cartera.\n"
    r2 = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "INF3132", "title": "Economía y Finanzas", "mode": "append", "engine_type": "auto"},
        files=[("files", ("u2_riesgo.md", extra_md, "text/markdown"))],
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["engine_type"] == "math_lab"
    assert b2["mode"] == "append"

    # Seleccion manual de math_lab sobre apuntes mixtos con R -> conserva detected_language='r'
    mixed_r_md = (
        b"# Estimacion en R\n"
        b"La media muestral $\\bar{x} = \\frac{1}{n}\\sum x_i$.\n"
        b"```r\nset.seed(1)\nx <- rnorm(100, mean = 5, sd = 2)\ndf <- data.frame(x = x)\nsummary(df$x)\n```\n"
    )
    r3 = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "EST202", "title": "Estadística Híbrida", "mode": "replace", "engine_type": "math_lab"},
        files=[("files", ("mixto_r.md", mixed_r_md, "text/markdown"))],
    )
    assert r3.status_code == 200, r3.text
    b3 = r3.json()
    assert b3["engine_type"] == "math_lab"
    assert b3["detected_language"] == "r"


def test_strip_bullets_and_tts_protect_math_blocks_and_currency() -> None:
    story = (
        "- Introduccion al flujo de caja.\n\n"
        "$$\n"
        "\\begin{aligned}\n"
        "VAN &= -100.000 + \\frac{120.000}{1+r} \\\\\n"
        "- I_0 &= -100.000\n"
        "\\end{aligned}\n"
        "$$\n\n"
        "La varianza $\\sigma^2 = \\frac{1}{n}\\sum_{i=1}^n (x_i - \\bar{x})^2$ mide dispersion.\n\n"
        "Inviertes $100.000 hoy y recibes $120.000 al final del periodo."
    )

    for fn in (_strip_bullets, _strip_bullet_lists):
        cleaned = fn(story)
        assert "\\begin{aligned}" in cleaned
        assert "- I_0 &= -100.000" in cleaned
        assert "\\end{aligned}" in cleaned
        assert cleaned.startswith("Introduccion al flujo de caja.")

    spoken = strip_code_blocks_and_markdown_for_tts(story)
    assert "\\frac" not in spoken
    assert "\\sum" not in spoken
    assert "^2" not in spoken
    assert "$$" not in spoken
    assert "\\begin{aligned}" not in spoken
    assert "La varianza mide dispersion." in spoken
    assert "Inviertes $100.000 hoy y recibes $120.000 al final del periodo." in spoken


def test_anti_currency_guard_preserves_financial_amounts_and_valid_math() -> None:
    fin_phrase = "Inviertes $100.000 hoy y recibes $120.000"
    guarded = preprocess_math_markdown(fin_phrase)
    assert guarded == r"Inviertes \$100.000 hoy y recibes \$120.000"

    mixed = "Con costo $50, inversión ($12.500) y tasa $r = 10\\%$, el valor es $1 + 2 = 3$ y $$VAN = -100 + \\frac{120}{1+r}$$."
    guarded_mixed = preprocess_math_markdown(mixed)
    assert r"\$50" in guarded_mixed
    assert r"(\$12.500)" in guarded_mixed
    assert r"$r = 10\%$" in guarded_mixed
    assert "$1 + 2 = 3$" in guarded_mixed
    assert "$$VAN = -100 + \\frac{120}{1+r}$$" in guarded_mixed


# ---------------------------------------------------------------------------
# 4. Evaluacion neuro-simbolica (LLM con veredicto inyectado + fallback offline)
# ---------------------------------------------------------------------------


def test_evaluate_with_ai_injects_deterministic_verdict_for_numeric_and_math_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, str]] = []

    def fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured.clear()
        captured.extend(messages)
        return AiCompletion(
            text=json.dumps(
                {
                    "score": 9.5,
                    "covered_points": ["q1::0", "q1::1", "q2::0", "q2::1"],
                    "imprecisions": [],
                    "re_explanation": "",
                    "routing_suggestion": "Avanza al siguiente nodo.",
                    "prompt_reviews": [
                        {
                            "prompt_id": "q1",
                            "status": "passed",
                            "diagnosis": "Cálculo exacto.",
                            "code_fixes": [],
                            "corrected_solution": None,
                        },
                        {
                            "prompt_id": "q2",
                            "status": "passed",
                            "diagnosis": "Error identificado y corregido.",
                            "code_fixes": [],
                            "corrected_solution": None,
                        },
                    ],
                }
            ),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_chat)

    eval_prompts = [
        {
            "id": "q1",
            "question": "Calcula $P(A) = 3/4$ en decimal o fracción.",
            "rubric_points": ["Plantea razón favorable/total", "Obtiene 0.75"],
            "challenge_type": "numeric_solve",
            "language": "text",
            "interaction_data": {
                "expected_value": 0.75,
                "tolerance_rel": 0.02,
                "tolerance_abs": 1e-4,
                "requires_steps": True,
            },
        },
        {
            "id": "q2",
            "question": "Detecta el paso erróneo y corrígelo.",
            "rubric_points": ["Selecciona Paso 2", "Divide por 1.10"],
            "challenge_type": "math_error",
            "language": "text",
            "interaction_data": {
                "steps": [
                    "Paso 1: $VP = \\frac{110.000}{1+0.10}$",
                    "Paso 2: $VP = 110.000 \\times 1.10$",
                    "Paso 3: $VP = 121.000$",
                ],
                "error_step_index": 1,
                "correction_latex": "VP = \\frac{110.000}{1.10} = 100.000",
                "allow_no_error": True,
            },
        },
    ]

    res = ai_router.evaluate_with_ai(
        node_title="Valor Presente y Probabilidad",
        story_script="En finanzas $VP = \\frac{F}{1+r}$ y en probabilidad $P(A)=\\frac{3}{4}$.",
        eval_prompts=eval_prompts,
        answers_by_prompt={
            "q1": "Respuesta final: 3/4\nDesarrollo:\nP(A) = 3/4 = 0.75",
            "q2": "Paso con error: Paso 2\nCorrección: VP = 110.000 / 1.10 = 100.000",
        },
        engine_type="math_lab",
    )
    assert res["score"] >= 9.0
    assert len(captured) == 2
    sys_msg = captured[0]["content"]
    user_payload = json.loads(captured[1]["content"])

    assert "NO recalcules ni contradigas el veredicto numerico del verificador determinista" in sys_msg
    q1_item = user_payload["evaluation_items"][0]
    q2_item = user_payload["evaluation_items"][1]
    assert q1_item["deterministic_verification"]["is_close"] is True
    assert q1_item["deterministic_verification"]["parsed_value"] == pytest.approx(0.75)
    assert q2_item["deterministic_verification"]["step_match"] is True
    assert q2_item["deterministic_verification"]["selected_step_index"] == 1


def test_math_error_verifier_and_offline_study_endpoint_fallback(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    me_ok = verify_math_error_answer(
        "Paso con error: Paso 2\nCorrección: VP = 110.000 / 1.10",
        {"steps": ["P1", "P2", "P3"], "error_step_index": 1, "correction_latex": "100.000"},
    )
    assert me_ok["step_match"] is True
    assert me_ok["selected_step_index"] == 1

    me_no_err = verify_math_error_answer(
        "Sin error",
        {"steps": ["P1", "P2"], "error_step_index": None},
    )
    assert me_no_err["step_match"] is True

    # Validar esquema CoursePack + EvalPrompt con engine_type='math_lab' y 3 challenge_types
    pack_dict = {
        "schema_version": "1.0",
        "id": "local-inf3132-v160",
        "course_code": "INF3132",
        "title": "Economía y Finanzas",
        "language": "es",
        "engine_type": "math_lab",
        "metadata": {
            "university_id": "local",
            "career_ids": [],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.6.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
        },
        "nodes": [
            {
                "id": "M1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Bloque 1 · Evaluación de Proyectos",
                "title": "Valor Actual Neto (VAN)",
                "summary": "Cálculo del $VAN$ para proyectos con flujos descontados.",
                "story_script": (
                    "Inviertes $100.000 hoy y recibes $121.000 en 2 años con tasa $r = 10\\%$.\n\n"
                    "$$\nVAN = -100.000 + \\frac{121.000}{(1+0.10)^2} = 0\n$$"
                ),
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Inviertes $100.000 hoy y recibes $110.000 en 1 año con $r = 10\\%$. Calcula el $VP$ del flujo futuro.",
                        "rubric_points": ["Descuenta el flujo futuro por $(1+r)$", "Obtiene $100.000 CLP"],
                        "challenge_type": "numeric_solve",
                        "language": "text",
                        "interaction_data": {
                            "expected_value": 100000.0,
                            "tolerance_rel": 0.02,
                            "tolerance_abs": 1.0,
                            "unit": "CLP",
                            "requires_steps": True,
                        },
                    },
                    {
                        "id": "q2",
                        "question": "Caza el error en el cálculo de valor presente.",
                        "rubric_points": ["Identifica el Paso 2", "Corrige multiplicación por división"],
                        "challenge_type": "math_error",
                        "language": "text",
                        "interaction_data": {
                            "steps": [
                                "Paso 1: $VP = \\frac{110.000}{1+0.10}$",
                                "Paso 2: $VP = 110.000 \\times 1.10$",
                                "Paso 3: $VP = 121.000$",
                            ],
                            "error_step_index": 1,
                            "correction_latex": "VP = \\frac{110.000}{1.10} = 100.000",
                            "allow_no_error": True,
                        },
                    },
                ],
            }
        ],
    }
    validated_pack = CoursePack.model_validate(pack_dict)
    assert validated_pack.engine_type == "math_lab"
    assert isinstance(validated_pack.nodes[0].eval_prompts[0], EvalPrompt)

    assert client.post("/api/v1/courses/install-pack", json=pack_dict).status_code == 200

    # Forzar fallo de proveedor LLM para probar la rama is_math_fallback offline en study.py
    def fail_chat(*_args: Any, **_kwargs: Any) -> AiCompletion:
        raise AiProviderError("Sin proveedor activo en test")

    monkeypatch.setattr(ai_router, "complete_chat", fail_chat)

    # 1. Respuestas correctas -> aprueba offline con verificador determinista
    res_pass = client.post(
        "/api/v1/study/INF3132/M1/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "Respuesta final: $100.000\nDesarrollo:\n110.000 / 1.10"},
                {"prompt_id": "q2", "text": "Paso con error: Paso 2\nCorrección: VP = 110.000 / 1.10 = 100.000"},
            ]
        },
    )
    assert res_pass.status_code == 200, res_pass.text
    body_pass = res_pass.json()
    assert body_pass["evaluated_by"] == "local_fallback"
    assert body_pass["passed"] is True
    assert body_pass["score"] == 10.0

    # 2. Respuestas incorrectas -> reprueba offline con diagnostico y code_fixes
    res_fail = client.post(
        "/api/v1/study/INF3132/M1/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "Respuesta final: 121.000"},
                {"prompt_id": "q2", "text": "Sin error"},
            ]
        },
    )
    assert res_fail.status_code == 200, res_fail.text
    body_fail = res_fail.json()
    assert body_fail["evaluated_by"] == "local_fallback"
    assert body_fail["passed"] is False
    assert body_fail["score"] < 7.0
    assert len(body_fail["imprecisions"]) >= 2
    assert any(pr["code_fixes"] for pr in body_fail["prompt_reviews"])


def test_math_lab_priority_over_code_lab_in_hybrid_nodes_and_regen_and_exam_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_sys: list[str] = []

    def fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured_sys.append(messages[0]["content"])
        return AiCompletion(
            text=json.dumps(
                {
                    "score": 8.0,
                    "covered_points": ["q1::0", "q2::0"],
                    "imprecisions": ["Precisa unidades en q1."],
                    "re_explanation": "",
                    "routing_suggestion": "Buen avance.",
                    "prompt_reviews": [
                        {"prompt_id": "q1", "status": "passed", "diagnosis": "Correcto.", "code_fixes": []},
                        {"prompt_id": "q2", "status": "passed", "diagnosis": "Código R correcto.", "code_fixes": []},
                    ],
                }
            ),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_chat)

    hybrid_prompts = [
        {
            "id": "q1",
            "question": "Calcula la media de $(2, 4, 6)$.",
            "rubric_points": ["Obtiene media igual a 4"],
            "challenge_type": "numeric_solve",
            "language": "text",
            "interaction_data": {"expected_value": 4.0, "tolerance_rel": 0.02, "tolerance_abs": 1e-4},
        },
        {
            "id": "q2",
            "question": "Corrige el código R para omitir NA.",
            "rubric_points": ["Agrega na.rm = TRUE"],
            "challenge_type": "debug",
            "language": "r",
            "starter_code": "x <- c(2, NA, 6)\nmean(x)",
        },
    ]

    ai_router.evaluate_with_ai(
        node_title="Media Muestral (Híbrido)",
        story_script="La media es $\\bar{x} = \\frac{1}{n}\\sum x_i$. En R usa `mean(x, na.rm = TRUE)`.",
        eval_prompts=hybrid_prompts,
        answers_by_prompt={"q1": "4", "q2": "x <- c(2, NA, 6)\nmean(x, na.rm = TRUE)"},
        engine_type="math_lab",
    )
    assert "MODO PROFESOR CUANTITATIVO / NEURO-SIMBOLICO (`math_lab`)" in captured_sys[-1]

    # Regenerate story y regenerate questions en fallback offline preservan math_lab
    def fail_chat(*_args: Any, **_kwargs: Any) -> AiCompletion:
        raise AiProviderError("offline")

    monkeypatch.setattr(ai_router, "complete_chat", fail_chat)

    story_fb, prov_s = ai_router.regenerate_story_with_ai(
        course_title="Economía y Finanzas",
        world_metaphor="Mesa de Finanzas",
        node_title="Valor Actual Neto",
        node_summary="Evaluación de flujos descontados",
        current_story="Historia anterior.",
        eval_prompts=hybrid_prompts[:1],
        engine_type="math_lab",
        branch="theory",
    )
    assert prov_s == "local_fallback"
    assert "$$" in story_fb

    regen_q, prov_q = ai_router.regenerate_questions_with_ai(
        course_title="Economía y Finanzas",
        world_metaphor="Mesa de Finanzas",
        node_title="Valor Actual Neto",
        node_summary="Evaluación de flujos descontados",
        story_script=story_fb,
        eval_prompts=hybrid_prompts[:1],
        engine_type="math_lab",
        branch="theory",
        difficulty_level=1,
    )
    assert prov_q == "local_fallback"
    assert len(regen_q) >= 3
    assert any(p["challenge_type"] in ("numeric_solve", "step_derivation", "math_error") for p in regen_q)

    # Exam route asigna 20 min a teoria nueva en math_lab (igual que code_lab)
    route_data, _exam_dt, _days_left, _prov = ai_router.generate_exam_route_with_ai(
        course_title="Economía y Finanzas",
        engine_type="math_lab",
        nodes=[
            {
                "id": "M1",
                "title": "VAN y TIR",
                "branch": "theory",
                "block": "Bloque 1",
                "parent_ids": [],
                "mastery_level": 0,
                "best_score": 0.0,
            }
        ],
        exam_date="2026-12-20",
        hours_per_day=2.0,
    )
    assert route_data["days"][0]["steps"][0]["estimated_minutes"] == 20


# ---------------------------------------------------------------------------
# 5. Pase de pulido v1.6.0-polish (Bloques 1-5)
# ---------------------------------------------------------------------------


def test_v160_polish_extract_json_object_repairs_latex_escapes_and_embedded_r_fences() -> None:
    # Simula respuesta LLM envuelta en ```json ... ``` que contiene bloques ```r internos
    # y comandos LaTeX con barra simple (ambos colisionando con escapes JSON y no-JSON).
    raw_llm = (
        "Aquí tienes el nodo solicitado:\n"
        "```json\n"
        "{\n"
        '  "story_script": "En R calculamos:\\n```r\\nx <- rnorm(50)\\nmean(x)\\n```\\n'
        'La media es $\\bar{x}$, la pendiente $\\beta_1$, la fracción $\\frac{a}{b}$, '
        'el texto $\\text{IQR}$, la suma $\\sum_{i=1}^n x_i$, desviación $\\sigma$, '
        'raíz $\\sqrt{n}$, media $\\mu$, nivel $\\alpha$, paréntesis $\\left(x\\right)$, '
        'inline \\(x + 1\\), display \\[z = \\frac{x - \\mu}{\\sigma}\\], '
        'límite $n \\to \\infty$, correlación $\\rho$, tasa $\\tau$, ángulo $\\theta$, '
        'producto $a \\times b$, cuantificador $\\forall x$, combinatoria $\\binom{n}{k}$, '
        'desigualdad $x \\neq 0$, gradiente $\\nabla f$, grados $\\nu$, 5\\% y acento \\u00e1.",\n'
        '  "ok": true\n'
        "}\n"
        "```\n"
    )
    parsed = extract_json_object(raw_llm)
    assert parsed["ok"] is True
    story = parsed["story_script"]
    assert "```r\nx <- rnorm(50)\nmean(x)\n```" in story
    assert r"\bar{x}" in story
    assert "\x08ar" not in story
    assert r"\beta_1" in story
    assert "\x08eta" not in story
    assert r"\frac{a}{b}" in story
    assert "\x0crac" not in story
    assert r"\text{IQR}" in story
    assert "\x09ext" not in story
    assert r"\sum_{i=1}^n" in story
    assert r"\sigma" in story
    assert r"\sqrt{n}" in story
    assert r"\mu" in story
    assert r"\alpha" in story
    assert r"\left(x\right)" in story
    assert r"\(x + 1\)" in story
    assert r"\[z = \frac{x - \mu}{\sigma}\]" in story
    assert r"\to \infty" in story
    assert r"\rho" in story
    assert r"\tau" in story
    assert r"\theta" in story
    assert r"\times" in story
    assert r"\forall" in story
    assert r"\binom{n}{k}" in story
    assert r"\neq" in story
    assert r"\nabla" in story
    assert r"\nu" in story
    assert r"5\%" in story
    assert "á" in story
    # Preservar saltos de linea reales sin romper prosa
    assert "\nLa media es" in story

    # JSON ya correctamente escapado (doble barra \\bar) NO se debe sobre-escapar
    already_valid = json.dumps({"story_script": r"Media $\bar{x}$ y $\frac{1}{2}$" + "\nSiguiente linea"})
    parsed_valid = extract_json_object(already_valid)
    assert parsed_valid["story_script"] == r"Media $\bar{x}$ y $\frac{1}{2}$" + "\nSiguiente linea"

    # Defensa en profundidad: recuperar restos de caracteres de control dentro de $...$ / $$...$$
    corrupted = json.dumps(
        {
            "story_script": "Formula $\x08ar{x} + \x08eta + \x0crac{1}{2} + \x09ext{IQR} + \x09imes + \x0dho$",
        }
    )
    recovered = extract_json_object(corrupted)["story_script"]
    assert r"\bar{x}" in recovered
    assert r"\beta" in recovered
    assert r"\frac{1}{2}" in recovered
    assert r"\text{IQR}" in recovered
    assert r"\times" in recovered
    assert r"\rho" in recovered


def test_v160_polish_normalize_latex_delimiters_in_markdown_and_tts() -> None:
    raw = (
        "La media muestral es \\( \\bar{x} = \\frac{1}{n}\\sum x_i \\) y su estandarización:\n\n"
        "\\[\n"
        "z = \\frac{x - \\mu}{\\sigma}\n"
        "\\]\n\n"
        "En código inline `\\(no_tocar\\)` y bloque cercado:\n"
        "```r\n"
        "# Comentario \\(tampoco_tocar\\) y \\[no_convertir\\]\n"
        "x <- c(1, 2, 3)\n"
        "```\n"
        "Inviertes $100.000 hoy y recibes $120.000."
    )
    normalized = normalize_latex_delimiters(raw)
    assert r"$\bar{x} = \frac{1}{n}\sum x_i$" in normalized
    assert "$$\nz = \\frac{x - \\mu}{\\sigma}\n$$" in normalized
    assert r"`\(no_tocar\)`" in normalized
    assert r"# Comentario \(tampoco_tocar\) y \[no_convertir\]" in normalized

    # preprocess_math_markdown normaliza incluso cuando el texto original no contiene '$'
    only_parens = r"Calcula \(P(X \le 2)\) y \[E[X] = np\] con precisión."
    guarded = preprocess_math_markdown(only_parens)
    assert r"$P(X \le 2)$" in guarded
    assert r"$$E[X] = np$$" in guarded

    # _prepare_expression acepta envoltorios \(...\) y \[...\]
    assert parse_numeric_expression(r"\( \frac{3}{4} \)") == pytest.approx(0.75)
    assert parse_numeric_expression(r"\[ 2.5 \]") == pytest.approx(2.5)

    # TTS nunca debe leer \(, \[, ni comandos LaTeX crudos de formulas reales (mientras si narra codigo inline valido)
    tts_story = (
        "La media muestral es \\( \\bar{x} = \\frac{1}{n}\\sum x_i \\) usando `mean(x)` en R:\n\n"
        "\\[\n"
        "z = \\frac{x - \\mu}{\\sigma}\n"
        "\\]\n\n"
        "Inviertes $100.000 hoy y recibes $120.000."
    )
    spoken = strip_code_blocks_and_markdown_for_tts(tts_story)
    assert r"\(" not in spoken
    assert r"\[" not in spoken
    assert r"\bar" not in spoken
    assert r"\frac" not in spoken
    assert r"\sigma" not in spoken
    assert "mean(x)" in spoken
    assert "Inviertes $100.000 hoy y recibes $120.000." in spoken

    # _strip_bullets / _strip_bullet_lists protegen \[...\] y normalizan delimitadores
    with_bracket_block = "- Intro.\n\n\\[\n-a + b = c\n\\]\n\nFormula \\(x^2\\)."
    for fn in (_strip_bullets, _strip_bullet_lists):
        out = fn(with_bracket_block)
        assert "-a + b = c" in out
        assert "$x^2$" in out
        assert r"\(" not in out


def test_v160_polish_math_lab_scope_guard_title_dedupe_and_truncate_clean() -> None:
    nodes: list[dict[str, Any]] = [
        {
            "id": "B1_T1",
            "parent_ids": [],
            "branch": "theory",
            "block": "Bloque 1 · Estadística Descriptiva",
            "title": "Medidas de Tendencia Central y Dispersión",
            "summary": "Media, mediana y varianza muestral.",
            "story_script": "Calculamos **media muestral** y **varianza** $s^2 = \\frac{1}{n-1}\\sum (x_i - \\bar{x})^2$.",
            "eval_prompts": [
                {
                    "id": "q1",
                    "question": "Calcula la media y varianza de (2, 4, 6).",
                    "rubric_points": ["Calcula media = 4", "Calcula varianza = 4"],
                    "challenge_type": "numeric_solve",
                    "language": "text",
                    "interaction_data": {"expected_value": 4.0, "tolerance_rel": 0.02, "tolerance_abs": 1e-4},
                }
            ],
        },
        {
            "id": "B1_T2",
            "parent_ids": ["B1_T1"],
            "branch": "theory",
            "block": "Bloque 1 · Estadística Descriptiva",
            "title": "Detección de Outliers con Tukey e IQR",
            "summary": "Regla de Tukey usando cuartiles y rango intercuartílico.",
            "story_script": "La **regla de Tukey** usa el **IQR** ($Q_3 - Q_1$) y límites $Q_3 + 1.5 \\cdot IQR$ para detectar outliers.",
            "eval_prompts": [],
        },
        {
            "id": "B1_P1",
            "parent_ids": ["B1_T1", "B1_T2"],
            "branch": "practice",
            "block": "Bloque 1 · Práctica",
            "title": "Taller Integrador: Auditoría de Telemetría",
            "summary": "Integración del bloque 1.",
            "story_script": "Briefing del taller bloque 1.",
            "eval_prompts": [
                {
                    "id": "q1",
                    "question": "Aplica la regla de Tukey usando el IQR para identificar valores atípicos.",
                    "rubric_points": ["Calcula Q3 - Q1", "Usa 1.5 * IQR"],
                    "challenge_type": "concept",
                    "language": "text",
                },
                {
                    "id": "q2",
                    "question": "Estandariza la telemetría aplicando Z-score y normalización Min-Max.",
                    "rubric_points": ["Aplica Z-score", "Aplica Min-Max"],
                    "challenge_type": "concept",
                    "language": "text",
                },
            ],
        },
        {
            "id": "B2_T1",
            "parent_ids": [],
            "branch": "theory",
            "block": "Bloque 2 · Escalamiento",
            "title": "Escalamiento con Z-score y Min-Max",
            "summary": "Estandarización Z-score y escalado Min-Max.",
            "story_script": "El **Z-score** ($z = \\frac{x - \\bar{x}}{s}$) y la **normalización Min-Max** reescalan variables.",
            "eval_prompts": [],
        },
        {
            "id": "B2_P1",
            "parent_ids": ["B2_T1"],
            "branch": "practice",
            "block": "Bloque 2 · Práctica",
            "title": "Taller Integrador: Auditoría de Telemetría",
            "summary": "Integración del bloque 2.",
            "story_script": "Briefing del taller bloque 2.",
            "eval_prompts": [
                {
                    "id": "q1",
                    "question": "Calcula el Z-score para x = 15 con media 10 y sd 2.",
                    "rubric_points": ["Aplica (15-10)/2 = 2.5"],
                    "challenge_type": "numeric_solve",
                    "language": "text",
                    "interaction_data": {"expected_value": 2.5, "tolerance_rel": 0.02, "tolerance_abs": 1e-4},
                },
                {
                    "id": "q2",
                    "question": "Detecta outliers usando la regla de Tukey y el rango intercuartílico IQR.",
                    "rubric_points": ["Calcula cercas de Tukey con IQR"],
                    "challenge_type": "concept",
                    "language": "text",
                },
            ],
        },
    ]

    scope_warnings = _audit_and_guard_node_scope(nodes, engine_type="math_lab")
    assert len(scope_warnings) >= 2

    b1_p1 = next(n for n in nodes if n["id"] == "B1_P1")
    b2_p1 = next(n for n in nodes if n["id"] == "B2_P1")
    assert len(b1_p1["eval_prompts"]) >= 1
    assert all("z-score" not in q["question"].lower() and "min-max" not in q["question"].lower() for q in b1_p1["eval_prompts"])
    assert len(b2_p1["eval_prompts"]) >= 1
    assert all("tukey" not in q["question"].lower() and "iqr" not in q["question"].lower() for q in b2_p1["eval_prompts"])

    # Deduplicacion de titulos duplicados entre B1_P1 y B2_P1
    dedupe_warnings = _deduplicate_node_titles(nodes)
    assert dedupe_warnings
    assert b1_p1["title"] != b2_p1["title"]
    assert "Tendencia Central" in b1_p1["title"] or "Dispersión" in b1_p1["title"]
    assert "Escalamiento" in b2_p1["title"] or "Z-score" in b2_p1["title"]

    # _truncate_clean corta en limite de palabra y nunca produce "Clasifi"
    truncated = _truncate_clean("Distribuciones de Probabilidad y Clasificación Avanzada", 40)
    assert len(truncated) <= 40
    assert not truncated.endswith("Clasifi")
    assert truncated == "Distribuciones de Probabilidad"


def test_v160_polish_tolerances_unit_cleanup_pct_edge_cases_and_step_derivation_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. tolerance_rel=0.0 y tolerance_abs=0.0 (y None) -> defaults seguros (0.02, 1e-4)
    norm_zero = normalize_math_interaction_data(
        "numeric_solve",
        {"expected_value": 10.0, "tolerance_rel": 0.0, "tolerance_abs": 0.0, "unit": "z"},
    )
    assert norm_zero is not None
    assert norm_zero["tolerance_rel"] == pytest.approx(0.02)
    assert norm_zero["tolerance_abs"] == pytest.approx(1e-4)
    assert "unit" not in norm_zero

    norm_none = normalize_math_interaction_data(
        "numeric_solve",
        {"expected_value": 0.5, "tolerance_rel": None, "tolerance_abs": None, "unit": "probabilidad"},
    )
    assert norm_none is not None
    assert norm_none["tolerance_rel"] == pytest.approx(0.02)
    assert norm_none["tolerance_abs"] == pytest.approx(1e-4)
    assert "unit" not in norm_none

    # Limpieza de unit basura vs preservacion de unidades reales
    for junk in ("null", "none", "n/a", "adimensional", "unidades", "unidad", "z", "z-score", "probabilidad", "sin unidad"):
        res_u = normalize_math_interaction_data("numeric_solve", {"expected_value": 1.0, "unit": junk})
        assert res_u is not None and "unit" not in res_u, f"Junk unit '{junk}' should be stripped"
    res_real = normalize_math_interaction_data("numeric_solve", {"expected_value": 100.0, "unit": "CLP"})
    assert res_real is not None and res_real["unit"] == "CLP"

    # math_error con fallback steps asegura error_step_index=1 consistente (nunca None)
    me_fb = normalize_math_interaction_data("math_error", {"steps": ["Solo 1"], "error_step_index": None}, node_title="Varianza")
    assert me_fb is not None
    assert len(me_fb["steps"]) == 3
    assert me_fb["error_step_index"] == 1

    # verify_numeric_answer con tolerancias 0.0 y 0.0 aplica piso seguro
    v_floor = verify_numeric_answer("10.1", 10.0, tolerance_rel=0.0, tolerance_abs=0.0)
    assert v_floor["is_close"] is True

    # Edge cases de unidad '%'
    v_pct_prop = verify_numeric_answer("75", 0.75, unit="%")
    assert v_pct_prop["is_close"] is True
    assert v_pct_prop["parsed_value"] == pytest.approx(0.75)

    v_pct_small = verify_numeric_answer("0.5%", 0.5, unit="%")
    assert v_pct_small["is_close"] is True
    assert v_pct_small["parsed_value"] == pytest.approx(0.5)

    # verify_math_error_answer valida rango 0 <= expected_idx < len(steps)
    v_oob = verify_math_error_answer("Sin error", {"steps": ["Paso 1", "Paso 2"], "error_step_index": 5})
    assert v_oob["expected_error_step_index"] is None
    assert v_oob["step_match"] is True

    # Downgrade de step_derivation con codigo R en expected_latex -> concept (interaction_data=None)
    downgraded = _normalize_prompt_item(
        {
            "id": "q1",
            "question": "Filtra probabilidades positivas en R.",
            "rubric_points": ["Filtra p > 0"],
            "challenge_type": "step_derivation",
            "language": "text",
            "interaction_data": {"expected_latex": "p <- p[p > 0]", "variables": ["p"]},
        },
        p_idx=1,
        node_title="Entropía en R",
        nid="B1_T1",
        engine_type="math_lab",
        default_language="r",
    )
    assert downgraded["challenge_type"] == "concept"
    assert downgraded["interaction_data"] is None

    # Expresion matematica legitima en step_derivation se conserva intacta
    kept_math = _normalize_prompt_item(
        {
            "id": "q2",
            "question": "Deriva la entropía de Shannon.",
            "rubric_points": ["Plantea sumatoria con log_2"],
            "challenge_type": "step_derivation",
            "language": "text",
            "interaction_data": {"expected_latex": r"H(X) = -\sum p_i \log_2(p_i)", "variables": ["p_i"]},
        },
        p_idx=2,
        node_title="Entropía de Shannon",
        nid="B1_T1",
        engine_type="math_lab",
        default_language="r",
    )
    assert kept_math["challenge_type"] == "step_derivation"
    assert kept_math["interaction_data"] is not None

    # Tambien en regenerate_questions_with_ai se degrada step_derivation con codigo R (ej. pbinom)
    def fake_regen_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        return AiCompletion(
            text=json.dumps(
                {
                    "eval_prompts": [
                        {
                            "id": "q1",
                            "question": "Calcula acumulada binomial en R con \\(n=10\\).",
                            "rubric_points": ["Usa pbinom con q=3"],
                            "challenge_type": "step_derivation",
                            "language": "text",
                            "interaction_data": {"expected_latex": "pbinom(3, size = 10, prob = 0.5)"},
                        }
                    ]
                }
            ),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_regen_chat)
    regen_out, _prov = ai_router.regenerate_questions_with_ai(
        course_title="Estadística Computacional con R",
        world_metaphor="Laboratorio Estadístico",
        node_title="Distribución Binomial",
        node_summary="Probabilidades binomiales",
        story_script="La distribución binomial modela éxitos en $n$ ensayos.",
        eval_prompts=[
            {
                "id": "q1",
                "question": "Pregunta previa.",
                "rubric_points": ["Criterio previo"],
                "challenge_type": "step_derivation",
                "language": "text",
            }
        ],
        engine_type="math_lab",
        branch="theory",
        difficulty_level=0,
    )
    assert regen_out[0]["challenge_type"] == "concept"
    assert regen_out[0]["interaction_data"] is None
    assert "$n=10$" in regen_out[0]["question"]
    assert r"\(" not in regen_out[0]["question"]


def test_v160_polish_no_worked_example_jargon_in_fallback_or_math_lab_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fb_story = _build_fallback_story(
        explanation_style="narrative",
        title="Distribución Normal",
        course_title="Estadística Computacional con R",
        world_metaphor="Laboratorio de Datos",
        text_snippet="La campana normal queda definida por su media y desviación estándar.",
        key_phrases=["Identifica media y desviación", "Verifica área bajo la curva"],
        engine_type="math_lab",
        default_language="r",
        branch="theory",
    )
    assert "worked example" not in fb_story.lower()
    assert "ejemplo resuelto paso a paso" in fb_story.lower()

    rules_r = _math_lab_architect_rules("r")
    rules_text = _math_lab_architect_rules("text")
    assert "worked example" not in rules_r.lower()
    assert "worked example" not in rules_text.lower()

    captured_prompts: list[str] = []

    def capture_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured_prompts.extend(m["content"] for m in messages)
        return AiCompletion(
            text="Explicación clara con fórmula $$z = \\frac{x - \\mu}{\\sigma}$$ y ejemplo resuelto paso a paso.",
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", capture_chat)
    ai_router.regenerate_story_with_ai(
        course_title="Estadística Computacional con R",
        world_metaphor="Laboratorio Estadístico",
        node_title="Estandarización Z",
        node_summary="Puntaje Z",
        current_story="Historia anterior.",
        eval_prompts=[{"id": "q1", "question": "Calcula z.", "rubric_points": ["Usa fórmula z"], "challenge_type": "numeric_solve"}],
        engine_type="math_lab",
        branch="theory",
    )
    assert captured_prompts
    assert all("worked example" not in p.lower() for p in captured_prompts)


