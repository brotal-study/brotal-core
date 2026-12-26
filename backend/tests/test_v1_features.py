"""Tests unitarios e integracion para v1.0: ai_router, settings, evaluate con IA/fallback, tts, chat e ingest."""
from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import dotenv_path, fixtures_dir
from app.services.ai_router import AiCompletion


def test_settings_providers_get_and_put_chmod_0600(client: TestClient) -> None:
    res = client.get("/api/v1/settings/providers")
    assert res.status_code == 200
    data = res.json()
    assert data["ai_provider"] == "auto"
    assert data["providers"] == {"groq": False, "gemini": False, "ollama": False}
    assert data["active_provider"] == "none"

    put_res = client.put(
        "/api/v1/settings/providers",
        json={
            "ai_provider": "groq",
            "groq_api_key": "gsk_test_fake_secret_value",
            "ollama_url": "http://127.0.0.1:11434",
            "groq_model": "llama-3.3-70b-versatile",
        },
    )
    assert put_res.status_code == 200
    updated = put_res.json()
    assert updated["ai_provider"] == "groq"
    assert updated["providers"]["groq"] is True
    assert updated["providers"]["gemini"] is False
    assert updated["providers"]["ollama"] is True
    assert updated["active_provider"] == "groq"
    assert updated["active_model"] == "llama-3.3-70b-versatile"
    # Jamas debe exponer la key en la respuesta
    assert "gsk_test_fake_secret_value" not in json.dumps(updated)

    env_file = dotenv_path()
    assert env_file.is_file()
    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600


def test_ai_router_auto_rotation_and_fallback(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ai_router

    client.put(
        "/api/v1/settings/providers",
        json={
            "ai_provider": "auto",
            "groq_api_key": "gsk_dummy",
            "gemini_api_key": "AIza_dummy",
        },
    )

    calls: list[str] = []

    def fake_groq(*_args: Any, **_kwargs: Any) -> AiCompletion:
        calls.append("groq")
        raise ai_router.AiProviderError("Groq rate limit 429")

    def fake_gemini(*_args: Any, **_kwargs: Any) -> AiCompletion:
        calls.append("gemini")
        return AiCompletion(text='{"ok": true}', provider="gemini", model="gemini-2.5-flash")

    monkeypatch.setattr(ai_router, "call_groq", fake_groq)
    monkeypatch.setattr(ai_router, "call_gemini", fake_gemini)

    comp = ai_router.complete_chat([{"role": "user", "content": "Hola"}], preferred_provider="auto")
    assert comp.provider == "gemini"
    assert calls == ["groq", "gemini"]


def test_socratic_evaluate_with_ai_and_regenerate_story(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    def fake_complete_chat(messages: list[dict[str, str]], **kwargs: Any) -> AiCompletion:
        if kwargs.get("json_mode"):
            payload = {
                "score": 6.2,
                "covered_points": ["q1::0"],
                "imprecisions": ["Confundes el modelo OSI de 7 capas con TCP/IP de 4 capas."],
                "re_explanation": "Piensa en el Edificio NetTower: OSI separa Sesion, Presentacion y Aplicacion en 3 pisos distintos.",
            }
            return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")
        return AiCompletion(
            text="Imagina el Edificio NetTower en hora punta: cada piso tiene un guardia especializado.\n\nCuando un paquete sube desde la planta baja fisica hasta el piso 7, cada protocolo desencapsula solo su sobre.",
            provider="groq",
            model="llama-3.3-70b-versatile",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    ev = client.post(
        "/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "OSI y TCP/IP tienen las mismas capas"},
                {"prompt_id": "q2", "text": "No recuerdo los organismos"},
            ],
            "cooldown_mode": "semester",
        },
    )
    assert ev.status_code == 200
    body = ev.json()
    assert body["score"] == 6.2
    assert body["passed"] is False
    assert body["evaluated_by"] == "groq"
    assert len(body["imprecisions"]) == 1
    assert "NetTower" in body["re_explanation"]

    regen = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-story")
    assert regen.status_code == 200
    rbody = regen.json()
    assert rbody["provider"] == "groq"
    assert "hora punta" in rbody["story_script"]


def test_tts_endpoint_caches_mp3_on_disk(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import tts

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    synth_calls = 0

    async def fake_run_edge_tts(text: str, voice: str, out_path: Path) -> None:
        nonlocal synth_calls
        synth_calls += 1
        out_path.write_bytes(b"ID3-FAKE-MP3-AUDIO-" + voice.encode("utf-8") + b"-" + text[:16].encode("utf-8"))

    monkeypatch.setattr(tts, "_run_edge_tts", fake_run_edge_tts)

    r1 = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/tts")
    assert r1.status_code == 200
    assert r1.headers["content-type"].startswith("audio/mpeg")
    assert r1.content.startswith(b"ID3-FAKE-MP3-AUDIO-")
    assert synth_calls == 1

    # Segunda llamada debe servir desde cache en disco sin volver a sintetizar
    r2 = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/tts")
    assert r2.status_code == 200
    assert r2.content == r1.content
    assert synth_calls == 1


def test_chat_tutor_endpoints_and_history(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    def fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        sys_msg = messages[0]["content"]
        assert "Modelo OSI" in sys_msg
        return AiCompletion(
            text="Piensa en que capa agrega direcciones IP logicas frente a direcciones MAC fisicas.",
            provider="gemini",
            model="gemini-2.5-flash",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_chat)

    post_res = client.post(
        "/api/v1/chat/cl-pucv-inf2324-ccna1",
        json={"message": "¿Cual es la diferencia entre capa 2 y capa 3?", "node_id": "B1-P2"},
    )
    assert post_res.status_code == 200
    pdata = post_res.json()
    assert pdata["provider"] == "gemini"
    assert pdata["user_message"]["role"] == "user"
    assert pdata["assistant_message"]["role"] == "assistant"

    hist_res = client.get("/api/v1/chat/cl-pucv-inf2324-ccna1")
    assert hist_res.status_code == 200
    hist = hist_res.json()
    assert len(hist) == 2

    del_res = client.delete("/api/v1/chat/cl-pucv-inf2324-ccna1")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] == 2
    assert client.get("/api/v1/chat/cl-pucv-inf2324-ccna1").json() == []


def test_ingest_local_md_and_txt_creates_active_course_with_6_to_12_nodes(client: TestClient) -> None:
    md_content = (
        b"# Bloque 1: Clases, Objetos y Encapsulamiento en Java\n"
        b"En Java todo gira en torno a clases que actuan como planos y objetos que viven en el heap. "
        b"El encapsulamiento protege los atributos con modificadores private y expone metodos publicos.\n\n"
        b"# Bloque 2: Herencia y Polimorfismo\n"
        b"Una subclase extiende a su superclase con extends y puede sobrescribir metodos con @Override "
        b"para que el despacho dinamico ejecute la implementacion correcta en tiempo de ejecucion.\n\n"
        b"# Bloque 3: Interfaces y Clases Abstractas\n"
        b"Las interfaces definen contratos puros que cualquier clase puede implementar con implements, "
        b"permitiendo desacoplar componentes y aplicar polimorfismo sin herencia multiple de estado.\n"
    )

    txt_content = (
        b"Colecciones Genericas y Excepciones en Java.\n\n"
        b"ArrayList ofrece acceso indexado rapido mientras HashMap asocia claves unicas a valores mediante hashCode y equals. "
        b"El manejo de errores distingue entre Checked Exceptions que obligan a usar try-catch o throws, "
        b"y RuntimeExceptions para errores de programacion."
    )

    res = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2236",
            "title": "Programacion Avanzada en Java",
            "career_id": "cl-pucv-inf-2022",
            "world_metaphor": "Fabrica Modular JVM",
        },
        files=[
            ("files", ("apuntes_poo.md", md_content, "text/markdown")),
            ("files", ("colecciones.txt", txt_content, "text/plain")),
        ],
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["course_code"] == "INF2236"
    assert data["status"] == "active"
    assert 6 <= data["node_count"] <= 12
    assert data["chunks_indexed"] >= 4
    assert len(data["processed_files"]) == 2

    tree_res = client.get(f"/api/v1/courses/{data['course_id']}/tree")
    assert tree_res.status_code == 200
    tree = tree_res.json()
    assert 6 <= len(tree["nodes"]) <= 12
    branches = {n["branch"] for n in tree["nodes"]}
    assert "theory" in branches
    assert "practice" in branches

    # Verificar que la exportacion del pack nunca incluye los archivos originales ni rutas
    exp_res = client.get(f"/api/v1/courses/{data['course_id']}/export")
    assert exp_res.status_code == 200
    exp_str = json.dumps(exp_res.json())
    assert "apuntes_poo.md" not in exp_str
    assert "colecciones.txt" not in exp_str


def test_reingest_cleans_stale_nodes_filters_separators_and_manages_files(client: TestClient) -> None:
    # 1. Instalar un pack con nodos viejos (OLD1, N1, N2, N3, N4, N5) en local-inf2236
    initial_pack = {
        "schema_version": "1.0",
        "id": "local-inf2236",
        "course_code": "INF2236",
        "title": "Programacion Avanzada en Java",
        "language": "es",
        "engine_type": "concept_tree",
        "metadata": {
            "university_id": "local",
            "career_ids": ["cl-pucv-inf-2022"],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
            "world_metaphor": "Fabrica JVM",
        },
        "nodes": [
            {
                "id": nid,
                "parent_ids": [] if nid == "OLD1" else ["OLD1"],
                "branch": "theory",
                "block": "Bloque 1",
                "title": f"Titulo {nid}",
                "summary": "Resumen",
                "story_script": "Historia inicial conversada.",
                "eval_prompts": [{"id": "q1", "question": "¿Que es?", "rubric_points": ["Punto clave"]}],
            }
            for nid in ("OLD1", "N1", "N2", "N3", "N4", "N5")
        ],
    }
    inst = client.post("/api/v1/courses/install-pack", json=initial_pack)
    assert inst.status_code == 200

    # Subir best_score de N1 y OLD1 para comprobar que replace limpia OLD1 y reinicia N1 (sin reciclar progreso viejo)
    ev1 = client.post(
        "/api/v1/study/local-inf2236/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Punto clave"}], "score": 9.0},
    )
    assert ev1.status_code == 200
    ev_old = client.post(
        "/api/v1/study/local-inf2236/OLD1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Punto clave"}], "score": 8.5},
    )
    assert ev_old.status_code == 200

    # 2. Re-ingestar con lineas separadoras '---' y '***'
    md_with_separators = (
        b"# ---\n"
        b"---\n"
        b"Arquitectura de Clases y Encapsulamiento en Java con modificadores de acceso y metodos seguros.\n\n"
        b"## ===\n"
        b"***\n"
        b"Polimorfismo dinamico e interfaces desacopladas para diseno modular en sistemas empresariales.\n"
    )
    txt_extra = (
        b"---\n"
        b"Manejo de Excepciones Checked y Runtime en flujos transaccionales de entrada y salida.\n"
    )

    re_res = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2236",
            "title": "Programacion Avanzada en Java",
            "career_id": "cl-pucv-inf-2022",
            "world_metaphor": "Fabrica Modular JVM",
        },
        files=[
            ("files", ("guia_1.md", md_with_separators, "text/markdown")),
            ("files", ("guia_2.txt", txt_extra, "text/plain")),
        ],
    )
    assert re_res.status_code == 200

    tree = client.get("/api/v1/courses/INF2236/tree").json()
    node_ids = {n["id"] for n in tree["nodes"]}
    assert "OLD1" not in node_ids
    assert "OLD1" not in tree["progress"]
    # En modo replace completo, aunque el nuevo arbol reutilice ID 'N1', su progreso se reinicia limpio (v1.5.6)
    assert "N1" in node_ids
    assert tree["progress"]["N1"]["best_score"] == 0.0
    assert tree["progress"]["N1"]["mastery_level"] == 0

    # Ningun nodo puede llamarse '---', '===' ni tener menos de 3 caracteres alfanumericos
    for n in tree["nodes"]:
        assert n["title"] not in ("---", "===", "***")
        assert sum(1 for c in n["title"] if c.isalnum()) >= 3

    # 3. GET /api/v1/courses/{course_id}/files funciona tanto por course_code como por course_id
    files_by_code = client.get("/api/v1/courses/INF2236/files")
    assert files_by_code.status_code == 200
    f_list = files_by_code.json()["files"]
    assert [f["filename"] for f in f_list] == ["guia_1.md", "guia_2.txt"]
    assert all(f["sections"] >= 1 and f["chars"] > 10 for f in f_list)

    # 4. DELETE /api/v1/courses/{course_id}/files/{filename}
    del_res = client.delete("/api/v1/courses/INF2236/files/guia_1.md")
    assert del_res.status_code == 200
    del_data = del_res.json()
    assert del_data["deleted_file"] == "guia_1.md"
    assert del_data["remaining_files"] == 1
    assert [f["filename"] for f in del_data["files"]] == ["guia_2.txt"]


def test_regenerate_questions_endpoint_updates_node_prompts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    tree_before = client.get("/api/v1/courses/cl-pucv-inf2324-ccna1/tree").json()
    node_before = next(n for n in tree_before["nodes"] if n["id"] == "B1-P2")
    orig_prompts = node_before["eval_prompts"]

    # Fallback determinista (sin IA) genera preguntas nuevas conservando id y rubric_points
    regen_fallback = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-questions")
    assert regen_fallback.status_code == 200
    fb_data = regen_fallback.json()
    assert fb_data["provider"] == "local_fallback"
    assert len(fb_data["eval_prompts"]) == len(orig_prompts)
    for old_p, new_p in zip(orig_prompts, fb_data["eval_prompts"], strict=True):
        assert new_p["id"] == old_p["id"]
        assert new_p["rubric_points"] == old_p["rubric_points"]
        assert new_p["question"] != old_p["question"]

    # Con IA mockeada actualiza eval_prompts_json en SQLite
    def fake_complete_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        payload = {
            "eval_prompts": [
                {
                    "id": p["id"],
                    "question": f"Caso NetTower IA ({p['id']}): ¿como diagnosticarias esta capa?",
                    "rubric_points": p["rubric_points"],
                }
                for p in orig_prompts
            ]
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    regen_ai = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-questions")
    assert regen_ai.status_code == 200
    ai_data = regen_ai.json()
    assert ai_data["provider"] == "groq"
    assert ai_data["eval_prompts"][0]["question"].startswith("Caso NetTower IA")

    tree_after = client.get("/api/v1/courses/cl-pucv-inf2324-ccna1/tree").json()
    node_after = next(n for n in tree_after["nodes"] if n["id"] == "B1-P2")
    assert node_after["eval_prompts"][0]["question"].startswith("Caso NetTower IA")


def test_ingest_local_append_mode_adds_files_and_nodes_preserving_progress(client: TestClient) -> None:
    # 1. Ingesta inicial (replace) con archivo de Semana 1
    week1_md = (
        b"# Bloque 1: Clases y Encapsulamiento en Java\n"
        b"Las clases definen atributos privados y metodos publicos que protegen el invariante de cada objeto en memoria.\n\n"
        b"# Bloque 2: Herencia y Polimorfismo Dinamico\n"
        b"Las subclases especializan el comportamiento con @Override permitiendo despacho dinamico en tiempo de ejecucion.\n"
    )
    res1 = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2236",
            "title": "Programacion Avanzada en Java",
            "career_id": "cl-pucv-inf-2022",
            "world_metaphor": "Fabrica Modular JVM",
            "mode": "replace",
        },
        files=[("files", ("semana_1_poo.md", week1_md, "text/markdown"))],
    )
    assert res1.status_code == 200, res1.text
    d1 = res1.json()
    assert d1["mode"] == "replace"
    initial_node_count = d1["node_count"]
    assert initial_node_count >= 6

    # 2. Llevar N1 a mastery_level = 2 y training_reps = 3
    # Primer intento aprobado -> mastery_level = 1 (entra en cooldown)
    ev1 = client.post(
        "/api/v1/study/INF2236/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta completa"}], "score": 9.0, "cooldown_mode": "urgency"},
    )
    assert ev1.status_code == 200
    assert ev1.json()["progress"]["mastery_level"] == 1

    # Tres intentos durante cooldown -> suben training_reps a 3 sin subir mastery_level
    for rep in range(1, 4):
        ev_rep = client.post(
            "/api/v1/study/INF2236/N1/evaluate",
            json={"answers": [{"prompt_id": "q1", "text": "Practica en cooldown"}], "score": 8.5, "cooldown_mode": "urgency"},
        )
        assert ev_rep.status_code == 200
        assert ev_rep.json()["progress"]["mastery_level"] == 1
        assert ev_rep.json()["progress"]["training_reps"] == rep

    # Expirar cooldown en SQLite para subir a mastery_level = 2
    from app.db.database import _connect

    conn = _connect()
    try:
        conn.execute(
            "UPDATE node_progress SET next_review_at = '2020-01-01T00:00:00Z' WHERE course_id = ? AND node_id = 'N1';",
            (d1["course_id"],),
        )
        conn.commit()
    finally:
        conn.close()

    ev2 = client.post(
        "/api/v1/study/INF2236/N1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Validacion tras cooldown"}], "score": 9.5, "cooldown_mode": "urgency"},
    )
    assert ev2.status_code == 200
    assert ev2.json()["progress"]["mastery_level"] == 2
    assert ev2.json()["progress"]["training_reps"] == 3

    # 3. Ingesta incremental (mode="append") con archivo de Semana 2
    week2_txt = (
        b"# Concurrencia, Hilos y Sincronizacion en la JVM\n"
        b"Los hilos comparten el heap y requieren bloques synchronized o Locks explicitos para evitar condiciones de carrera.\n\n"
        b"# Ejecutores, Futures y CompletableFuture\n"
        b"ExecutorService administra pools de hilos reutilizables mientras CompletableFuture encadena tareas asincronas sin bloquear.\n"
    )
    res2 = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2236",
            "title": "Programacion Avanzada en Java",
            "career_id": "cl-pucv-inf-2022",
            "mode": "append",
        },
        files=[("files", ("semana_2_concurrencia.md", week2_txt, "text/markdown"))],
    )
    assert res2.status_code == 200, res2.text
    d2 = res2.json()
    assert d2["mode"] == "append"
    assert d2["added_nodes"] >= 2
    assert d2["node_count"] == initial_node_count + d2["added_nodes"]

    # 4. GET /files suma ambos archivos
    files_res = client.get("/api/v1/courses/INF2236/files")
    assert files_res.status_code == 200
    filenames = [f["filename"] for f in files_res.json()["files"]]
    assert filenames == ["semana_1_poo.md", "semana_2_concurrencia.md"]

    # 5. GET /tree contiene los nodos nuevos conectados y preserva N1 en mastery_level=2 y training_reps=3
    tree_res = client.get("/api/v1/courses/INF2236/tree")
    assert tree_res.status_code == 200
    tree = tree_res.json()
    assert len(tree["nodes"]) == d2["node_count"]
    all_node_ids = {n["id"] for n in tree["nodes"]}
    new_nodes = [n for n in tree["nodes"] if n["id"].startswith("A")]
    assert len(new_nodes) == d2["added_nodes"]
    for nn in new_nodes:
        assert len(nn["parent_ids"]) >= 1
        assert all(pid in all_node_ids for pid in nn["parent_ids"])

    n1_prog = tree["progress"]["N1"]
    assert n1_prog["mastery_level"] == 2
    assert n1_prog["training_reps"] == 3
    assert n1_prog["best_score"] == 9.5


def test_tts_timings_endpoint_and_cleanup_on_regenerate(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import tts

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    async def fake_run_edge_tts_with_timings(text: str, voice: str, out_path: Path) -> list[dict[str, Any]]:
        out_path.write_bytes(b"ID3-FAKE-MP3-" + voice.encode("utf-8"))
        sentences = tts.split_story_sentences(text)
        return [
            {"text": s, "start": round(i * 2.5, 3), "end": round((i + 1) * 2.5, 3)}
            for i, s in enumerate(sentences)
        ]

    monkeypatch.setattr(tts, "_run_edge_tts", fake_run_edge_tts_with_timings)

    tts_res = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/tts")
    assert tts_res.status_code == 200

    timings_res = client.get("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/tts-timings")
    assert timings_res.status_code == 200
    tdata = timings_res.json()
    assert tdata["course_id"] == "cl-pucv-inf2324-ccna1"
    assert tdata["node_id"] == "B1-P2"
    assert len(tdata["timings"]) >= 2
    assert tdata["timings"][0]["start"] == 0.0
    assert tdata["timings"][0]["end"] == 2.5

    # Al regenerar la historia se limpia el cache (.mp3 y .timings.json) de la historia anterior
    regen_res = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-story")
    assert regen_res.status_code == 200
    after_timings = client.get("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/tts-timings").json()
    assert after_timings["timings"] == []
    # Incluso sin cache en disco, words devuelve tiempos proporcionales por palabra (nunca vacio)
    assert len(after_timings["words"]) >= 10
    assert after_timings["words"][0]["start"] == 0.0
    assert after_timings["words"][0]["end"] > 0.0


def test_chat_tutor_injects_nodes_index_and_extracts_suggested_nodes(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    def fake_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        sys_msg = messages[0]["content"]
        # Verifica que el indice de nodos del ramo fue inyectado en el system_prompt
        assert "[[node:B1-P1|" in sys_msg
        assert "[[node:B1-P2|" in sys_msg
        assert "PROHIBIDO usar emojis" in sys_msg
        return AiCompletion(
            text=(
                "Para dominar las capas revisa primero [[node:B1-P1|Topologias y Dispositivos]] "
                "y luego profundiza en [[node:B1-P2|Modelo OSI vs TCP/IP]]."
            ),
            provider="groq",
            model="llama-3.3-70b-versatile",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_chat)

    res = client.post(
        "/api/v1/chat/cl-pucv-inf2324-ccna1",
        json={"message": "¿Donde puedo aprender el modelo OSI?"},
    )
    assert res.status_code == 200
    data = res.json()
    assert len(data["suggested_nodes"]) == 2
    assert data["suggested_nodes"][0]["id"] == "B1-P1"
    assert data["suggested_nodes"][1]["id"] == "B1-P2"


def test_pedagogical_styles_in_regenerate_story_and_questions(client: TestClient) -> None:
    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    # Cambiar perfil a explanation_style='direct' y question_style='direct'
    p1 = client.patch(
        "/api/v1/profile",
        json={"explanation_style": "direct", "question_style": "direct"},
    )
    assert p1.status_code == 200

    s_direct = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-story")
    assert s_direct.status_code == 200
    assert "Imagina" not in s_direct.json()["story_script"]

    q_direct = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-questions")
    assert q_direct.status_code == 200
    assert len(q_direct.json()["eval_prompts"]) >= 1

    # Cambiar perfil a explanation_style='structured' y question_style='scenario'
    p2 = client.patch(
        "/api/v1/profile",
        json={"explanation_style": "structured", "question_style": "scenario"},
    )
    assert p2.status_code == 200

    s_struct = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-story")
    assert s_struct.status_code == 200
    story_txt = s_struct.json()["story_script"]
    assert "Concepto central:" in story_txt
    assert "Causa y efecto:" in story_txt
    assert "Ejemplo concreto:" in story_txt

    q_scen = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P2/regenerate-questions")
    assert q_scen.status_code == 200
    assert q_scen.json()["eval_prompts"][0]["question"] != q_direct.json()["eval_prompts"][0]["question"]


def test_tts_word_boundary_timings_saved_and_returned(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import tts

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    client.post("/api/v1/courses/install-pack", json=demo_pack)

    async def fake_run_edge_tts_words(text: str, voice: str, out_path: Path) -> dict[str, Any]:
        out_path.write_bytes(b"ID3-WORDS-MP3-" + voice.encode("utf-8"))
        words = [w for w in text.split() if w][:6]
        word_events = [
            {"text": w, "start": round(i * 0.3, 3), "end": round((i + 1) * 0.3, 3)}
            for i, w in enumerate(words)
        ]
        sentences = tts._group_word_boundaries_into_sentences(text, word_events)
        return {"sentences": sentences, "words": word_events}

    monkeypatch.setattr(tts, "_run_edge_tts", fake_run_edge_tts_words)

    synth = client.post("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P1/tts")
    assert synth.status_code == 200

    t_res = client.get("/api/v1/study/cl-pucv-inf2324-ccna1/B1-P1/tts-timings")
    assert t_res.status_code == 200
    payload = t_res.json()
    assert len(payload["words"]) == 6
    assert payload["words"][0]["start"] == 0.0
    assert payload["words"][0]["end"] == 0.3
    assert len(payload["sentences"]) >= 1


def test_detect_engine_type_java_sql_and_concept_tree() -> None:
    from app.services.ingest import ExtractedChunk, detect_engine_type

    java_chunks = [
        ExtractedChunk(
            source_file="Guia1.md",
            section_title="Herencia y Polimorfismo",
            content="public class Animal { public static void main(String[] args) { System.out.println(1); } }",
        )
    ]
    eng_java, lang_java = detect_engine_type("INF2236", "Programacion Avanzada en Java", java_chunks)
    assert eng_java == "code_lab"
    assert lang_java == "java"

    sql_chunks = [
        ExtractedChunk(
            source_file="Consultas.md",
            section_title="Modelo Relacional",
            content="CREATE TABLE alumnos (id INT PRIMARY KEY); SELECT nombre FROM alumnos INNER JOIN cursos GROUP BY id;",
        )
    ]
    eng_sql, lang_sql = detect_engine_type("INF2240", "Bases de Datos Relacionales", sql_chunks)
    assert eng_sql == "code_lab"
    assert lang_sql == "sql"

    concept_chunks = [
        ExtractedChunk(
            source_file="Redes.md",
            section_title="Capas OSI",
            content="El modelo OSI divide las comunicaciones de red en siete capas jerarquicas desde la capa fisica.",
        )
    ]
    eng_concept, lang_concept = detect_engine_type("INF2324", "Redes de Computadores", concept_chunks)
    assert eng_concept == "concept_tree"
    assert lang_concept == "text"


def test_code_lab_ingest_generates_code_challenges_and_tree_returns_engine_type(client: TestClient) -> None:
    java_notes = (
        b"# Clases, Constructores y Encapsulamiento en Java\n"
        b"public class CuentaBancaria { private double saldo; public void depositar(double monto) {} }\n"
        b"El encapsulamiento protege el invariante del objeto usando atributos private y metodos publicos.\n\n"
        b"# Herencia, Polimorfismo y Sobrescritura con @Override\n"
        b"class CuentaAhorro extends CuentaBancaria implements Auditable { @Override public void depositar(double m) {} }\n"
        b"El despacho dinamico en la JVM invoca la implementacion real del objeto en el heap.\n\n"
        b"# Excepciones Checked vs RuntimeException\n"
        b"Los bloques try { ... } catch (IOException e) { ... } obligan a declarar o capturar errores verificados.\n"
    )

    res = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2236",
            "title": "Programacion Orientada a Objetos en Java",
            "career_id": "cl-pucv-inf-2022",
            "engine_type": "auto",
        },
        files=[("files", ("apuntes_java.md", java_notes, "text/markdown"))],
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["engine_type"] == "code_lab"
    assert body["detected_language"] == "java"

    tree_res = client.get("/api/v1/courses/INF2236/tree")
    assert tree_res.status_code == 200
    tree = tree_res.json()
    assert tree["engine_type"] == "code_lab"
    assert len(tree["nodes"]) >= 6

    theory_nodes = [n for n in tree["nodes"] if n["branch"] == "theory"]
    practice_nodes = [n for n in tree["nodes"] if n["branch"] == "practice"]
    assert len(theory_nodes) >= 4
    assert len(practice_nodes) >= 1

    # Nodos theory combinan concept + desafios de codigo con starter_code
    t_prompts = theory_nodes[0]["eval_prompts"]
    t_types = {p["challenge_type"] for p in t_prompts}
    assert "concept" in t_types
    assert bool(t_types & {"debug", "trace", "implement"})
    code_prompts = [p for p in t_prompts if p["challenge_type"] in ("debug", "trace", "implement")]
    assert all(p["language"] == "java" and p["starter_code"] is not None for p in code_prompts)
    # debug y trace llevan el codigo completo; implement lleva comentario breve de 1 linea o vacio (sin esqueleto resuelto)
    for p in code_prompts:
        if p["challenge_type"] in ("debug", "trace"):
            assert len(p["starter_code"]) > 20 and "class " in p["starter_code"]
        elif p["challenge_type"] == "implement":
            assert "TODO" not in p["starter_code"]

    # Nodos practice tienen desafios debug/implement con starter_code cumpliendo la regla
    p_prompts = practice_nodes[0]["eval_prompts"]
    assert all(p["challenge_type"] in ("debug", "implement", "trace") for p in p_prompts)
    for p in p_prompts:
        if p["challenge_type"] == "debug":
            assert p["starter_code"] and "class " in p["starter_code"]
        elif p["challenge_type"] == "implement":
            assert p["starter_code"] is not None and "TODO" not in p["starter_code"]

    # Regenerar preguntas en code_lab produce nuevo starter_code distinto
    prev_debug = next(p for p in t_prompts if p["challenge_type"] == "debug")
    regen_res = client.post(f"/api/v1/study/INF2236/{theory_nodes[0]['id']}/regenerate-questions")
    assert regen_res.status_code == 200
    regen_prompts = regen_res.json()["eval_prompts"]
    new_debug = next(p for p in regen_prompts if p["id"] == prev_debug["id"])
    assert new_debug["challenge_type"] == "debug"
    assert new_debug["starter_code"] != prev_debug["starter_code"]


def test_evaluate_with_ai_normalizes_score_to_10_when_100_percent_covered_without_imprecisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    def fake_complete_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        # El LLM devuelve 9.5 aunque cubrio todos los rubric_points y no puso imprecisions
        payload = {
            "score": 9.5,
            "covered_points": ["q1::0", "q1::1", "q2::0"],
            "imprecisions": [],
            "re_explanation": "",
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    res = ai_router.evaluate_with_ai(
        node_title="Arreglos y Constructores en Java",
        story_script="En Java los arreglos tienen tamano fijo y los constructores inicializan el estado.",
        eval_prompts=[
            {"id": "q1", "question": "Explica arreglos", "rubric_points": ["Tamano fijo", "Indices 0..n-1"]},
            {"id": "q2", "question": "Implementa constructor", "rubric_points": ["Inicializa atributos"]},
        ],
        answers_by_prompt={"q1": "Tamano fijo e indices desde 0", "q2": "public Foo() { this.x = 1; }"},
        engine_type="code_lab",
    )
    assert res["score"] == 10.0
    assert res["imprecisions"] == []
    assert set(res["covered_points"]) == {"q1::0", "q1::1", "q2::0"}


def test_career_detail_includes_course_progress_summary(client: TestClient) -> None:
    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    inst = client.post("/api/v1/courses/install-pack", json=demo_pack)
    assert inst.status_code == 200

    # Evaluar B1-P1 una vez para que cuente como 'started' (mastery_level = 1)
    ev = client.post(
        "/api/v1/study/cl-pucv-inf2324-ccna1/B1-P1/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta completa"}], "score": 9.0},
    )
    assert ev.status_code == 200

    career_res = client.get("/api/v1/careers/cl-pucv-inf-2022")
    assert career_res.status_code == 200
    career_data = career_res.json()
    assert "course_progress" in career_data
    prog_inf2324 = career_data["course_progress"].get("INF2324")
    assert prog_inf2324 is not None
    assert prog_inf2324["total"] == len(demo_pack["nodes"])
    assert prog_inf2324["started"] == 1
    assert prog_inf2324["mastered"] == 0


def test_exam_route_generation_persistence_and_uncovered_topics(client: TestClient) -> None:
    from datetime import date, timedelta

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    inst = client.post("/api/v1/courses/install-pack", json=demo_pack)
    assert inst.status_code == 200
    cid = "cl-pucv-inf2324-ccna1"

    missing = client.get(f"/api/v1/courses/{cid}/exam-route")
    assert missing.status_code == 404

    exam_dt = (date.today() + timedelta(days=5)).isoformat()
    created = client.post(
        f"/api/v1/courses/{cid}/exam-route",
        json={
            "exam_date": exam_dt,
            "hours_per_day": 3.0,
            "goal": "Necesito 3.5 para aprobar con 4.0",
            "exam_topics": "Ethernet y direcciones MAC\nBGP multihoming avanzado",
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["course_id"] == cid
    assert body["exam_date"] == exam_dt
    assert body["days_left"] == 5
    assert body["recommended_cooldown_mode"] == "urgency"
    assert len(body["days"]) >= 1
    valid_ids = {n["id"] for n in demo_pack["nodes"]}
    step_ids = [s["node_id"] for d in body["days"] for s in d["steps"] if s["node_id"]]
    assert step_ids
    assert all(nid in valid_ids for nid in step_ids)
    assert any("BGP" in t for t in body["uncovered_topics"])

    fetched = client.get(f"/api/v1/courses/{cid}/exam-route")
    assert fetched.status_code == 200
    assert fetched.json()["strategy_summary"] == body["strategy_summary"]
    assert fetched.json()["days"] == body["days"]


def test_exam_route_with_ai_sanitizes_unknown_node_ids(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, timedelta

    from app.services import ai_router

    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    inst = client.post("/api/v1/courses/install-pack", json=demo_pack)
    assert inst.status_code == 200
    cid = "cl-pucv-inf2324-ccna1"
    valid_first = demo_pack["nodes"][0]["id"]
    exam_dt = (date.today() + timedelta(days=3)).isoformat()

    def fake_complete_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        payload = {
            "strategy_summary": "Enfócate primero en bases y luego en el simulacro práctico.",
            "recommended_cooldown_mode": "urgency",
            "days": [
                {
                    "day_label": "Día 1 (Hoy)",
                    "date": date.today().isoformat(),
                    "focus": "Fundamentos clave",
                    "steps": [
                        {
                            "node_id": valid_first,
                            "node_title": "Cualquier titulo",
                            "branch": "theory",
                            "action": "study_and_eval",
                            "target_mastery": 1,
                            "estimated_minutes": 40,
                            "reason": "Base obligatoria.",
                        },
                        {
                            "node_id": "NODO-INEXISTENTE-999",
                            "node_title": "Repaso externo puntual",
                            "branch": "review",
                            "action": "custom",
                            "target_mastery": 2,
                            "estimated_minutes": 20,
                            "reason": "Complemento fuera del árbol.",
                        },
                    ],
                }
            ],
            "uncovered_topics": [],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    res = client.post(
        f"/api/v1/courses/{cid}/exam-route",
        json={"exam_date": exam_dt, "hours_per_day": 2.5},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["provider"] == "groq"
    steps = data["days"][0]["steps"]
    assert steps[0]["node_id"] == valid_first
    assert steps[0]["node_title"] == demo_pack["nodes"][0]["title"]
    assert steps[1]["node_id"] is None


def test_spa_index_sets_no_cache_header(client: TestClient) -> None:
    res = client.get("/")
    if res.status_code == 200:
        cc = res.headers.get("cache-control", "").lower()
        assert "no-cache" in cc


def test_evaluate_with_ai_and_endpoint_return_prompt_reviews_code_fixes_and_routing_suggestion(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    code_pack = {
        "schema_version": "1.0",
        "id": "local-inf2236-eval",
        "course_code": "INF2236",
        "title": "Programacion Avanzada en Java",
        "language": "es",
        "engine_type": "code_lab",
        "metadata": {
            "university_id": "local",
            "career_ids": ["cl-pucv-inf-2022"],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
            "world_metaphor": "Fabrica Modular JVM",
        },
        "nodes": [
            {
                "id": "N1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Bloque 1 · POO",
                "title": "Comparacion de Objetos y Polimorfismo",
                "summary": "Uso de equals() y @Override en Java",
                "story_script": (
                    "En Java, **equals()** compara contenido mientras `==` compara referencias. "
                    "Al sobrescribir con **@Override** se garantiza despacho dinamico."
                ),
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Explica la diferencia entre == y equals() en Java.",
                        "rubric_points": ["Diferencia referencia vs contenido", "Menciona NullPointerException"],
                        "challenge_type": "concept",
                        "language": "java",
                        "starter_code": None,
                    },
                    {
                        "id": "q2",
                        "question": "Corrige el bug de comparacion de Strings en el siguiente validador.",
                        "rubric_points": ["Reemplaza == por equals()", "Valida null de forma segura"],
                        "challenge_type": "debug",
                        "language": "java",
                        "starter_code": (
                            "public class Validador {\n"
                            "    public boolean esIgual(String a, String b) {\n"
                            "        return a == b;\n"
                            "    }\n"
                            "}"
                        ),
                    },
                ],
            }
        ],
    }
    inst = client.post("/api/v1/courses/install-pack", json=code_pack)
    assert inst.status_code == 200

    # 1. Con IA devolviendo prompt_reviews, code_fixes, corrected_solution y routing_suggestion
    def fake_complete_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        payload = {
            "score": 6.5,
            "covered_points": ["q1::0", "q1::1"],
            "imprecisions": ["En q2 mantuviste a == b sin usar equals() ni validar null."],
            "re_explanation": "Recuerda que en Java los Strings son objetos y deben compararse con equals().",
            "routing_suggestion": "Revisa la corrección línea por línea de la Pregunta 2 y reintenta este nodo.",
            "prompt_reviews": [
                {
                    "prompt_id": "q1",
                    "status": "passed",
                    "diagnosis": "Explicaste correctamente la diferencia entre referencia en memoria y contenido.",
                    "code_fixes": [],
                    "corrected_solution": None,
                },
                {
                    "prompt_id": "q2",
                    "status": "failed",
                    "diagnosis": "Dejaste la comparación por referencia == que falla con instancias distintas.",
                    "code_fixes": [
                        {
                            "broken_snippet": "return a == b;",
                            "fixed_snippet": "return a != null && a.equals(b);",
                            "why": "Este cambio permite comparar el valor de los Strings y evita un NullPointerException si a es null.",
                        }
                    ],
                    "corrected_solution": (
                        "```java\n"
                        "public class Validador {\n"
                        "    public boolean esIgual(String a, String b) {\n"
                        "        return a != null && a.equals(b);\n"
                        "    }\n"
                        "}\n"
                        "```"
                    ),
                },
            ],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    ev_res = client.post(
        "/api/v1/study/local-inf2236-eval/N1/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "== compara referencias en memoria y equals compara contenido evitando null"},
                {"prompt_id": "q2", "text": "public class Validador { public boolean esIgual(String a, String b) { return a == b; } }"},
            ],
            "cooldown_mode": "semester",
        },
    )
    assert ev_res.status_code == 200
    body = ev_res.json()
    assert body["score"] == 6.5
    assert body["routing_suggestion"] == "Revisa la corrección línea por línea de la Pregunta 2 y reintenta este nodo."
    assert len(body["prompt_reviews"]) == 2

    pr1, pr2 = body["prompt_reviews"]
    assert pr1["prompt_id"] == "q1"
    assert pr1["status"] == "passed"
    assert pr1["code_fixes"] == []
    assert pr1["corrected_solution"] is None

    assert pr2["prompt_id"] == "q2"
    assert pr2["status"] == "failed"
    assert len(pr2["code_fixes"]) == 1
    assert pr2["code_fixes"][0]["broken_snippet"] == "return a == b;"
    assert pr2["code_fixes"][0]["fixed_snippet"] == "return a != null && a.equals(b);"
    assert "Este cambio permite" in pr2["code_fixes"][0]["why"]
    # Los fences ```java ... ``` se limpian para renderizar el codigo directo en CodeMirror
    assert pr2["corrected_solution"] is not None
    assert "```" not in pr2["corrected_solution"]
    assert "a.equals(b)" in pr2["corrected_solution"]

    # 2. Fallback determinista limpio cuando el proveedor falla
    def fake_fail(*_args: Any, **_kwargs: Any) -> AiCompletion:
        raise ai_router.AiProviderError("Sin conexion")

    monkeypatch.setattr(ai_router, "complete_chat", fake_fail)

    fb_res = client.post(
        "/api/v1/study/local-inf2236-eval/N1/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "Diferencia referencia vs contenido y NullPointerException"},
                {"prompt_id": "q2", "text": "return a == b;"},
            ],
            "cooldown_mode": "semester",
        },
    )
    assert fb_res.status_code == 200
    fb_body = fb_res.json()
    assert fb_body["evaluated_by"] == "local_fallback"
    assert fb_body["routing_suggestion"]
    assert len(fb_body["prompt_reviews"]) == 2
    fb_q2 = next(r for r in fb_body["prompt_reviews"] if r["prompt_id"] == "q2")
    assert fb_q2["status"] in ("failed", "partial")
    assert len(fb_q2["code_fixes"]) >= 1
    assert fb_q2["corrected_solution"] is not None


def test_sanitize_code_prompt_strips_duplicate_code_and_formats_multiline_starter() -> None:
    from app.services.ai_router import sanitize_code_prompt
    from app.services.ingest import _normalize_prompt_item

    one_line_starter = (
        "public class Cuenta { private int saldo; public Cuenta(int saldo) { saldo = saldo; } "
        "public int getSaldo() { return saldo; } }"
    )
    duplicated_question = (
        f"[Debugging JAVA] Corrige el bug de sombreamiento de atributo en la siguiente clase: {one_line_starter}"
    )

    clean_q, clean_starter = sanitize_code_prompt(duplicated_question, one_line_starter, "java")

    assert clean_starter is not None
    assert "\n" in clean_starter
    assert clean_starter.count("\n") >= 4
    assert "    private int saldo;" in clean_starter
    assert "public class Cuenta" not in clean_q
    assert "getSaldo()" not in clean_q
    assert "Corrige el bug de sombreamiento" in clean_q

    # Tambien funciona cuando question trae el codigo en un bloque cercado ```java ... ```
    fenced_q = (
        "Identifica la salida exacta de este fragmento:\n"
        "```java\n"
        "public class Cuenta {\n    private int saldo;\n}\n"
        "```"
    )
    clean_q2, _ = sanitize_code_prompt(fenced_q, one_line_starter, "java")
    assert "```" not in clean_q2
    assert "private int saldo" not in clean_q2
    assert "Identifica la salida exacta" in clean_q2

    # _normalize_prompt_item aplica sanitize_code_prompt automaticamente
    norm = _normalize_prompt_item(
        {
            "id": "q1",
            "question": duplicated_question,
            "rubric_points": ["Usa this.saldo = saldo"],
            "challenge_type": "debug",
            "language": "java",
            "starter_code": one_line_starter,
        },
        p_idx=1,
        node_title="Constructores y this",
        nid="N1",
        engine_type="code_lab",
        default_language="java",
    )
    assert "public class Cuenta" not in norm["question"]
    assert norm["starter_code"].count("\n") >= 4


def test_strip_code_blocks_and_markdown_for_tts_and_code_lab_story_regeneration(
    client: TestClient,
) -> None:
    from app.services.tts import (
        split_story_sentences,
        strip_code_blocks_and_markdown_for_tts,
    )

    raw_story = (
        "En Java, el **polimorfismo dinámico** permite invocar métodos sobrescritos con **`@Override`** "
        "según el objeto real en el heap.\n\n"
        "```java\n"
        "class Animal {\n"
        "    public String sonido() {\n"
        "        return \"...\";\n"
        "    }\n"
        "}\n"
        "class Perro extends Animal {\n"
        "    @Override\n"
        "    public String sonido() {\n"
        "        return \"Guau\";\n"
        "    }\n"
        "}\n"
        "```\n\n"
        "Al usar **`super()`**, la subclase reutiliza la lógica base manteniendo el **encapsulamiento**."
    )

    cleaned = strip_code_blocks_and_markdown_for_tts(raw_story)
    assert "```" not in cleaned
    assert "**" not in cleaned
    assert "`" not in cleaned
    assert "class Animal" not in cleaned
    assert "return \"Guau\"" not in cleaned
    assert "polimorfismo dinámico" in cleaned
    assert "@Override" in cleaned
    assert "encapsulamiento" in cleaned

    sentences = split_story_sentences(raw_story)
    assert len(sentences) == 2
    assert all("class Animal" not in s and "**" not in s for s in sentences)

    # Regenerar historia en un ramo code_lab incluye **negrita** y bloque de codigo cercado con indentacion intacta
    java_notes = (
        b"# Herencia y Polimorfismo en Java\n"
        b"public class Base { public static void main(String[] args) { System.out.println(1); } }\n"
        b"Las subclases usan extends y @Override para especializar metodos.\n"
    )
    ing = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2236",
            "title": "Programacion Orientada a Objetos",
            "engine_type": "code_lab",
        },
        files=[("files", ("herencia.md", java_notes, "text/markdown"))],
    )
    assert ing.status_code == 200
    cid = ing.json()["course_id"]

    regen = client.post(f"/api/v1/study/{cid}/N1/regenerate-story")
    assert regen.status_code == 200
    new_story = regen.json()["story_script"]
    assert "**" in new_story
    assert "```java" in new_story
    assert "    private final String" in new_story


def test_detect_engine_type_identifies_language_studio_english_course() -> None:
    from app.services.ingest import ExtractedChunk, detect_engine_type

    eng_chunks = [
        ExtractedChunk(
            source_file="unit1_grammar.md",
            section_title="Unit 1: Present Simple & Verb to be",
            content=(
                "Grammar and vocabulary review: use Present Simple for daily routines and habits. "
                "Remember third person -s, do/does in questions, there is / there are and quantifiers "
                "(some, any, much, many). Includes listening and speaking practice."
            ),
        )
    ]

    assert detect_engine_type("ING9001", "Inglés 1 · Grammar & Vocabulary", eng_chunks) == (
        "language_studio",
        "en",
    )
    # También detecta por contenido de gramática/vocabulario aunque el código sea libre
    assert detect_engine_type("LIBRE01", "Preparation Workshop", eng_chunks) == (
        "language_studio",
        "en",
    )
    # No confunde un ramo técnico normal sin señales de idioma
    net_chunks = [
        ExtractedChunk(
            source_file="redes.md",
            section_title="Modelo OSI",
            content="Las tramas Ethernet operan en la capa de enlace mediante direcciones MAC.",
        )
    ]
    assert detect_engine_type("INF2324", "Redes de Computadores", net_chunks) == (
        "concept_tree",
        "text",
    )


def test_language_studio_local_ingest_and_bilingual_evaluation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    english_notes = (
        b"# Unit 1: Present Simple and Daily Routines\n"
        b"Grammar focus: Verb to be (am/is/are) and Present Simple affirmative, negative (don't/doesn't) "
        b"and interrogative (do/does). Third person singular adds -s/-es.\n\n"
        b"# Unit 2: There is / There are and Quantifiers\n"
        b"Vocabulary: classroom objects and study habits. Use some in affirmative sentences and any in "
        b"negative sentences and questions with countable and uncountable nouns.\n"
    )

    ing = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "ING9001",
            "title": "Inglés 1",
            "engine_type": "language_studio",
        },
        files=[("files", ("ing9001_units.md", english_notes, "text/markdown"))],
    )
    assert ing.status_code == 200
    ing_data = ing.json()
    assert ing_data["engine_type"] == "language_studio"
    assert ing_data["detected_language"] == "en"
    cid = ing_data["course_id"]

    tree_res = client.get(f"/api/v1/courses/{cid}/tree")
    assert tree_res.status_code == 200
    tree = tree_res.json()
    assert tree["engine_type"] == "language_studio"
    assert len(tree["nodes"]) >= 6

    first_node = tree["nodes"][0]
    assert "**" in first_node["story_script"]
    assert "```en" in first_node["story_script"]
    challenge_types = {p["challenge_type"] for p in first_node["eval_prompts"]}
    assert {"fill_blank", "translate", "speaking_prompt"}.issubset(challenge_types)
    assert all(p["language"] == "en" for p in first_node["eval_prompts"])

    captured_system_prompts: list[str] = []

    def fake_complete_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured_system_prompts.append(messages[0]["content"])
        prompts = first_node["eval_prompts"]
        payload = {
            "score": 7.8,
            "covered_points": [f"{prompts[0]['id']}::0", f"{prompts[1]['id']}::0", f"{prompts[2]['id']}::0"],
            "imprecisions": ["En la segunda respuesta faltó agregar -s en tercera persona singular ('studies')."],
            "re_explanation": "",
            "routing_suggestion": "Buen dominio comunicativo; repasa la -s de tercera persona antes de avanzar.",
            "prompt_reviews": [
                {
                    "prompt_id": prompts[0]["id"],
                    "status": "passed",
                    "diagnosis": "Completaste correctamente el cuantificador y el verbo.",
                    "code_fixes": [],
                    "corrected_solution": None,
                },
                {
                    "prompt_id": prompts[1]["id"],
                    "status": "partial",
                    "diagnosis": "Estructura clara, pero omitiste la conjugación de tercera persona singular.",
                    "code_fixes": [
                        {
                            "broken_snippet": "She study in the library every morning.",
                            "fixed_snippet": "She studies in the library every morning.",
                            "why": "Este cambio corrige la conjugación en Present Simple para tercera persona singular (she).",
                        }
                    ],
                    "corrected_solution": "She studies in the library every morning and reviews her vocabulary notes.",
                },
                {
                    "prompt_id": prompts[2]["id"],
                    "status": "passed",
                    "diagnosis": "Respuesta fluida en inglés con vocabulario pertinente a tu rutina.",
                    "code_fixes": [],
                    "corrected_solution": None,
                },
            ],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    ev = client.post(
        f"/api/v1/study/{cid}/{first_node['id']}/evaluate",
        json={
            "answers": [
                {"prompt_id": first_node["eval_prompts"][0]["id"], "text": "Is there any coffee on the table?"},
                {"prompt_id": first_node["eval_prompts"][1]["id"], "text": "She study in the library every morning."},
                {
                    "prompt_id": first_node["eval_prompts"][2]["id"],
                    "text": "I wake up at seven every day. I attend classes in the morning and study English in the afternoon.",
                },
            ],
            "cooldown_mode": "semester",
        },
    )
    assert ev.status_code == 200
    ev_body = ev.json()
    assert ev_body["passed"] is True
    assert ev_body["score"] == 7.8
    assert any("language_studio" in sp for sp in captured_system_prompts)
    assert len(ev_body["prompt_reviews"]) == len(first_node["eval_prompts"])
    pr_translate = ev_body["prompt_reviews"][1]
    assert pr_translate["status"] == "partial"
    assert pr_translate["code_fixes"][0]["fixed_snippet"] == "She studies in the library every morning."
    assert "Este cambio corrige" in pr_translate["code_fixes"][0]["why"]
    assert "She studies" in (pr_translate["corrected_solution"] or "")


def test_phrase_tts_endpoint_validation_and_english_mp3_cache(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import tts

    # 1. Rechaza texto vacio o solo espacios y texto > 1200 caracteres
    r_empty = client.post(
        "/api/v1/study/local-ing9001/tts-phrase",
        json={"text": "", "lang": "en", "accent": "us"},
    )
    assert r_empty.status_code == 422

    r_spaces = client.post(
        "/api/v1/study/local-ing9001/tts-phrase",
        json={"text": "    ", "lang": "en", "accent": "us"},
    )
    assert r_spaces.status_code == 422

    r_too_long = client.post(
        "/api/v1/study/local-ing9001/tts-phrase",
        json={"text": "a" * 1201, "lang": "en", "accent": "us"},
    )
    assert r_too_long.status_code == 422

    # 2. Sintetiza con voz neural en ingles y cachea por SHA-256
    calls: list[tuple[str, str]] = []

    async def fake_run_edge_tts(text: str, voice: str, out_path: Path) -> dict[str, Any]:
        calls.append((text, voice))
        out_path.write_bytes(b"ID3-FAKE-ENGLISH-MP3-BYTES")
        return {"sentences": [], "words": []}

    monkeypatch.setattr(tts, "_run_edge_tts", fake_run_edge_tts)

    phrase = "Complete with there is / there are: ___ ___ any coffee on the table?"
    ok_us = client.post(
        "/api/v1/study/local-ing9001/tts-phrase",
        json={"text": phrase, "lang": "en", "accent": "us"},
    )
    assert ok_us.status_code == 200
    assert ok_us.headers["content-type"].startswith("audio/mpeg")
    assert ok_us.content == b"ID3-FAKE-ENGLISH-MP3-BYTES"
    assert len(calls) == 1
    assert calls[0][1] == "en-US-AriaNeural"
    assert "blank" in calls[0][0]

    # Segunda llamada identica usa el MP3 cacheado sin invocar edge-tts de nuevo
    ok_us_cached = client.post(
        "/api/v1/study/local-ing9001/tts-phrase",
        json={"text": phrase, "lang": "en", "accent": "us"},
    )
    assert ok_us_cached.status_code == 200
    assert len(calls) == 1

    # Acento britanico selecciona en-GB-SoniaNeural
    ok_gb = client.post(
        "/api/v1/study/local-ing9001/tts-phrase",
        json={"text": "What is your daily routine?", "lang": "en", "accent": "gb"},
    )
    assert ok_gb.status_code == 200
    assert ok_gb.headers["content-type"].startswith("audio/mpeg")
    assert calls[-1][1] == "en-GB-SoniaNeural"


# ---------------- v1.2.2: Animaciones explicativas auto-adaptativas (node_storyboards) ----------------

_STORYBOARD_COURSE = "local-inf2236-anim"


def _storyboard_node(node_id: str, title: str, summary: str, story: str) -> dict[str, Any]:
    return {
        "id": node_id,
        "parent_ids": [],
        "branch": "theory",
        "block": "Bloque 1 · Animaciones",
        "title": title,
        "summary": summary,
        "story_script": story,
        "eval_prompts": [
            {
                "id": "q1",
                "question": f"Explica {title}.",
                "rubric_points": ["Punto clave"],
                "challenge_type": "concept",
                "language": "java",
                "starter_code": None,
            }
        ],
    }


def _install_storyboard_pack(client: TestClient) -> None:
    pack = {
        "schema_version": "1.0",
        "id": _STORYBOARD_COURSE,
        "course_code": "INF2236",
        "title": "Programacion Avanzada en Java y SQL",
        "language": "es",
        "engine_type": "code_lab",
        "metadata": {
            "university_id": "local",
            "career_ids": ["cl-pucv-inf-2022"],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
            "world_metaphor": "Fabrica Modular JVM",
        },
        "nodes": [
            _storyboard_node(
                "OOP",
                "Herencia, Polimorfismo y @Override",
                "Despacho dinamico con extends y super()",
                "La clase Perro extends Animal y aplica @Override sobre hablar(). "
                "Con polimorfismo, la JVM resuelve el tipo dinamico en el heap. "
                "Con super.hablar() se invoca la version de la superclase.",
            ),
            _storyboard_node(
                "ERR",
                "Excepciones con try / catch",
                "NullPointerException y stack unwinding",
                "Cuando un objeto es null, invocar un metodo lanza NullPointerException. "
                "La excepcion recorre la pila hasta encontrar un bloque try / catch. "
                "Corregir el bug implica validar antes de usar la referencia.",
            ),
            _storyboard_node(
                "SQL",
                "Consultas con SELECT y GROUP BY",
                "Orden logico FROM, WHERE, GROUP BY, HAVING y SELECT",
                "La consulta SELECT carrera, COUNT(*) FROM alumnos WHERE edad > 20 "
                "GROUP BY carrera HAVING COUNT(*) > 1 se evalua primero por FROM. "
                "Luego WHERE filtra filas y GROUP BY agrupa antes de proyectar.",
            ),
            _storyboard_node(
                "DS",
                "ArrayList y HashMap",
                "Capacidad, size y buckets",
                "Un ArrayList guarda elementos en un arreglo interno con capacidad. "
                "Un HashMap ubica cada clave en buckets usando hash(k) % N.",
            ),
        ],
    }
    res = client.post("/api/v1/courses/install-pack", json=pack)
    assert res.status_code == 200, res.text


def _assert_storyboard_contract(body: dict[str, Any]) -> None:
    assert 6 <= len(body["source_code"].splitlines()) <= 22
    assert 2 <= len(body["subgoals"]) <= 4
    assert 5 <= len(body["steps"]) <= 9
    subgoal_ids = {g["id"] for g in body["subgoals"]}
    assert all(s["subgoal_id"] in subgoal_ids for s in body["steps"])
    assert all(len(s["caption"].split()) <= 12 for s in body["steps"])
    assert any((s.get("checkpoint") or {}).get("enabled") for s in body["steps"])
    assert [s["index"] for s in body["steps"]] == list(range(len(body["steps"])))


def test_storyboard_404_then_autodetects_and_persists_variants(client: TestClient) -> None:
    _install_storyboard_pack(client)
    base = f"/api/v1/study/{_STORYBOARD_COURSE}"

    assert client.get(f"{base}/OOP/storyboard").status_code == 404
    assert client.get(f"{base}/NOPE/storyboard").status_code == 404
    assert client.post(f"{base}/NOPE/storyboard").status_code == 404

    expected = {
        "OOP": ("oop_dispatch", {"classes", "references", "heap_objects", "dispatch"}),
        "ERR": ("error_contrast", {"phase", "code_view", "exception", "call_stack"}),
        "SQL": ("sql_pipeline", {"active_clause", "pipeline_stages", "clause_sql", "columns", "rows", "note"}),
        "DS": ("data_structure", {"structure_type", "size", "capacity", "cells", "pointers", "buckets"}),
    }
    for node_id, (variant, state_keys) in expected.items():
        res = client.post(f"{base}/{node_id}/storyboard")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["variant"] == variant, (node_id, body["variant"])
        assert body["provider"] == "local_fallback"
        _assert_storyboard_contract(body)
        assert state_keys <= set(body["steps"][0]["state"].keys())
        if variant == "error_contrast":
            assert body["fixed_code"]
            assert "contrast" not in body["steps"][0]["state"]
            assert "contrast" in body["steps"][-1]["state"]
        if variant == "sql_pipeline":
            assert body["language"] == "sql"

        fetched = client.get(f"{base}/{node_id}/storyboard")
        assert fetched.status_code == 200
        assert fetched.json() == body

    # La columna legada storyboard_json / PackNode.storyboard_ref no se toca
    tree = client.get(f"/api/v1/courses/{_STORYBOARD_COURSE}/tree").json()
    assert all(n["storyboard_ref"] is None for n in tree["nodes"])


def test_storyboard_cache_vs_force_and_llm_sanitization(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    _install_storyboard_pack(client)
    base = f"/api/v1/study/{_STORYBOARD_COURSE}/OOP/storyboard"
    first = client.post(base)
    assert first.status_code == 200
    assert first.json()["provider"] == "local_fallback"

    calls: list[int] = []

    def fake_complete_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        calls.append(1)
        payload = {
            "variant": "oop_dispatch",
            "language": "java",
            "title": "Despacho de hablar()",
            "source_code": (
                "class Animal {\n"
                '  void hablar() { System.out.println("..."); }\n'
                "}\n"
                "class Perro extends Animal {\n"
                '  @Override void hablar() { System.out.println("Guau"); }\n'
                "}\n"
                "Animal a = new Perro();\n"
                "a.hablar();"
            ),
            "fixed_code": None,
            "subgoals": [{"id": "s1", "label": "Jerarquia"}, {"id": "s2", "label": "Despacho"}],
            "steps": [
                {
                    "index": i,
                    "subgoal_id": "s1" if i < 3 else "s2",
                    "active_lines": [min(8, i + 1)],
                    "caption": (
                        "Este caption es deliberadamente demasiado largo y debe quedar recortado "
                        "a doce palabras como maximo por el sanitizador"
                        if i == 0
                        else f"Paso {i} del despacho dinamico"
                    ),
                    "checkpoint": {
                        "enabled": i == 3,
                        "question": "Que metodo se ejecuta?",
                        "options": ["Animal.hablar", "Perro.hablar"],
                        "correct_index": 1,
                        "explanation": "El tipo dinamico manda.",
                    },
                    "state": {
                        "classes": [{"name": "Animal", "parent": None, "methods": ["hablar()"], "active": False}],
                        "references": [
                            {"var_name": "a", "static_type": "Animal", "dynamic_type": "Perro", "heap_id": "o1"}
                        ],
                        "heap_objects": [{"id": "o1", "class_name": "Perro", "fields": []}],
                        "dispatch": {
                            "call_expr": "a.hablar()",
                            "static_check": "Animal declara hablar()",
                            "lookup_path": ["Perro", "Animal"],
                            "resolved_class": "Perro",
                            "resolved_method": "Perro.hablar()",
                            "via_super": False,
                        },
                    },
                }
                for i in range(6)
            ],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    cached = client.post(base)
    assert cached.status_code == 200
    assert cached.json() == first.json()
    assert calls == []

    forced = client.post(f"{base}?force=true")
    assert forced.status_code == 200
    body = forced.json()
    assert calls == [1]
    assert body["provider"] == "groq"
    assert body["variant"] == "oop_dispatch"
    _assert_storyboard_contract(body)
    assert client.get(base).json()["provider"] == "groq"


def _parse_sse(text: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :])
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


def test_storyboard_stream_emits_weighted_progress_until_100(client: TestClient) -> None:
    _install_storyboard_pack(client)
    url = f"/api/v1/study/{_STORYBOARD_COURSE}/SQL/storyboard/stream"

    assert client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/NOPE/storyboard/stream").status_code == 404

    res = client.get(url)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(res.text)
    assert [e["stage"] for e in events] == ["analyzing", "generating", "validating", "done"]
    assert [e["pct"] for e in events] == [18, 52, 86, 100]
    done = events[-1]["storyboard"]
    assert done["variant"] == "sql_pipeline"
    _assert_storyboard_contract(done)

    # Persistido en SQLite por la conexion dedicada del stream
    stored = client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/SQL/storyboard")
    assert stored.status_code == 200
    assert stored.json()["updated_at"] == done["updated_at"]

    # Segunda llamada sin force usa cache (sin etapa generating)
    cached_events = _parse_sse(client.get(url).text)
    assert [e["pct"] for e in cached_events] == [18, 86, 100]
    assert cached_events[-1]["storyboard"]["updated_at"] == done["updated_at"]

    forced_events = _parse_sse(client.get(f"{url}?force=true").text)
    assert [e["pct"] for e in forced_events] == [18, 52, 86, 100]


def test_storyboard_stream_reports_clean_error_event(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.routers import study as study_router

    _install_storyboard_pack(client)

    def broken_generator(**_kwargs: Any) -> tuple[dict[str, Any], str]:
        raise RuntimeError("motor caido")

    monkeypatch.setattr(study_router, "generate_code_storyboard_with_ai", broken_generator)
    res = client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/OOP/storyboard/stream")
    assert res.status_code == 200
    events = _parse_sse(res.text)
    assert events[-1]["stage"] == "error"
    assert "motor caido" in events[-1]["detail"]
    assert client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/OOP/storyboard").status_code == 404


def test_regenerate_story_preserves_canonical_node_storyboard(client: TestClient) -> None:
    _install_storyboard_pack(client)
    base = f"/api/v1/study/{_STORYBOARD_COURSE}"
    created = client.post(f"{base}/ERR/storyboard")
    assert created.status_code == 200
    assert client.post(f"{base}/OOP/storyboard").status_code == 200

    # Cambiar el estilo de explicacion ("Otra explicacion") conserva la escena canonica del nodo;
    # solo se regenera cuando el usuario solicita ?force=true explicitamente.
    regen = client.post(f"{base}/ERR/regenerate-story")
    assert regen.status_code == 200

    preserved = client.get(f"{base}/ERR/storyboard")
    assert preserved.status_code == 200
    assert preserved.json()["updated_at"] == created.json()["updated_at"]
    assert client.get(f"{base}/OOP/storyboard").status_code == 200
    tree = client.get(f"/api/v1/courses/{_STORYBOARD_COURSE}/tree")
    assert tree.status_code == 200
    assert all(n["storyboard_ref"] is None for n in tree.json()["nodes"])


# ---------------- v1.2.3: Language Studio interactivo + Language Chat ----------------


def test_eval_prompt_validates_four_new_language_challenge_types_and_retrocompat() -> None:
    from app.schemas.pack import EvalPrompt

    # Retrocompatibilidad estricta: EvalPrompt sin interaction_data sigue valido
    legacy = EvalPrompt.model_validate(
        {
            "id": "q_legacy",
            "question": "Complete with is/are.",
            "rubric_points": ["Usa concordancia correcta"],
            "challenge_type": "fill_blank",
            "language": "en",
        }
    )
    assert legacy.interaction_data is None
    assert legacy.challenge_type == "fill_blank"

    for ct, payload in (
        ("word_order", {"tiles": ["She", "goes", "to", "school"], "distractors": ["go"], "hint_es": "3a persona"}),
        ("categorize", {"categories": ["Countable", "Uncountable"], "items": ["two books", "some coffee", "many pens", "much time"]}),
        ("find_error", {"sentence": "She don't study on Mondays.", "tokens": ["She", "don't", "study", "on", "Mondays."], "allow_no_error": True}),
        ("dictation", {"audio_text": "She studies English every day.", "accent": "us", "hint_es": "Escucha y escribe."}),
    ):
        ep = EvalPrompt.model_validate(
            {
                "id": f"q_{ct}",
                "question": f"Task {ct}",
                "rubric_points": ["Criterio verificable"],
                "challenge_type": ct,
                "language": "en",
                "interaction_data": payload,
            }
        )
        assert ep.challenge_type == ct
        assert ep.language == "en"
        assert ep.interaction_data == payload
        dumped = ep.model_dump()
        assert dumped["interaction_data"] == payload


def test_defensive_normalizer_guarantees_valid_interaction_data_for_empty_payloads() -> None:
    from app.services.ai_router import normalize_language_interaction_data
    from app.services.ingest import _normalize_eval_prompt

    # 1. word_order con None / {} / incompleto
    for bad in (None, {}, {"tiles": ["only", "two"], "distractors": []}):
        wo = normalize_language_interaction_data("word_order", bad, node_title="Present Simple")
        assert wo is not None
        assert len(wo["tiles"]) >= 4
        assert 1 <= len(wo["distractors"]) <= 2
        assert isinstance(wo["hint_es"], str) and wo["hint_es"].strip()

    # 2. categorize con None / {} / incompleto
    for bad in (None, {}, {"categories": ["OnlyOne"], "items": ["a"]}):
        cat = normalize_language_interaction_data("categorize", bad, node_title="Quantifiers")
        assert cat is not None
        assert len(cat["categories"]) >= 2
        assert len(cat["items"]) >= 4
        assert isinstance(cat.get("expected_map"), dict)

    # 3. find_error con None / {} / solo sentence sin tokens
    for bad in (None, {}, {"sentence": "There is many chairs in this room."}):
        fe = normalize_language_interaction_data("find_error", bad, node_title="There is / There are")
        assert fe is not None
        assert isinstance(fe["sentence"], str) and len(fe["sentence"].split()) >= 4
        assert len(fe["tokens"]) >= 4
        assert isinstance(fe["allow_no_error"], bool)

    # 4. dictation con None / {} / audio vacio
    for bad in (None, {}, {"audio_text": "", "accent": "invalid"}):
        di = normalize_language_interaction_data("dictation", bad, node_title="Listening")
        assert di is not None
        assert isinstance(di["audio_text"], str) and len(di["audio_text"].strip()) >= 4
        assert di["accent"] in ("us", "gb", "au")
        assert isinstance(di["hint_es"], str) and di["hint_es"].strip()

    # _normalize_eval_prompt preserva y repara interaction_data en ingesta
    repaired = _normalize_eval_prompt(
        {
            "id": "q1",
            "question": "Ordena la oración.",
            "rubric_points": ["Orden natural"],
            "challenge_type": "word_order",
            "interaction_data": {},
        },
        p_idx=1,
        node_title="Present Simple",
        nid="N1",
        engine_type="language_studio",
        default_language="en",
    )
    assert repaired["language"] == "en"
    assert repaired["starter_code"] is None
    assert len(repaired["interaction_data"]["tiles"]) >= 4
    assert 1 <= len(repaired["interaction_data"]["distractors"]) <= 2


def test_language_studio_interactive_evaluation_offline_and_with_ai(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    interactive_pack = {
        "schema_version": "1.0",
        "id": "local-ing9002-interactive",
        "course_code": "ING9002",
        "title": "Inglés 1 · Interactive Studio",
        "language": "es",
        "engine_type": "language_studio",
        "metadata": {
            "university_id": "local",
            "career_ids": ["cl-pucv-inf-2022"],
            "created_year": 2026,
            "updated_year": 2026,
            "version": "1.0.0",
            "authors": ["Test"],
            "license": "CC-BY-SA-4.0",
            "world_metaphor": "Campus Bilingue",
        },
        "nodes": [
            {
                "id": "L1",
                "parent_ids": [],
                "branch": "theory",
                "block": "Bloque 1 · Present Simple",
                "title": "Present Simple & Quantifiers",
                "summary": "Rutinas, tercera persona singular, countable/uncountable y dictado.",
                "story_script": (
                    "En inglés respetamos **Sujeto + Verbo + Complemento** y **doesn't + verbo base**.\n\n"
                    "```en\nShe goes to school every day.\n```\n"
                ),
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": "Ordena los bloques en inglés y descarta distractores.",
                        "rubric_points": ["Ordena correctamente la oración en 3a persona", "Descarta distractores"],
                        "challenge_type": "word_order",
                        "language": "en",
                        "starter_code": None,
                        "interaction_data": {
                            "tiles": ["She", "goes", "to", "school", "every", "day"],
                            "distractors": ["go", "does"],
                            "hint_es": "3a persona singular afirmativa",
                        },
                    },
                    {
                        "id": "q2",
                        "question": "Clasifica cada expresión en Countable o Uncountable.",
                        "rubric_points": ["Distingue sustantivos contables e incontables"],
                        "challenge_type": "categorize",
                        "language": "en",
                        "starter_code": None,
                        "interaction_data": {
                            "categories": ["Countable", "Uncountable"],
                            "items": ["two notebooks", "many students", "some coffee", "much homework"],
                            "expected_map": {
                                "two notebooks": "Countable",
                                "many students": "Countable",
                                "some coffee": "Uncountable",
                                "much homework": "Uncountable",
                            },
                        },
                    },
                    {
                        "id": "q3",
                        "question": "Detecta y corrige el error en la oración.",
                        "rubric_points": ["Corrige el auxiliar de 3a persona singular"],
                        "challenge_type": "find_error",
                        "language": "en",
                        "starter_code": None,
                        "interaction_data": {
                            "sentence": "She don't study English on Mondays.",
                            "tokens": ["She", "don't", "study", "English", "on", "Mondays."],
                            "allow_no_error": True,
                            "error_token": "don't",
                            "correction": "doesn't",
                        },
                    },
                    {
                        "id": "q4",
                        "question": "Escucha el audio y transcribe la frase en inglés.",
                        "rubric_points": ["Transcribe correctamente todas las palabras del dictado"],
                        "challenge_type": "dictation",
                        "language": "en",
                        "starter_code": None,
                        "interaction_data": {
                            "audio_text": "There aren't any chairs left in the classroom.",
                            "accent": "us",
                            "hint_es": "Atención a la contracción negativa y el plural.",
                        },
                    },
                ],
            }
        ],
    }
    inst = client.post("/api/v1/courses/install-pack", json=interactive_pack)
    assert inst.status_code == 200, inst.text

    # Verificar que GET /tree preserva interaction_data de los 4 tipos
    tree = client.get("/api/v1/courses/local-ing9002-interactive/tree").json()
    prompts = tree["nodes"][0]["eval_prompts"]
    assert [p["challenge_type"] for p in prompts] == ["word_order", "categorize", "find_error", "dictation"]
    assert all(isinstance(p["interaction_data"], dict) for p in prompts)

    # 1. Evaluación offline (sin API key) con respuestas correctas -> 10/10 aprobado
    ev_perfect = client.post(
        "/api/v1/study/local-ing9002-interactive/L1/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "She goes to school every day"},
                {"prompt_id": "q2", "text": "Countable: two notebooks, many students\nUncountable: some coffee, much homework"},
                {"prompt_id": "q3", "text": "Error: don't -> Corrección: doesn't"},
                {"prompt_id": "q4", "text": "There aren't any chairs left in the classroom."},
            ],
            "cooldown_mode": "semester",
        },
    )
    assert ev_perfect.status_code == 200, ev_perfect.text
    perf = ev_perfect.json()
    assert perf["evaluated_by"] == "local_fallback"
    assert perf["passed"] is True
    assert perf["score"] == 10.0
    assert perf["questions_upgraded"] is True
    assert all(r["status"] == "passed" for r in perf["prompt_reviews"])

    # Restaurar preguntas del fixture para validar errores exactos y payload IA en pasos 2 y 3
    assert client.post("/api/v1/courses/install-pack", json=interactive_pack).status_code == 200

    # 2. Evaluación offline con errores reales -> devuelve diagnósticos, code_fixes y audio_text en dictation
    ev_err = client.post(
        "/api/v1/study/local-ing9002-interactive/L1/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "She go to school every day"},
                {"prompt_id": "q2", "text": "Countable: two notebooks, some coffee\nUncountable: many students, much homework"},
                {"prompt_id": "q3", "text": "Sin error"},
                {"prompt_id": "q4", "text": "There is chairs in classroom"},
            ],
            "cooldown_mode": "semester",
        },
    )
    assert ev_err.status_code == 200, ev_err.text
    err_body = ev_err.json()
    assert err_body["evaluated_by"] == "local_fallback"
    assert err_body["score"] < 7.0
    assert err_body["passed"] is False
    reviews_by_id = {r["prompt_id"]: r for r in err_body["prompt_reviews"]}
    assert reviews_by_id["q1"]["status"] in ("partial", "failed")
    assert len(reviews_by_id["q1"]["code_fixes"]) >= 1
    assert "She goes to school every day" in (reviews_by_id["q1"]["corrected_solution"] or "")
    assert reviews_by_id["q2"]["status"] == "partial"
    assert len(reviews_by_id["q2"]["code_fixes"]) >= 1
    assert reviews_by_id["q3"]["status"] == "failed"
    assert "doesn't" in (reviews_by_id["q3"]["corrected_solution"] or "")
    assert reviews_by_id["q4"]["status"] in ("partial", "failed")
    assert "There aren't any chairs left in the classroom." in (reviews_by_id["q4"]["corrected_solution"] or "")

    # 3. Evaluación con IA mockeada recibe interaction_data en el payload del evaluador
    captured_user_payloads: list[dict[str, Any]] = []

    def fake_complete_chat(messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        captured_user_payloads.append(json.loads(messages[1]["content"]))
        payload = {
            "score": 8.0,
            "covered_points": ["q1::0", "q1::1", "q2::0", "q3::0"],
            "imprecisions": ["En el dictado faltó la contracción aren't."],
            "re_explanation": "",
            "routing_suggestion": "Aprobaste; repasa la transcripción del dictado antes de avanzar.",
            "prompt_reviews": [
                {"prompt_id": "q1", "status": "passed", "diagnosis": "Orden correcto.", "code_fixes": [], "corrected_solution": None},
                {"prompt_id": "q2", "status": "passed", "diagnosis": "Categorías correctas.", "code_fixes": [], "corrected_solution": None},
                {"prompt_id": "q3", "status": "passed", "diagnosis": "Error detectado y corregido.", "code_fixes": [], "corrected_solution": None},
                {
                    "prompt_id": "q4",
                    "status": "partial",
                    "diagnosis": "Faltó la contracción negativa aren't.",
                    "code_fixes": [
                        {
                            "broken_snippet": "There are not chairs left in the classroom.",
                            "fixed_snippet": "There aren't any chairs left in the classroom.",
                            "why": "Este cambio corrige la contracción y el cuantificador any escuchados en el audio.",
                        }
                    ],
                    "corrected_solution": "There aren't any chairs left in the classroom.",
                },
            ],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)
    ev_ai = client.post(
        "/api/v1/study/local-ing9002-interactive/L1/evaluate",
        json={
            "answers": [
                {"prompt_id": "q1", "text": "She goes to school every day"},
                {"prompt_id": "q2", "text": "Countable: two notebooks, many students\nUncountable: some coffee, much homework"},
                {"prompt_id": "q3", "text": "Error: don't -> Corrección: doesn't"},
                {"prompt_id": "q4", "text": "There are not chairs left in the classroom."},
            ],
            "cooldown_mode": "semester",
        },
    )
    assert ev_ai.status_code == 200
    assert ev_ai.json()["evaluated_by"] == "groq"
    eval_items = captured_user_payloads[0]["evaluation_items"]
    assert eval_items[0]["interaction_data"]["tiles"] == ["She", "goes", "to", "school", "every", "day"]
    assert eval_items[3]["interaction_data"]["audio_text"] == "There aren't any chairs left in the classroom."


def test_language_practice_chat_full_flow_start_turn_finish_and_404(client: TestClient) -> None:
    english_notes = (
        b"# Unit 1: Present Simple and Daily Routines\n"
        b"Grammar focus: Present Simple affirmative, negative (don't/doesn't) and questions (do/does).\n\n"
        b"# Unit 2: There is / There are and Quantifiers\n"
        b"Countable and uncountable nouns with some, any, much and many.\n"
    )
    ing = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "ING9010", "title": "Inglés 1 · Chat Studio", "engine_type": "language_studio"},
        files=[("files", ("ing9010.md", english_notes, "text/markdown"))],
    )
    assert ing.status_code == 200
    cid = ing.json()["course_id"]

    tree = client.get(f"/api/v1/courses/{cid}/tree").json()
    node_id = tree["nodes"][0]["id"]
    # El árbol completo language_studio mezcla los 4 tipos interactivos además de los clásicos
    all_cts = {p["challenge_type"] for n in tree["nodes"] for p in n["eval_prompts"]}
    assert {"word_order", "categorize", "find_error", "dictation"}.issubset(all_cts)

    # 404 si el curso o nodo no existe
    assert client.post("/api/v1/study/no-such-course/N1/language-chat", json={"start": True}).status_code == 404
    assert client.post(f"/api/v1/study/{cid}/NOPE/language-chat", json={"start": True}).status_code == 404

    # 1. Start=True -> 3 misiones, saludo <= 25 palabras, chips y sentence_starter
    r_start = client.post(
        f"/api/v1/study/{cid}/{node_id}/language-chat",
        json={"start": True},
    )
    assert r_start.status_code == 200, r_start.text
    start_data = r_start.json()
    assert len(start_data["missions"]) == 3
    assert start_data["missions_completed"] == []
    assert len(start_data["reply_en"].split()) <= 25
    assert start_data["translation_es"].strip()
    assert 4 <= len(start_data["lexical_chips"]) <= 6
    assert start_data["sentence_starter"]
    assert start_data["session_summary"] is None

    # 2. Turno intermedio con error típico L1-español -> Salient Recast en **negrita** + inline_correction_es + avance misión
    history = [{"role": "assistant", "content": start_data["reply_en"]}]
    user_turn_1 = "She don't study English in the morning."
    r_turn1 = client.post(
        f"/api/v1/study/{cid}/{node_id}/language-chat",
        json={
            "message": user_turn_1,
            "history": history,
            "missions": start_data["missions"],
            "turn_index": 1,
            "start": False,
            "finish": False,
        },
    )
    assert r_turn1.status_code == 200, r_turn1.text
    t1 = r_turn1.json()
    assert len(t1["reply_en"].split()) <= 25
    assert "**" in t1["reply_en"]
    assert "doesn't" in t1["reply_en"].lower()
    assert t1["inline_correction_es"] is not None
    assert 0 in t1["missions_completed"]
    assert len(t1["missions"]) == 3

    # 3. Finish=True -> cierre + session_summary con pares {said, better, why}
    history.extend(
        [
            {"role": "user", "content": user_turn_1},
            {"role": "assistant", "content": t1["reply_en"]},
            {"role": "user", "content": "Do you study English every morning?"},
        ]
    )
    r_finish = client.post(
        f"/api/v1/study/{cid}/{node_id}/language-chat",
        json={
            "message": "",
            "history": history,
            "missions": start_data["missions"],
            "turn_index": 2,
            "start": False,
            "finish": True,
        },
    )
    assert r_finish.status_code == 200, r_finish.text
    fin = r_finish.json()
    assert fin["reply_en"].strip()
    assert fin["translation_es"].strip()
    summary = fin["session_summary"]
    assert isinstance(summary, dict)
    assert summary["headline"].strip()
    assert 2 <= len(summary["items"]) <= 3
    for item in summary["items"]:
        assert {"said", "better", "why"} <= set(item.keys())
        assert item["said"].strip() and item["better"].strip() and item["why"].strip()
    assert any("doesn't" in it["better"].lower() for it in summary["items"])


# ---------------- v1.2.4: Fix error_contrast + Mini-Video Modo Cine (node_cinema_reels) ----------------


def test_error_contrast_sanitizer_never_injects_npe_fallback_and_hides_contrast_in_buggy_run(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    _install_storyboard_pack(client)
    calc_source = (
        "public class Calculadora {\n"
        "    static int dividir(int a, int b) {\n"
        "        return a / b;\n"
        "    }\n"
        "    public static void main(String[] args) {\n"
        "        System.out.println(dividir(10, 0));\n"
        "    }\n"
        "}"
    )
    calc_fixed = (
        "public class Calculadora {\n"
        "    static int dividir(int a, int b) {\n"
        "        if (b == 0) throw new IllegalArgumentException(\"Divisor cero\");\n"
        "        return a / b;\n"
        "    }\n"
        "    public static void main(String[] args) {\n"
        "        System.out.println(dividir(10, 2));\n"
        "    }\n"
        "}"
    )

    # Caso 1: IA genera codigo propio (Calculadora.dividir / ArithmeticException), mete contrast indebido
    # en buggy_run y omite contrast en fixed_diff.
    def fake_calc_with_fix(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        payload = {
            "variant": "error_contrast",
            "language": "java",
            "title": "División por cero en Calculadora",
            "source_code": calc_source,
            "fixed_code": calc_fixed,
            "subgoals": [
                {"id": "s1", "label": "Ejecución con fallo"},
                {"id": "s2", "label": "Corrección defensiva"},
            ],
            "steps": [
                {
                    "index": 0,
                    "subgoal_id": "s1",
                    "active_lines": [6],
                    "caption": "main invoca dividir(10, 0).",
                    "checkpoint": {"enabled": False},
                    "state": {
                        "phase": "buggy_run",
                        "code_view": "broken",
                        "exception": None,
                        "call_stack": [{"frame": "main()", "status": "active", "line": 6}],
                        "contrast": {
                            "bug_cause": "Spoiler indebido en buggy_run",
                            "broken_line": "return a / b;",
                            "fixed_line": "if (b == 0) ...",
                        },
                    },
                },
                {
                    "index": 1,
                    "subgoal_id": "s1",
                    "active_lines": [3],
                    "caption": "dividir intenta calcular 10 / 0.",
                    "checkpoint": {
                        "enabled": True,
                        "question": "¿Qué excepción lanza 10 / 0 en Java?",
                        "options": ["ArithmeticException", "IndexOutOfBoundsException"],
                        "correct_index": 0,
                        "explanation": "La división entera por cero lanza ArithmeticException.",
                    },
                    "state": {
                        "phase": "buggy_run",
                        "code_view": "broken",
                        "exception": {
                            "type": "ArithmeticException",
                            "message": "/ by zero",
                            "line": 3,
                        },
                        "call_stack": [
                            {"frame": "main()", "status": "active", "line": 6},
                            {"frame": "Calculadora.dividir(10, 0)", "status": "crashed", "line": 3},
                        ],
                    },
                },
                {
                    "index": 2,
                    "subgoal_id": "s1",
                    "active_lines": [3],
                    "caption": "ArithmeticException desenrolla la pila.",
                    "checkpoint": {"enabled": False},
                    "state": {
                        "phase": "stack_unwinding",
                        "code_view": "broken",
                        "exception": {
                            "type": "ArithmeticException",
                            "message": "/ by zero",
                            "line": 3,
                        },
                        "call_stack": [{"frame": "Calculadora.dividir(10, 0)", "status": "unwinding", "line": 3}],
                    },
                },
                {
                    "index": 3,
                    "subgoal_id": "s2",
                    "active_lines": [3],
                    "caption": "Validar b == 0 evita la excepción inesperada.",
                    "checkpoint": {"enabled": False},
                    "state": {
                        "phase": "fixed_diff",
                        "code_view": "fixed",
                        "exception": None,
                        "call_stack": [{"frame": "Calculadora.dividir(10, 2)", "status": "ok", "line": 4}],
                        # contrast deliberadamente ausente para probar derivacion desde source_code/fixed_code
                    },
                },
                {
                    "index": 4,
                    "subgoal_id": "s2",
                    "active_lines": [7],
                    "caption": "main imprime el resultado válido 5.",
                    "checkpoint": {"enabled": False},
                    "state": {
                        "phase": "fixed_diff",
                        "code_view": "fixed",
                        "exception": None,
                        "call_stack": [{"frame": "main()", "status": "ok", "line": 7}],
                    },
                },
            ],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_calc_with_fix)

    res = client.post(f"/api/v1/study/{_STORYBOARD_COURSE}/ERR/storyboard?force=true")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["provider"] == "groq"
    assert body["variant"] == "error_contrast"

    serialized = json.dumps(body, ensure_ascii=False)
    assert "texto.trim()" not in serialized
    assert "NullPointerException" not in serialized
    assert "ValidadorCodigo" not in serialized
    assert body["fixed_code"] is not None
    assert "Calculadora" in body["fixed_code"]

    for step in body["steps"]:
        st = step["state"]
        if st["phase"] in ("buggy_run", "running", "exception_thrown", "stack_unwinding", "caught"):
            assert "contrast" not in st
        elif st["phase"] == "fixed_diff":
            assert "contrast" in st
            assert "b == 0" in st["contrast"]["fixed_line"]
            assert "texto.trim()" not in st["contrast"]["broken_line"]

    # Caso 2: IA omite fixed_code -> NO se sustituye por fallback NullPointerException y contrast queda ausente
    def fake_calc_without_fixed(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        payload = {
            "variant": "error_contrast",
            "language": "java",
            "title": "División por cero sin fixed_code",
            "source_code": calc_source,
            "fixed_code": None,
            "subgoals": [{"id": "s1", "label": "Fallo"}, {"id": "s2", "label": "Cierre"}],
            "steps": [
                {
                    "index": i,
                    "subgoal_id": "s1" if i < 3 else "s2",
                    "active_lines": [3],
                    "caption": f"Paso {i} de Calculadora.",
                    "checkpoint": {"enabled": False},
                    "state": {
                        "phase": "buggy_run" if i < 3 else "fixed_diff",
                        "code_view": "broken" if i < 3 else "fixed",
                        "exception": (
                            {"type": "ArithmeticException", "message": "/ by zero", "line": 3}
                            if i == 1
                            else None
                        ),
                        "call_stack": [{"frame": "Calculadora.dividir()", "status": "active", "line": 3}],
                    },
                }
                for i in range(5)
            ],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_calc_without_fixed)
    res2 = client.post(f"/api/v1/study/{_STORYBOARD_COURSE}/ERR/storyboard?force=true")
    assert res2.status_code == 200, res2.text
    body2 = res2.json()
    assert body2["fixed_code"] is None
    serialized2 = json.dumps(body2, ensure_ascii=False)
    assert "texto.trim()" not in serialized2
    assert "NullPointerException" not in serialized2
    assert all("contrast" not in s["state"] for s in body2["steps"])


def test_cinema_reel_end_to_end_audio_stream_and_story_regeneration_preservation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.routers import study as study_router
    from app.services.tts import cinema_act_audio_path

    _install_storyboard_pack(client)
    base = f"/api/v1/study/{_STORYBOARD_COURSE}/OOP"

    # 1. GET /cinema-reel devuelve 404 antes de generarse (y para nodos/cursos inexistentes)
    assert client.get(f"{base}/cinema-reel").status_code == 404
    assert client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/NOPE/cinema-reel").status_code == 404
    assert client.get(f"{base}/cinema-reel/audio/0").status_code == 404
    assert client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/NOPE/cinema-reel/stream").status_code == 404

    # Mock de synthesize_cinema_act_audios para no depender de red y escribir MP3 dummy en cache
    synth_calls: list[list[str]] = []

    async def fake_synthesize_cinema_act_audios(
        course_id: str,
        texts: list[str],
        voice: str | None = None,
    ) -> list[Path | None]:
        synth_calls.append(list(texts))
        out: list[Path | None] = []
        for idx, txt in enumerate(texts):
            p = cinema_act_audio_path(course_id, txt, voice)
            p.write_bytes(f"ID3-CINEMA-ACT-{idx}".encode())
            out.append(p)
        return out

    monkeypatch.setattr(study_router, "synthesize_cinema_act_audios", fake_synthesize_cinema_act_audios)

    # 2. POST /cinema-reel genera 5 actos en orden estricto, persiste y devuelve audio_url
    created = client.post(f"{base}/cinema-reel")
    assert created.status_code == 200, created.text
    reel = created.json()
    assert reel["course_id"] == _STORYBOARD_COURSE
    assert reel["node_id"] == "OOP"
    assert reel["provider"] == "local_fallback"
    assert len(reel["acts"]) == 5
    assert [a["index"] for a in reel["acts"]] == [0, 1, 2, 3, 4]
    assert [a["kind"] for a in reel["acts"]] == ["hook", "analogy", "mechanism", "payoff", "takeaway"]
    assert len(reel["acts"][4]["pills"]) == 3
    for i, act in enumerate(reel["acts"]):
        assert act["audio_url"] == f"/api/v1/study/{_STORYBOARD_COURSE}/OOP/cinema-reel/audio/{i}"
        assert 5.0 <= act["estimated_sec"] <= 25.0
    assert len(synth_calls) == 1

    # GET /cinema-reel devuelve exactamente lo persistido con audio_url activo
    fetched = client.get(f"{base}/cinema-reel")
    assert fetched.status_code == 200
    assert fetched.json() == reel

    # Segundo POST sin force usa cache sin volver a sintetizar
    cached_post = client.post(f"{base}/cinema-reel")
    assert cached_post.status_code == 200
    assert cached_post.json()["updated_at"] == reel["updated_at"]
    assert len(synth_calls) == 1

    # 3. GET /cinema-reel/audio/{act_index} devuelve 200 audio/mpeg con bytes esperados; invalido -> 404
    audio0 = client.get(f"{base}/cinema-reel/audio/0")
    assert audio0.status_code == 200
    assert audio0.headers["content-type"].startswith("audio/mpeg")
    assert audio0.content == b"ID3-CINEMA-ACT-0"

    assert client.get(f"{base}/cinema-reel/audio/5").status_code == 404
    assert client.get(f"{base}/cinema-reel/audio/-1").status_code == 404

    # 4. GET /cinema-reel/stream en nodo nuevo emite hitos 15 -> 55 -> 88 -> 100 sin database is locked
    stream_res = client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/DS/cinema-reel/stream")
    assert stream_res.status_code == 200
    assert stream_res.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(stream_res.text)
    assert [e["stage"] for e in events] == ["analyzing", "scripting", "synthesizing_audio", "done"]
    assert [e["pct"] for e in events] == [15, 55, 88, 100]
    streamed_reel = events[-1]["reel"]
    assert [a["kind"] for a in streamed_reel["acts"]] == ["hook", "analogy", "mechanism", "payoff", "takeaway"]
    assert all(a["audio_url"] for a in streamed_reel["acts"])

    # Confirmar persistencia en SQLite desde la conexion dedicada del stream
    stored_ds = client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/DS/cinema-reel")
    assert stored_ds.status_code == 200
    assert stored_ds.json()["updated_at"] == streamed_reel["updated_at"]

    # 5. Tras POST /regenerate-story, GET /cinema-reel sigue intacto (preservacion)
    regen = client.post(f"{base}/regenerate-story")
    assert regen.status_code == 200
    still_there = client.get(f"{base}/cinema-reel")
    assert still_there.status_code == 200
    assert still_there.json()["updated_at"] == reel["updated_at"]
    assert still_there.json()["acts"] == reel["acts"]


def test_synthesize_cinema_act_audios_parallel_cache_and_partial_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio

    from app.services import tts

    monkeypatch.setenv("BROTAL_HOME", str(tmp_path))
    edge_calls: list[tuple[str, str]] = []

    async def fake_edge(text: str, voice: str, out_path: Path) -> dict[str, Any]:
        edge_calls.append((text, voice))
        if "FALLAR" in text:
            raise RuntimeError("offline")
        out_path.write_bytes(f"MP3::{text}".encode())
        return {"sentences": [], "words": []}

    monkeypatch.setattr(tts, "_run_edge_tts", fake_edge)

    texts = ["Acto uno narrado", "Acto dos FALLAR", "Acto tres narrado"]
    paths = asyncio.run(tts.synthesize_cinema_act_audios("curso-test", texts))
    assert len(paths) == 3
    assert paths[0] is not None and paths[0].is_file()
    assert paths[1] is None
    assert paths[2] is not None and paths[2].is_file()

    # Segunda ejecucion usa cache para los actos exitosos sin volver a llamar edge-tts en ellos
    prev_ok_calls = sum(1 for t, _v in edge_calls if "FALLAR" not in t)
    paths2 = asyncio.run(tts.synthesize_cinema_act_audios("curso-test", [texts[0], texts[2]]))
    after_ok_calls = sum(1 for t, _v in edge_calls if "FALLAR" not in t)
    assert paths2[0] == paths[0]
    assert paths2[1] == paths[2]
    assert after_ok_calls == prev_ok_calls


def test_sample_chunks_balanced_15_sections_keeps_first_and_last_with_full_coverage() -> None:
    from app.services.ingest import (
        _sample_chunks_balanced,
        _sample_chunks_with_stats,
        extract_chunks_from_bytes,
    )

    sections = [
        f"## Tema {i:02d}: Fundamento numero {i}\n"
        f"Contenido tecnico detallado de la seccion {i:02d} con marcador SECCION_MARCA_{i:02d} "
        f"para verificar que ningun tramo del documento sea omitido en el muestreo.\n"
        for i in range(1, 16)
    ]
    md_bytes = "\n\n".join(sections).encode("utf-8")
    chunks = extract_chunks_from_bytes("guia_15_temas.md", md_bytes)
    assert len(chunks) == 15

    digest = _sample_chunks_balanced(chunks)
    assert "SECCION_MARCA_01" in digest
    assert "SECCION_MARCA_08" in digest
    assert "SECCION_MARCA_15" in digest

    digest_stats, stats = _sample_chunks_with_stats(chunks)
    assert digest_stats == digest
    assert stats["total_chunks"] == 15
    assert stats["sampled_chunks"] == 15
    assert stats["total_chars"] == stats["sampled_chars"]
    assert stats["coverage_pct"] == 100
    assert stats["coverage_warning"] is None


def test_extract_chunks_subdivides_long_single_heading_markdown_without_truncation() -> None:
    from app.services.ingest import extract_chunks_from_bytes

    # ~9500 caracteres bajo un unico encabezado '#'
    paragraphs = [
        f"Parrafo {i:02d}: " + ("Explicacion detallada de arquitectura de computadores y memoria cache. " * 7)
        for i in range(1, 19)
    ]
    final_marker = "PARRAFO_FINAL_VERIFICABLE: cierre completo de la guia sin perdida de contenido."
    paragraphs.append(final_marker)
    raw_body = "\n\n".join(paragraphs)
    assert len(raw_body) > 9000

    long_md = f"# Guia Unica de Arquitectura\n\n{raw_body}\n".encode()
    chunks = extract_chunks_from_bytes("guia_unica.md", long_md)

    assert len(chunks) >= 3
    assert chunks[0].section_title == "Guia Unica de Arquitectura (parte 1)"
    assert chunks[1].section_title == "Guia Unica de Arquitectura (parte 2)"
    assert chunks[-1].section_title == f"Guia Unica de Arquitectura (parte {len(chunks)})"
    assert all(len(c.content) <= 3500 for c in chunks)
    assert final_marker in chunks[-1].content
    assert "Parrafo 01:" in chunks[0].content

    # Una seccion corta (<= 3200 chars) mantiene comportamiento normal (1 chunk con el heading exacto)
    short_md = b"# Seccion Corta\n\nResumen conciso de memoria virtual y paginacion en sistemas operativos.\n"
    short_chunks = extract_chunks_from_bytes("corta.md", short_md)
    assert len(short_chunks) == 1
    assert short_chunks[0].section_title == "Seccion Corta"


def test_sample_chunks_uniform_40_chunks_with_max_chunks_10_includes_start_middle_and_end() -> None:
    from app.services.ingest import (
        ExtractedChunk,
        _sample_chunks_balanced,
        _sample_chunks_with_stats,
    )

    chunks = [
        ExtractedChunk(
            source_file="curso_extenso.md",
            section_title=f"Unidad {i}",
            content=f"Contenido de la unidad {i} con token UNIDAD_TOKEN_{i:02d}. " + ("Detalle tecnico. " * 12),
        )
        for i in range(40)
    ]

    digest_text, stats = _sample_chunks_with_stats(chunks, max_chunks=10, max_chars=36000)
    assert digest_text == _sample_chunks_balanced(chunks, max_chunks=10, max_chars=36000)
    assert stats["total_chunks"] == 40
    assert stats["sampled_chunks"] == 10
    assert stats["coverage_pct"] < 85
    assert stats["coverage_warning"] is not None
    assert f"{stats['coverage_pct']}%" in stats["coverage_warning"]
    assert "Agregar al árbol" in stats["coverage_warning"]

    # Indice 0, zona intermedia (17/22) e indice 39 (ultimo) deben estar presentes
    assert "UNIDAD_TOKEN_00" in digest_text
    assert any(f"UNIDAD_TOKEN_{mid:02d}" in digest_text for mid in range(15, 25))
    assert "UNIDAD_TOKEN_39" in digest_text


def test_ingest_local_endpoint_returns_coverage_metrics_in_replace_and_append(client: TestClient) -> None:
    # 1. Mode replace con material normal -> coverage_pct == 100 y coverage_warning == None
    normal_md = (
        b"# Unidad 1: Procesos e Hilos\n"
        b"Un proceso posee espacio de direcciones aislado mientras los hilos comparten heap y codigo.\n\n"
        b"# Unidad 2: Planificacion de CPU\n"
        b"Los planificadores Round Robin y MLFQ equilibran latencia de respuesta y rendimiento total.\n"
    )
    res_replace = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2440",
            "title": "Sistemas Operativos",
            "mode": "replace",
        },
        files=[("files", ("so_unidad1.md", normal_md, "text/markdown"))],
    )
    assert res_replace.status_code == 200, res_replace.text
    d_rep = res_replace.json()
    assert d_rep["mode"] == "replace"
    assert d_rep["total_chunks"] == 2
    assert d_rep["sampled_chunks"] == 2
    assert d_rep["total_chars"] > 0
    assert d_rep["sampled_chars"] == d_rep["total_chars"]
    assert d_rep["coverage_pct"] == 100
    assert d_rep["coverage_warning"] is None

    # 2. Mode append con material extenso (> 36000 chars) -> coverage_pct < 85 y coverage_warning no vacio
    big_sections = [
        f"## Capitulo {i:02d}: Memoria Virtual y Sistemas de Archivos\n"
        + (f"Explicacion tecnica profunda del capitulo {i:02d} sobre paginacion, TLB e inodos. " * 22)
        for i in range(1, 36)
    ]
    big_md = "\n\n".join(big_sections).encode("utf-8")
    res_append = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2440",
            "title": "Sistemas Operativos",
            "mode": "append",
        },
        files=[("files", ("so_extenso.md", big_md, "text/markdown"))],
    )
    assert res_append.status_code == 200, res_append.text
    d_app = res_append.json()
    assert d_app["mode"] == "append"
    assert d_app["total_chunks"] == 35
    assert d_app["total_chars"] > 45000
    assert 0 < d_app["sampled_chars"] < d_app["total_chars"]
    assert 0 <= d_app["coverage_pct"] < 85
    assert isinstance(d_app["coverage_warning"], str)
    assert f"{d_app['coverage_pct']}%" in d_app["coverage_warning"]
    assert "Chat Tutor" in d_app["coverage_warning"]


# ---------------- v1.2.6: Cinema Editorial Motion (reveal_at, kickers, max_tokens=4096, retrocompat) ----------------


def test_cinema_reel_reveal_at_trigger_words_and_editorial_sanitization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    captured_kwargs: dict[str, Any] = {}

    sample_ai_response = {
        "title": "Contratos sin acoplamiento",
        "acts": [
            {
                "index": 0,
                "kind": "hook",
                "title": "El quiebre silencioso",
                "kicker": "Acto 1: Gancho",  # prohibido -> debe sanearse a // el problema
                "narration_es": (
                    "Cuando acoplas cada módulo a una implementación concreta, cualquier cambio menor "
                    "rompe todo el flujo y convierte una mejora simple en una pesadilla de mantenimiento."
                ),
                "estimated_sec": 11.0,
                "visual_mode": "kinetic_blocks",
                "headline": "Un contrato, cero dependencias",
                "accent_words": ["contrato", "dependencias"],
                "previous_echo": "no deberia aparecer en acto 0",
                "nodes": [
                    {
                        "id": "h1",
                        "label": "Acoplamiento rigido",
                        "sublabel": "Dependencia directa",
                        "tone": "rose",
                        "status": "problem",
                        "trigger_word": "modulo",  # sin tilde debe matchear "módulo"
                    },
                    {
                        "id": "h2",
                        "label": "Quiebre en cascada",
                        "sublabel": "Cambio menor rompe todo",
                        "tone": "amber",
                        "status": "active",
                        "trigger_word": "rompe todo",
                    },
                    {
                        "id": "h3",
                        "label": "Costo de mantenimiento",
                        "sublabel": "Friccion constante",
                        "tone": "indigo",
                        "status": "core",
                        "trigger_word": "mantenimiento",
                    },
                ],
                "flow_label": "Modulo -> Ruptura",
                "code_before": None,
                "code_after": None,
                "pills": [],
            },
            {
                "index": 1,
                "kind": "analogy",
                "title": "Enchufe universal",
                "kicker": "// el truco",
                "narration_es": (
                    "Piénsalo como un enchufe eléctrico estándar: la pared solo expone el contrato "
                    "y puedes conectar lámparas o cargadores nuevos sin picar los cables internos."
                ),
                "estimated_sec": 10.5,
                "visual_mode": "kinetic_blocks",
                "headline": "Enchufas piezas sin romper",
                "accent_words": ["Enchufas"],
                "previous_echo": "",  # vacio -> debe heredarse del headline del acto 0
                "nodes": [
                    {"id": "a1", "label": "Pared", "sublabel": "Base fija", "tone": "slate", "status": "core"},
                    {"id": "a2", "label": "Enchufe", "sublabel": "Contrato", "tone": "sky", "status": "active"},
                    {"id": "a3", "label": "Lampara", "sublabel": "Implementacion A", "tone": "emerald", "status": "new"},
                    {"id": "a4", "label": "Cargador", "sublabel": "Implementacion B", "tone": "indigo", "status": "solved"},
                ],
                "flow_label": "Pared -> Contrato",
                "code_before": None,
                "code_after": None,
                "pills": [],
            },
            {
                "index": 2,
                "kind": "mechanism",
                "title": "Despacho en ejecucion",
                "kicker": "Mecanismo",  # prohibido -> debe sanearse a // por dentro
                "narration_es": (
                    "En tiempo de ejecución la máquina virtual consulta el tipo real del objeto "
                    "y despacha el método exacto sin cadenas interminables de condicionales."
                ),
                "estimated_sec": 10.0,
                "visual_mode": "kinetic_blocks",
                "headline": "Despacho dinámico sin condicionales",
                "accent_words": ["dinámico"],
                "nodes": [
                    {"id": "m1", "label": "Tipo real", "sublabel": "Inspeccion en runtime", "tone": "indigo", "status": "active", "trigger_word": "tipo real"},
                    {"id": "m2", "label": "Metodo exacto", "sublabel": "Sin if/else", "tone": "emerald", "status": "solved", "trigger_word": "metodo exacto"},
                ],
                "flow_label": "JVM · Despacho",
                "code_before": None,
                "code_after": None,
                "pills": [],
            },
            {
                "index": 3,
                "kind": "payoff",
                "title": "Escala limpia",
                "kicker": "// en accion",
                "narration_es": (
                    "Al agregar un nuevo medio de pago solo creas una clase que firma el contrato "
                    "y el checkout sigue intacto sin tocar una sola línea vieja."
                ),
                "estimated_sec": 9.5,
                "visual_mode": "kinetic_blocks",
                "headline": "Crece sin tocar el núcleo",
                "accent_words": ["núcleo"],
                "nodes": [
                    {"id": "p1", "label": "Checkout intacto", "sublabel": "Cero regresiones", "tone": "indigo", "status": "core", "trigger_word": "checkout"},
                    {"id": "p2", "label": "Nuevo medio", "sublabel": "Se enchufa aparte", "tone": "emerald", "status": "new", "trigger_word": "medio de pago"},
                ],
                "flow_label": "Checkout -> Pago",
                "code_before": None,
                "code_after": None,
                "pills": [],
            },
            {
                "index": 4,
                "kind": "takeaway",
                "title": "Cierre",
                "kicker": "// quedate con esto",
                "narration_es": (
                    "Recuerda siempre depender de abstracciones estables y no de detalles concretos. "
                    "Baja a la guía para ver el código completo paso a paso."
                ),
                "estimated_sec": 9.0,
                "visual_mode": "kinetic_blocks",
                "headline": "Depende del contrato, no del detalle",
                "accent_words": ["contrato"],
                "nodes": [],
                "flow_label": "",
                "code_before": None,
                "code_after": None,
                "pills": ["Contrato estable", "Despacho dinamico", "Extension sin cambios"],
            },
        ],
    }

    def fake_complete_chat(messages: list[dict[str, str]], **kwargs: Any) -> Any:
        captured_kwargs.update(kwargs)
        return ai_router.AiCompletion(
            text=json.dumps(sample_ai_response, ensure_ascii=False),
            provider="gemini",
            model="gemini-2.5-flash",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    reel, provider = ai_router.generate_cinema_reel_with_ai(
        course_title="Programación Orientada a Objetos",
        engine_type="code_lab",
        node_title="Polimorfismo e Interfaces",
        node_summary="Desacoplar módulos mediante contratos polimórficos",
        story_script="Texto base",
    )

    assert provider == "gemini"
    assert captured_kwargs.get("max_tokens") == 4096

    acts = reel["acts"]
    assert len(acts) == 5

    # Acto 0: reveal_at estrictamente creciente desde trigger_word (accent-insensitive), kicker saneado, previous_echo vacio
    act0 = acts[0]
    assert act0["kicker"] == "// el problema"
    assert act0["previous_echo"] == ""
    assert act0["accent_words"] == ["contrato", "dependencias"]
    reveals0 = [n["reveal_at"] for n in act0["nodes"]]
    assert all(isinstance(r, float) and 0.06 <= r <= 0.84 for r in reveals0)
    assert reveals0[0] < reveals0[1] < reveals0[2]

    # Acto 1: sin trigger_word -> distribucion progresiva exacta (0.12, 0.38, 0.64, 0.80) y previous_echo heredado
    act1 = acts[1]
    assert act1["kicker"] == "// el truco"
    assert act1["previous_echo"] != ""
    assert [n["reveal_at"] for n in act1["nodes"]] == [0.12, 0.38, 0.64, 0.80]

    # Acto 2: kicker prohibido "Mecanismo" saneado a "// por dentro"
    assert acts[2]["kicker"] == "// por dentro"

    # Acto 3: incluso si el orden de trigger_words viene invertido, reveal_at es estrictamente creciente
    reveals3 = [n["reveal_at"] for n in acts[3]["nodes"]]
    assert reveals3[0] < reveals3[1]


def test_cinema_reel_fallback_never_truncates_words_and_legacy_db_row_is_retrocompatible(
    client: TestClient,
) -> None:
    from app.db.database import _connect
    from app.services.ai_router import _build_fallback_cinema_reel

    # 1. Fallback con titulo largo: nunca corta palabras a la mitad en headline ni en labels y no usa "Contraste inicial"
    long_title = "Principios de Polimorfismo y Despacho Dinámico Avanzado"
    fallback = _build_fallback_cinema_reel(
        course_title="Programación Orientada a Objetos Avanzada",
        engine_type="code_lab",
        node_title=long_title,
        node_summary="Aplicar contratos polimórficos sin acoplamiento en sistemas complejos",
        story_script="## Idea\nEl **polimorfismo** separa el contrato de la **implementación**.",
    )
    assert len(fallback["acts"]) == 5
    assert fallback["acts"][0]["previous_echo"] == ""
    for act in fallback["acts"]:
        assert "Contraste inicial" not in act["flow_label"]
        assert "Diná" not in act["headline"]
        assert "Despach" not in act["headline"]
        assert act["kicker"].startswith("// ")
        assert not any(
            bad in act["kicker"].lower()
            for bad in ("acto", "gancho", "analogia", "mecanismo", "impacto", "claves")
        )
        # Todas las palabras del headline y de labels son palabras completas (no cortadas del titulo largo)
        for node in act["nodes"]:
            assert "Polimorfis" not in node["label"] or "Polimorfismo" in node["label"]
            assert isinstance(node["reveal_at"], float)
        reveals = [n["reveal_at"] for n in act["nodes"]]
        assert reveals == sorted(reveals)
        assert len(set(reveals)) == len(reveals)

    # 2. Retrocompatibilidad estricta: fila legacy v1.2.4 en node_cinema_reels sin kicker/accent_words/previous_echo/trigger_word/reveal_at
    _install_storyboard_pack(client)
    legacy_payload = {
        "title": "Reel legacy v1.2.4",
        "acts": [
            {
                "index": i,
                "kind": kind,
                "title": f"Titulo {i}",
                "narration_es": f"Narracion legacy suficiente del acto {i} para validar compatibilidad completa.",
                "estimated_sec": 9.0,
                "visual_mode": "kinetic_blocks",
                "headline": f"Titular legacy {i}",
                "nodes": [
                    {
                        "id": f"old_{i}_1",
                        "label": "Bloque viejo",
                        "sublabel": "Sin campos v1.2.6",
                        "tone": "indigo",
                        "status": "active",
                    }
                ],
                "flow_label": "Flujo viejo",
                "code_before": None,
                "code_after": None,
                "pills": ["Clave 1", "Clave 2", "Clave 3"] if kind == "takeaway" else [],
            }
            for i, kind in enumerate(["hook", "analogy", "mechanism", "payoff", "takeaway"])
        ],
    }

    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO node_cinema_reels (user_id, course_id, node_id, reel_json, provider, updated_at)
            VALUES ('local', ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, course_id, node_id) DO UPDATE SET
                reel_json = excluded.reel_json,
                provider = excluded.provider,
                updated_at = excluded.updated_at;
            """,
            (
                _STORYBOARD_COURSE,
                "OOP",
                json.dumps(legacy_payload, ensure_ascii=False),
                "groq",
                "2026-01-01T00:00:00Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    res = client.get(f"/api/v1/study/{_STORYBOARD_COURSE}/OOP/cinema-reel")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["title"] == "Reel legacy v1.2.4"
    assert body["provider"] == "groq"
    assert len(body["acts"]) == 5
    for act in body["acts"]:
        assert act["kicker"] == ""
        assert act["accent_words"] == []
        assert act["previous_echo"] == ""
        assert act["nodes"][0]["trigger_word"] == ""
        assert act["nodes"][0]["reveal_at"] is None


# ---------------- v1.3.0: Gemini/Groq fixes, Theory vs Practice, STT, Exam 3 Parts, Voice Role ----------------


def test_call_gemini_uses_header_fallback_on_404_and_never_leaks_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from app.services import ai_router

    secret_key = "AIzaSy_SUPER_SECRET_TEST_KEY_999"
    monkeypatch.setenv("GEMINI_API_KEY", secret_key)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)

    seen_calls: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        seen_calls.append({"url": url, "headers": kwargs.get("headers") or {}, "params": kwargs.get("params")})
        req = httpx.Request("POST", url)
        # Primer modelo devuelve 404, segundo devuelve 200 OK
        if "gemini-3.1-flash-lite" in url:
            return httpx.Response(404, request=req, json={"error": {"message": "Model not found"}})
        return httpx.Response(
            200,
            request=req,
            json={"candidates": [{"content": {"parts": [{"text": "Respuesta Gemini OK"}]}}]},
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    comp = ai_router.call_gemini([{"role": "user", "content": "Hola"}])
    assert comp.provider == "gemini"
    assert comp.model == "gemini-3-flash-preview"
    assert comp.text == "Respuesta Gemini OK"
    assert len(seen_calls) == 2
    for c in seen_calls:
        assert "?key=" not in c["url"]
        assert c["params"] is None
        assert c["headers"].get("x-goog-api-key") == secret_key

    # Si todos fallan con un error que menciona la key, la excepcion JAMAS debe filtrarla
    def fake_post_leak(url: str, **_kwargs: Any) -> httpx.Response:
        req = httpx.Request("POST", f"{url}?key={secret_key}")
        return httpx.Response(404, request=req, text=f"Not found for key={secret_key}")

    monkeypatch.setattr(httpx, "post", fake_post_leak)
    with pytest.raises(ai_router.AiProviderError) as exc_info:
        ai_router.call_gemini([{"role": "user", "content": "Hola"}])
    err_msg = str(exc_info.value)
    assert secret_key not in err_msg
    assert "[REDACTED]" in err_msg


def test_call_groq_retries_on_413_with_safe_max_tokens_and_falls_back_to_8b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from app.services import ai_router

    secret_key = "gsk_SUPER_SECRET_GROQ_999"
    monkeypatch.setenv("GROQ_API_KEY", secret_key)
    monkeypatch.delenv("GROQ_MODEL", raising=False)

    attempts: list[tuple[str, int | None]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        payload = kwargs.get("json") or {}
        model_used = str(payload.get("model"))
        mt = payload.get("max_tokens")
        attempts.append((model_used, mt))
        req = httpx.Request("POST", url)
        if model_used == "llama-3.3-70b-versatile":
            return httpx.Response(413, request=req, json={"error": {"message": "Payload too large"}})
        return httpx.Response(
            200,
            request=req,
            json={"choices": [{"message": {"content": "Groq 8B fallback OK"}}]},
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    comp = ai_router.call_groq([{"role": "user", "content": "Hi"}], max_tokens=6144)
    assert comp.provider == "groq"
    assert comp.model == "llama-3.1-8b-instant"
    assert comp.text == "Groq 8B fallback OK"
    assert attempts[0] == ("llama-3.3-70b-versatile", 6144)
    assert attempts[1] == ("llama-3.3-70b-versatile", 4096)
    assert attempts[2] == ("llama-3.1-8b-instant", 4096)


def test_ingest_theory_vs_practice_caps_and_fallback_avoids_duplicate_generic_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router
    from app.services.ingest import (
        ExtractedChunk,
        _fallback_nodes_from_chunks,
        _generate_nodes_with_ai,
    )

    # 1. Fallback offline con subtitulos genericos repetidos ("Core Structures", "Common Spanish-Speaker Traps", "Essential Uses")
    chunks = [
        ExtractedChunk("u1.md", "Unit 1: Present Simple and Routines", "Use Present Simple for daily habits and schedules."),
        ExtractedChunk("u1.md", "Core Structures", "Affirmative adds -s in third person singular; negative uses don't/doesn't."),
        ExtractedChunk("u1.md", "Common Spanish-Speaker Traps", "Never say she don't study or she doesn't studies in English."),
        ExtractedChunk("u2.md", "Unit 2: Quantifiers and Food", "Countable nouns take many and few; uncountable nouns take much and little."),
        ExtractedChunk("u2.md", "Core Structures", "Use some in affirmative sentences and any in questions and negatives."),
        ExtractedChunk("u2.md", "Essential Uses", "Order food politely at a restaurant using would like and quantifiers."),
    ]
    fb_nodes = _fallback_nodes_from_chunks(
        course_title="Inglés 1",
        world_metaphor="Campus Bilingüe",
        chunks=chunks,
        engine_type="language_studio",
        default_language="en",
    )
    titles_lower = [n["title"].lower() for n in fb_nodes]
    assert not any("core structures" in t for t in titles_lower)
    assert not any("common spanish-speaker traps" in t for t in titles_lower)
    assert not any("essential uses" in t for t in titles_lower)
    assert len(set(titles_lower)) == len(titles_lower)

    practice_fb = [n for n in fb_nodes if n["branch"] == "practice"]
    assert len(practice_fb) >= 2
    for pn in practice_fb:
        assert len(pn["eval_prompts"]) == 6
        assert len(pn["story_script"].splitlines()) <= 4
        assert "```" not in pn["story_script"]
    assert any("speaking" in pn["title"].lower() or "oral" in pn["title"].lower() for pn in practice_fb)

    # 2. Generacion con IA: practice admite 6..8 (hasta 10) prompts y max_tokens == 6144
    captured: dict[str, Any] = {}

    def fake_complete_chat(messages: list[dict[str, str]], **kwargs: Any) -> AiCompletion:
        captured.update(kwargs)
        nodes_payload = []
        for idx in range(1, 6):
            nodes_payload.append(
                {
                    "id": f"T{idx}",
                    "parent_ids": [] if idx <= 3 else [f"T{idx - 3}"],
                    "branch": "theory",
                    "block": f"Bloque {idx}",
                    "title": f"U{idx} · Unidad Situacional {idx}",
                    "summary": f"Resumen unidad {idx}",
                    "story_script": f"Explicación completa en **negrita** para la unidad {idx}.\n\nSegundo párrafo con ejemplos.",
                    "eval_prompts": [
                        {
                            "id": f"q{q}",
                            "question": f"Pregunta teoría {q} sobre unidad {idx}",
                            "rubric_points": [f"Punto {q}"],
                            "challenge_type": "translate",
                            "language": "en",
                        }
                        for q in range(1, 8)
                    ],
                }
            )
        nodes_payload.append(
            {
                "id": "P1",
                "parent_ids": ["T1", "T2"],
                "branch": "practice",
                "block": "Talleres Integrados",
                "title": "Taller Oral · Simulador Speaking e Integración",
                "summary": "Taller práctico integrador",
                "story_script": "Objetivo del taller: integrar U1 y U2.\nEscenario: entrevista rápida en campus.",
                "eval_prompts": [
                    {
                        "id": f"q{q}",
                        "question": f"Reto integrador {q} mezclando U1 y U2",
                        "rubric_points": [f"Criterio {q}"],
                        "challenge_type": "translate" if q % 2 == 0 else "fill_blank",
                        "language": "en",
                    }
                    for q in range(1, 9)
                ],
            }
        )
        return AiCompletion(
            text=json.dumps({"world_metaphor": "Campus Global", "nodes": nodes_payload}),
            provider="gemini",
            model="gemini-3.1-flash-lite",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)
    ai_nodes, prov = _generate_nodes_with_ai(
        course_code="ING101",
        course_title="Inglés 1",
        world_metaphor="Campus Global",
        chunks=chunks,
        engine_type="language_studio",
        default_language="en",
    )
    assert prov == "gemini"
    assert captured.get("max_tokens") == 8192
    assert captured.get("allow_small_fallback") is False
    t_node = next(n for n in ai_nodes if n["branch"] == "theory")
    p_node = next(n for n in ai_nodes if n["branch"] == "practice")
    assert len(t_node["eval_prompts"]) == 5  # theory cap <= 5
    assert len(p_node["eval_prompts"]) == 8  # practice allows 6..8 (up to 10)
    assert len(p_node["story_script"].splitlines()) <= 4

    # 3. regenerate_story_with_ai y regenerate_questions_with_ai respetan branch="practice" offline
    monkeypatch.setattr(
        ai_router,
        "complete_chat",
        lambda *_a, **_kw: (_ for _ in ()).throw(ai_router.AiProviderError("offline")),
    )
    brief, _ = ai_router.regenerate_story_with_ai(
        course_title="Inglés 1",
        world_metaphor="Campus Global",
        node_title=p_node["title"],
        node_summary=p_node["summary"],
        current_story=p_node["story_script"],
        eval_prompts=p_node["eval_prompts"][:2],
        engine_type="language_studio",
        branch="practice",
    )
    assert 2 <= len([ln for ln in brief.splitlines() if ln.strip()]) <= 4
    regen_qs, _ = ai_router.regenerate_questions_with_ai(
        course_title="Inglés 1",
        world_metaphor="Campus Global",
        node_title=p_node["title"],
        node_summary=p_node["summary"],
        story_script=brief,
        eval_prompts=p_node["eval_prompts"][:2],
        engine_type="language_studio",
        branch="practice",
    )
    assert len(regen_qs) >= 6


def test_study_stt_endpoint_success_validation_and_503_without_key(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.routers import study as study_router

    # 1. Validacion: extension invalida y archivo demasiado corto -> 400
    bad_ext = client.post(
        "/api/v1/study/stt",
        data={"language": "en"},
        files={"file": ("clip.txt", b"x" * 600, "text/plain")},
    )
    assert bad_ext.status_code == 400

    too_short = client.post(
        "/api/v1/study/stt",
        data={"language": "en"},
        files={"file": ("clip.webm", b"x" * 200, "audio/webm")},
    )
    assert too_short.status_code == 400

    # 2. Sin GROQ_API_KEY -> 503 limpio para fallback a Web Speech API
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    no_key = client.post(
        "/api/v1/study/stt",
        data={"language": "en", "prompt_hint": "Present Simple"},
        files={"file": ("speech.webm", b"0" * 1024, "audio/webm")},
    )
    assert no_key.status_code == 503
    assert "GROQ_API_KEY" in no_key.json()["detail"]

    # 3. Mockeando transcribe_audio_with_groq -> 200 con text y provider="groq-whisper"
    captured_args: dict[str, Any] = {}

    def fake_transcribe(
        audio_bytes: bytes,
        *,
        filename: str = "speech.webm",
        language: str = "en",
        prompt_hint: str = "",
    ) -> str:
        captured_args.update(
            {
                "size": len(audio_bytes),
                "filename": filename,
                "language": language,
                "prompt_hint": prompt_hint,
            }
        )
        return "She usually studies English at the library."

    monkeypatch.setattr(study_router, "transcribe_audio_with_groq", fake_transcribe)
    ok = client.post(
        "/api/v1/study/stt",
        data={"language": "en", "prompt_hint": "Daily routines"},
        files={"file": ("recording.webm", b"A" * 2048, "audio/webm")},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json() == {
        "text": "She usually studies English at the library.",
        "provider": "groq-whisper",
    }
    assert captured_args == {
        "size": 2048,
        "filename": "recording.webm",
        "language": "en",
        "prompt_hint": "Daily routines",
    }


def test_language_chat_exam_3parts_flow_roles_parts_and_scoring(client: TestClient) -> None:
    english_notes = (
        b"# Unit 1: Present Simple and Routines\n"
        b"Daily habits, affirmative, negative (don't/doesn't) and questions (do/does).\n\n"
        b"# Unit 2: There is / There are and Quantifiers\n"
        b"Classroom objects, some, any, countable and uncountable nouns.\n"
    )
    ing = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "ING9030", "title": "Inglés 1 · Oral Exam", "engine_type": "language_studio"},
        files=[("files", ("ing9030.md", english_notes, "text/markdown"))],
    )
    assert ing.status_code == 200
    cid = ing.json()["course_id"]
    node_id = client.get(f"/api/v1/courses/{cid}/tree").json()["nodes"][0]["id"]

    # 1. Start (Parte 1/3 · Warm-up Personal, speaker_role="teacher")
    r1 = client.post(
        f"/api/v1/study/{cid}/{node_id}/language-chat",
        json={"start": True, "mode": "exam_3parts"},
    )
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["mode"] == "exam_3parts"
    assert d1["speaker_role"] == "teacher"
    assert d1["part_index"] == 1
    assert "Parte 1/3" in d1["part_label"]
    assert d1["session_summary"] is None

    # 2. Turno en Parte 2/3 (turn_index=4 -> speaker_role="partner", part_index=2)
    history = [
        {"role": "assistant", "content": d1["reply_en"]},
        {"role": "user", "content": "My name is Sofia and I study computer science at university."},
        {"role": "assistant", "content": "Nice! What is your daily routine?"},
        {"role": "user", "content": "I usually wake up at seven and review my notes before class."},
    ]
    r2 = client.post(
        f"/api/v1/study/{cid}/{node_id}/language-chat",
        json={
            "message": "Yes, there is a quiet library and are there any study rooms on your campus?",
            "history": history,
            "turn_index": 4,
            "mode": "exam_3parts",
        },
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["mode"] == "exam_3parts"
    assert d2["speaker_role"] == "partner"
    assert d2["part_index"] == 2
    assert "Parte 2/3" in d2["part_label"]
    assert d2["session_summary"] is None

    # 3. Turno en Parte 3/3 + finish=True -> speaker_role="teacher", part_index=3, session_summary con score_10 y passed
    history.extend(
        [
            {"role": "user", "content": "Yes, there is a quiet library and are there any study rooms on your campus?"},
            {"role": "assistant", "content": d2["reply_en"]},
            {"role": "user", "content": "Let's meet at the library at four because there are many quiet tables."},
        ]
    )
    r_fin = client.post(
        f"/api/v1/study/{cid}/{node_id}/language-chat",
        json={
            "message": "We need some notebooks and my last class finishes at three thirty.",
            "history": history,
            "turn_index": 7,
            "finish": True,
            "mode": "exam_3parts",
        },
    )
    assert r_fin.status_code == 200, r_fin.text
    dfin = r_fin.json()
    assert dfin["mode"] == "exam_3parts"
    assert dfin["speaker_role"] == "teacher"
    assert dfin["part_index"] == 3
    assert "Parte 3/3" in dfin["part_label"]
    summary = dfin["session_summary"]
    assert isinstance(summary, dict)
    assert 1.0 <= float(summary["score_10"]) <= 10.0
    assert summary["passed"] is (float(summary["score_10"]) >= 7.0)
    assert summary["passed"] is True
    assert summary["headline"].strip()
    assert len(summary["items"]) >= 2


def test_phrase_tts_supports_voice_role_teacher_and_partner(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import tts

    calls: list[tuple[str, str]] = []

    async def fake_run_edge_tts(text: str, voice: str, out_path: Path) -> dict[str, Any]:
        calls.append((text, voice))
        out_path.write_bytes(f"MP3::{voice}::{text}".encode())
        return {"sentences": [], "words": []}

    monkeypatch.setattr(tts, "_run_edge_tts", fake_run_edge_tts)

    phrase = "Welcome to your oral exam practice!"
    r_teacher = client.post(
        "/api/v1/study/local-ing9030/tts-phrase",
        json={"text": phrase, "lang": "en", "accent": "us", "voice_role": "teacher"},
    )
    assert r_teacher.status_code == 200
    assert calls[-1][1] == "en-US-JennyNeural"
    assert b"en-US-JennyNeural" in r_teacher.content

    r_partner = client.post(
        "/api/v1/study/local-ing9030/tts-phrase",
        json={"text": phrase, "lang": "en", "accent": "us", "voice_role": "partner"},
    )
    assert r_partner.status_code == 200
    assert calls[-1][1] == "en-US-AndrewNeural"
    assert b"en-US-AndrewNeural" in r_partner.content
    assert len(calls) == 2

    # Cache hit para partner con misma frase y rol
    r_partner_cached = client.post(
        "/api/v1/study/local-ing9030/tts-phrase",
        json={"text": phrase, "lang": "en", "accent": "us", "voice_role": "partner"},
    )
    assert r_partner_cached.status_code == 200
    assert len(calls) == 2


def test_dictation_question_never_leaks_audio_text() -> None:
    """Regresion v1.3.1: un dictado nunca debe revelar audio_text en el enunciado `question`."""
    from app.services.ai_router import (
        DEFAULT_DICTATION_QUESTION,
        sanitize_dictation_question,
    )
    from app.services.ingest import _normalize_prompt_item

    spoiled = "Escucha y transcribe: 'There isn't any milk in the fridge.'"
    cleaned = sanitize_dictation_question(spoiled, "There isn't any milk in the fridge.")
    assert cleaned == DEFAULT_DICTATION_QUESTION
    assert "milk" not in cleaned.lower()

    safe = "Escucha el audio sobre tu rutina diaria y escribe la frase en inglés."
    assert sanitize_dictation_question(safe, "I usually wake up at seven.") == safe

    normalized = _normalize_prompt_item(
        {
            "id": "q1",
            "question": spoiled,
            "challenge_type": "dictation",
            "language": "en",
            "rubric_points": ["Uso de any", "Contracción negativa"],
            "interaction_data": {
                "audio_text": "There isn't any milk in the fridge.",
                "accent": "us",
                "hint_es": "Presta atención a la negación.",
            },
        },
        p_idx=1,
        node_title="Food & Quantifiers",
        nid="T4",
        engine_type="language_studio",
        default_language="en",
    )
    assert normalized["question"] == DEFAULT_DICTATION_QUESTION
    assert "fridge" not in normalized["question"].lower()
    assert normalized["interaction_data"]["audio_text"] == "There isn't any milk in the fridge."


def test_complete_chat_prioritizes_gemini_for_large_ingest_and_blocks_8b_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regresion v1.3.2: prompts grandes en modo auto priorizan Gemini (1M contexto) y no degradan a 8B."""
    from app.services import ai_router

    called: list[str] = []

    monkeypatch.setattr(
        ai_router,
        "configured_providers",
        lambda: {"groq": True, "gemini": True, "ollama": False},
    )

    def fake_gemini(messages, **kwargs):  # type: ignore[no-untyped-def]
        called.append("gemini")
        return ai_router.AiCompletion(text='{"nodes": []}', provider="gemini", model="gemini-3.1-flash-lite")

    def fake_groq(messages, **kwargs):  # type: ignore[no-untyped-def]
        called.append("groq")
        return ai_router.AiCompletion(text="ok", provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "call_gemini", fake_gemini)
    monkeypatch.setattr(ai_router, "call_groq", fake_groq)

    # Prompt grande -> debe elegir gemini primero en modo auto
    res = ai_router.complete_chat(
        [{"role": "user", "content": "x" * 13000}],
        preferred_provider="auto",
        max_tokens=8192,
        allow_small_fallback=False,
    )
    assert res.provider == "gemini"
    assert called == ["gemini"]

    # Prompt corto -> sigue eligiendo groq primero por velocidad
    called.clear()
    res_short = ai_router.complete_chat(
        [{"role": "user", "content": "Hola"}],
        preferred_provider="auto",
        max_tokens=512,
    )
    assert res_short.provider == "groq"
    assert called == ["groq"]


def test_v140_consecutive_fails_demotion_and_reset_on_pass(client: TestClient) -> None:
    """v1.4.0: 2 fallos seguidos en mastery > 0 degradan 1 nivel y limpian cooldown; aprobar resetea consecutive_fails."""
    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    assert client.post("/api/v1/courses/install-pack", json=demo_pack).status_code == 200
    cid = "cl-pucv-inf2324-ccna1"
    nid = "B1-P2"

    # Subir B1-P2 a 1/3
    ev_up = client.post(
        f"/api/v1/study/{cid}/{nid}/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta completa"}], "score": 8.5, "cooldown_mode": "semester"},
    )
    assert ev_up.status_code == 200
    up_body = ev_up.json()
    assert up_body["progress"]["mastery_level"] == 1
    assert up_body["progress"]["consecutive_fails"] == 0
    assert up_body["demoted"] is False
    assert up_body["demotion_warning"] is False
    assert up_body["questions_upgraded"] is True

    # Fallo #1 en 1/3 -> mantiene nivel 1, consecutive_fails=1, demotion_warning=True
    ev_fail1 = client.post(
        f"/api/v1/study/{cid}/{nid}/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Incompleta"}], "score": 5.0},
    )
    assert ev_fail1.status_code == 200
    f1 = ev_fail1.json()
    assert f1["passed"] is False
    assert f1["progress"]["mastery_level"] == 1
    assert f1["progress"]["consecutive_fails"] == 1
    assert f1["demotion_warning"] is True
    assert f1["demoted"] is False

    # Aprobar en cooldown resetea consecutive_fails a 0 sin degradar
    ev_recover = client.post(
        f"/api/v1/study/{cid}/{nid}/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Recuperado"}], "score": 8.0},
    )
    assert ev_recover.status_code == 200
    rec = ev_recover.json()
    assert rec["passed"] is True
    assert rec["progress"]["mastery_level"] == 1
    assert rec["progress"]["consecutive_fails"] == 0
    assert rec["demoted"] is False
    assert rec["demotion_warning"] is False

    # Dos fallos seguidos desde 1/3 -> fallo 1 advierte, fallo 2 degrada a 0/3 y limpia next_review_at
    ev_f1 = client.post(
        f"/api/v1/study/{cid}/{nid}/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Fallo 1"}], "score": 4.5},
    )
    assert ev_f1.status_code == 200
    assert ev_f1.json()["demotion_warning"] is True
    assert ev_f1.json()["progress"]["consecutive_fails"] == 1

    ev_f2 = client.post(
        f"/api/v1/study/{cid}/{nid}/evaluate",
        json={"answers": [{"prompt_id": "q1", "text": "Fallo 2"}], "score": 4.0},
    )
    assert ev_f2.status_code == 200
    f2 = ev_f2.json()
    assert f2["demoted"] is True
    assert f2["demotion_warning"] is False
    assert f2["progress"]["mastery_level"] == 0
    assert f2["progress"]["consecutive_fails"] == 0
    assert f2["progress"]["next_review_at"] is None
    assert f2["questions_upgraded"] is True

    # GET /tree refleja el estado degradado
    tree = client.get(f"/api/v1/courses/{cid}/tree").json()
    assert tree["progress"][nid]["mastery_level"] == 0
    assert tree["progress"][nid]["consecutive_fails"] == 0
    assert tree["progress"][nid]["next_review_at"] is None


def test_v140_regenerate_questions_adaptive_difficulty_ladder() -> None:
    """v1.4.0: regenerate_questions_with_ai escala cantidad y exigencia en niveles 0 (2-3), 1 (3-4) y 2 (4-5)."""
    from app.services import ai_router

    base_prompts = [
        {
            "id": "q1",
            "question": "¿Cuál es la diferencia entre OSI y TCP/IP?",
            "rubric_points": ["Distingue 7 capas OSI de 4 capas TCP/IP", "Relaciona encapsulamiento"],
            "challenge_type": "concept",
            "language": "text",
        },
        {
            "id": "q2",
            "question": "¿Qué rol cumplen IEEE e IETF?",
            "rubric_points": ["IEEE estandariza capas bajas", "IETF publica RFCs de Internet"],
            "challenge_type": "concept",
            "language": "text",
        },
    ]

    qs_lvl0, prov0 = ai_router.regenerate_questions_with_ai(
        course_title="Redes de Computadores",
        world_metaphor="Edificio NetTower",
        node_title="Modelo OSI vs TCP/IP",
        node_summary="Capas de red y encapsulamiento",
        story_script="OSI divide la red en 7 capas y TCP/IP en 4 capas funcionales.",
        eval_prompts=base_prompts,
        branch="theory",
        difficulty_level=0,
    )
    assert prov0 == "local_fallback"
    assert 2 <= len(qs_lvl0) <= 3

    qs_lvl1, prov1 = ai_router.regenerate_questions_with_ai(
        course_title="Redes de Computadores",
        world_metaphor="Edificio NetTower",
        node_title="Modelo OSI vs TCP/IP",
        node_summary="Capas de red y encapsulamiento",
        story_script="OSI divide la red en 7 capas y TCP/IP en 4 capas funcionales.",
        eval_prompts=base_prompts,
        branch="theory",
        difficulty_level=1,
    )
    assert prov1 == "local_fallback"
    assert 3 <= len(qs_lvl1) <= 4

    qs_lvl2, prov2 = ai_router.regenerate_questions_with_ai(
        course_title="Redes de Computadores",
        world_metaphor="Edificio NetTower",
        node_title="Modelo OSI vs TCP/IP",
        node_summary="Capas de red y encapsulamiento",
        story_script="OSI divide la red en 7 capas y TCP/IP en 4 capas funcionales.",
        eval_prompts=base_prompts,
        branch="theory",
        difficulty_level=2,
    )
    assert prov2 == "local_fallback"
    assert 4 <= len(qs_lvl2) <= 5


def test_v140_exam_route_realistic_time_clamping_and_bilingual_topics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v1.4.0: clamping anti-inflado (repaso <= 15m, teoría <= 25m, total_minutes exacto) y 0 falsos positivos ES/EN."""
    from datetime import date, timedelta

    from app.services import ai_router

    today = date(2026, 6, 1)
    exam_dt = (today + timedelta(days=3)).isoformat()
    nodes = [
        {
            "id": "N1",
            "title": "Comida y Restaurante",
            "block": "Bloque 1",
            "branch": "theory",
            "parent_ids": [],
            "mastery_level": 2,
            "best_score": 9.0,
            "last_score": 9.0,
            "consecutive_fails": 0,
            "summary": "Vocabulario para ordenar comida, bebidas y menús en restaurantes.",
            "story_script": "Aprenderás a pedir comida en un restaurante usando cuantificadores.",
        },
        {
            "id": "N2",
            "title": "Casa, Muebles y Habitaciones",
            "block": "Bloque 1",
            "branch": "theory",
            "parent_ids": ["N1"],
            "mastery_level": 0,
            "best_score": 0.0,
            "last_score": None,
            "consecutive_fails": 0,
            "summary": "Descripción de muebles y objetos del hogar.",
            "story_script": "Usa there is y there are para describir muebles en tu casa.",
        },
        {
            "id": "P1",
            "title": "Taller Oral Integrador",
            "block": "Práctica",
            "branch": "practice",
            "parent_ids": ["N2"],
            "mastery_level": 0,
            "best_score": 0.0,
            "last_score": None,
            "consecutive_fails": 0,
            "summary": "Simulacro completo de examen.",
            "story_script": "Simulacro oral y escrito.",
        },
    ]

    # Simular un LLM que infla tiempos a 60 min y reporta falsos positivos bilingües ('Food', 'Furniture')
    def fake_complete_chat(_messages: list[dict[str, str]], **_kwargs: Any) -> AiCompletion:
        payload = {
            "strategy_summary": "Plan intensivo.",
            "recommended_cooldown_mode": "urgency",
            "days": [
                {
                    "day_label": "Día 1 (Hoy)",
                    "date": today.isoformat(),
                    "focus": "Bloque inicial",
                    "steps": [
                        {
                            "node_id": "N1",
                            "node_title": "Comida y Restaurante",
                            "branch": "theory",
                            "action": "spaced_review",
                            "target_mastery": 3,
                            "estimated_minutes": 60,
                            "reason": "Repaso espaciado.",
                        },
                        {
                            "node_id": "N2",
                            "node_title": "Casa, Muebles y Habitaciones",
                            "branch": "theory",
                            "action": "study_and_eval",
                            "target_mastery": 1,
                            "estimated_minutes": 55,
                            "reason": "Teoría nueva.",
                        },
                        {
                            "node_id": "P1",
                            "node_title": "Taller Oral Integrador",
                            "branch": "practice",
                            "action": "practice_exam",
                            "target_mastery": 1,
                            "estimated_minutes": 75,
                            "reason": "Simulacro.",
                        },
                    ],
                }
            ],
            "uncovered_topics": ["Food", "Furniture", "Quantum Mechanics"],
        }
        return AiCompletion(text=json.dumps(payload), provider="groq", model="llama-3.3-70b-versatile")

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)

    route_ai, _ed, _dl, prov = ai_router.generate_exam_route_with_ai(
        course_title="Inglés 1",
        engine_type="language_studio",
        nodes=nodes,
        exam_date=exam_dt,
        hours_per_day=2.0,
        exam_topics="Food\nFurniture\nQuantum Mechanics",
        today=today,
    )
    assert prov == "groq"
    day0 = route_ai["days"][0]
    steps = day0["steps"]
    assert steps[0]["estimated_minutes"] <= 15  # repaso espaciado nunca > 15 min
    assert steps[1]["estimated_minutes"] <= 25  # teoría nueva nunca > 25 min
    assert steps[2]["estimated_minutes"] <= 35  # práctica nunca > 35 min
    assert day0["total_minutes"] == sum(s["estimated_minutes"] for s in steps)
    # Food y Furniture están cubiertos semánticamente por los nodos en español; Quantum Mechanics no
    assert "Food" not in route_ai["uncovered_topics"]
    assert "Furniture" not in route_ai["uncovered_topics"]
    assert "Quantum Mechanics" in route_ai["uncovered_topics"]

    # Verificar también el detector offline directamente
    offline_uncovered = ai_router._detect_uncovered_topics("Food\nRestaurant\nFurniture\nAstrophysics", nodes)
    assert "Food" not in offline_uncovered
    assert "Restaurant" not in offline_uncovered
    assert "Furniture" not in offline_uncovered
    assert "Astrophysics" in offline_uncovered


def test_v140_exam_route_day_check_generate_and_evaluate_offline(client: TestClient) -> None:
    """v1.4.0: endpoints /exam-route/day-check y /day-check/evaluate funcionan offline con 4-6 preguntas y weak_nodes."""
    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    assert client.post("/api/v1/courses/install-pack", json=demo_pack).status_code == 200
    cid = "cl-pucv-inf2324-ccna1"
    node_ids = [n["id"] for n in demo_pack["nodes"][:3]]

    gen_res = client.post(
        f"/api/v1/courses/{cid}/exam-route/day-check",
        json={"node_ids": node_ids, "day_label": "Día 1 (Hoy)"},
    )
    assert gen_res.status_code == 200, gen_res.text
    gen_body = gen_res.json()
    assert gen_body["day_label"] == "Día 1 (Hoy)"
    assert gen_body["provider"] == "local_fallback"
    questions = gen_body["questions"]
    assert 4 <= len(questions) <= 6
    assert all(q["node_id"] in node_ids for q in questions)

    # Evaluación reprobada (respuestas vacías) -> passed=False, weak_nodes no vacío, recommend_extra_round=False
    eval_fail = client.post(
        f"/api/v1/courses/{cid}/exam-route/day-check/evaluate",
        json={
            "day_label": "Día 1 (Hoy)",
            "questions": questions,
            "answers": [{"prompt_id": q["id"], "text": ""} for q in questions],
        },
    )
    assert eval_fail.status_code == 200, eval_fail.text
    fail_body = eval_fail.json()
    assert fail_body["passed"] is False
    assert fail_body["score"] < 7.0
    assert fail_body["recommend_extra_round"] is False
    assert len(fail_body["weak_nodes"]) >= 1
    assert fail_body["provider"] == "local_fallback"

    # Evaluación aprobada cubriendo todos los rubric_points -> passed=True y recommend_extra_round=True
    eval_pass = client.post(
        f"/api/v1/courses/{cid}/exam-route/day-check/evaluate",
        json={
            "day_label": "Día 1 (Hoy)",
            "questions": questions,
            "answers": [
                {"prompt_id": q["id"], "text": " ".join(q["rubric_points"])}
                for q in questions
            ],
        },
    )
    assert eval_pass.status_code == 200, eval_pass.text
    pass_body = eval_pass.json()
    assert pass_body["passed"] is True
    assert pass_body["score"] >= 7.0
    assert pass_body["recommend_extra_round"] is True
    assert pass_body["provider"] == "local_fallback"


# ---------------- v1.5.0: Ingesta Multi-Pasada (Map-Reduce por bloques) ----------------


def test_v150_group_chunks_into_batches_natural_order_small_and_max_batches() -> None:
    from app.services.ingest import ExtractedChunk, _group_chunks_into_batches

    # 1. Cargas pequenas no se parten innecesariamente y ordenan numericamente 1..12
    shuffled_names = [f"unidad_{i:02d}.md" for i in [10, 2, 12, 1, 11, 3, 9, 4, 8, 5, 7, 6]]
    small_chunks = [
        ExtractedChunk(
            source_file=fname,
            section_title="Intro",
            content=f"Resumen compacto de {fname} sobre redes y protocolos.",
        )
        for fname in shuffled_names
    ]
    small_batches = _group_chunks_into_batches(small_chunks, batch_max_chunks=55, batch_max_chars=34000, max_batches=6)
    assert len(small_batches) == 1
    assert [c.source_file for c in small_batches[0]] == [f"unidad_{i:02d}.md" for i in range(1, 13)]

    # 2. Carga media-extensa (12 archivos x 8 chunks x ~1000 chars = ~96k chars) -> 3..4 lotes contiguos en orden natural
    medium_chunks: list[ExtractedChunk] = []
    for fname in shuffled_names:
        for s_idx in range(1, 9):
            medium_chunks.append(
                ExtractedChunk(
                    source_file=fname,
                    section_title=f"Seccion {s_idx}",
                    content=f"[{fname} S{s_idx}] " + ("Contenido tecnico de redes TCP/IP y enrutamiento. " * 20),
                )
            )
    med_batches = _group_chunks_into_batches(medium_chunks, batch_max_chunks=55, batch_max_chars=34000, max_batches=6)
    assert 2 <= len(med_batches) <= 6
    flattened_files: list[str] = []
    for batch in med_batches:
        for ch in batch:
            if not flattened_files or flattened_files[-1] != ch.source_file:
                flattened_files.append(ch.source_file)
    assert flattened_files == [f"unidad_{i:02d}.md" for i in range(1, 13)]

    # 3. Carga masiva (> 260k chars, 30 archivos) -> estrictamente <= max_batches (6) con reparto equilibrado
    huge_chunks: list[ExtractedChunk] = []
    for f_idx in range(1, 31):
        fname = f"{f_idx:02d}_clase_redes.pdf"
        for p_idx in range(1, 11):
            huge_chunks.append(
                ExtractedChunk(
                    source_file=fname,
                    section_title=f"Pagina {p_idx}",
                    content=f"Clase {f_idx:02d} Pag {p_idx}: " + ("Arquitectura OSI, VLAN, OSPF, BGP y subredes. " * 19),
                )
            )
    huge_batches = _group_chunks_into_batches(huge_chunks, batch_max_chunks=55, batch_max_chars=34000, max_batches=6)
    assert len(huge_batches) == 6
    assert sum(len(b) for b in huge_batches) == len(huge_chunks)
    assert all(len(b) > 0 for b in huge_batches)


def test_v150_multipass_ingest_12_files_high_coverage_and_valid_dag(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    # 12 archivos simulados (~120 chunks, ~90k chars) en orden desordenado
    files_payload: list[tuple[str, tuple[str, bytes, str]]] = []
    for f_idx in [10, 2, 12, 1, 11, 3, 9, 4, 8, 5, 7, 6]:
        sections = [
            f"## Unidad {f_idx:02d} Tema {s_idx:02d}\n"
            + (
                f"Explicacion tecnica de redes de computadores unidad {f_idx:02d} seccion {s_idx:02d} "
                "sobre encapsulacion, TCP, UDP, enrutamiento IPv4 y subnetting. "
                * 5
            )
            for s_idx in range(1, 11)
        ]
        md_bytes = "\n\n".join(sections).encode("utf-8")
        files_payload.append(("files", (f"{f_idx:02d}_redes.md", md_bytes, "text/markdown")))

    ai_calls: list[dict[str, Any]] = []

    def fake_complete_chat(messages: list[dict[str, str]], **kwargs: Any) -> ai_router.AiCompletion:
        call_num = len(ai_calls) + 1
        ai_calls.append({"messages": messages, "kwargs": kwargs})
        payload = {
            "nodes": [
                {
                    "id": f"B{call_num}_T1",
                    "parent_ids": [],
                    "branch": "theory",
                    "block": f"Bloque {call_num} · Redes",
                    "title": f"Fundamentos Bloque {call_num} · Capa Base",
                    "summary": f"Resumen bloque {call_num} T1",
                    "story_script": (
                        f"En el bloque {call_num} estudiamos **encapsulacion**, **direccionamiento IP** y **control de flujo** "
                        "para comprender como viajan los paquetes entre nodos de red."
                    ),
                    "eval_prompts": [
                        {
                            "id": "q1",
                            "question": f"Explica la encapsulacion en el bloque {call_num}.",
                            "rubric_points": ["Define encapsulacion por capas", "Relaciona cabeceras y PDU"],
                            "challenge_type": "concept",
                            "language": "text",
                            "starter_code": None,
                        },
                        {
                            "id": "q2",
                            "question": f"¿Que falla si se configura mal la mascara en el bloque {call_num}?",
                            "rubric_points": ["Identifica error de subred", "Explica perdida de ruteo"],
                            "challenge_type": "concept",
                            "language": "text",
                            "starter_code": None,
                        },
                    ],
                },
                {
                    "id": f"B{call_num}_T2",
                    "parent_ids": [f"B{call_num}_T1"],
                    "branch": "theory",
                    "block": f"Bloque {call_num} · Redes",
                    "title": f"Protocolos Bloque {call_num} · Transporte",
                    "summary": f"Resumen bloque {call_num} T2",
                    "story_script": (
                        f"Continuando el bloque {call_num}, analizamos **TCP**, **UDP** y **handshaking** en escenarios reales."
                    ),
                    "eval_prompts": [
                        {
                            "id": "q1",
                            "question": f"Compara TCP y UDP en el bloque {call_num}.",
                            "rubric_points": ["Diferencia confiabilidad y latencia", "Cita ejemplos de uso"],
                            "challenge_type": "concept",
                            "language": "text",
                            "starter_code": None,
                        }
                    ],
                },
                {
                    "id": f"B{call_num}_T3",
                    "parent_ids": [],
                    "branch": "theory",
                    "block": f"Bloque {call_num} · Redes",
                    "title": f"Enrutamiento Bloque {call_num} · Tablas",
                    "summary": f"Resumen bloque {call_num} T3",
                    "story_script": (
                        f"En la segunda columna del bloque {call_num} revisamos **OSPF**, **BGP** y **metricas de ruta**."
                    ),
                    "eval_prompts": [
                        {
                            "id": "q1",
                            "question": f"Explica como selecciona rutas OSPF en el bloque {call_num}.",
                            "rubric_points": ["Usa costo de enlace", "Aplica algoritmo Dijkstra"],
                            "challenge_type": "concept",
                            "language": "text",
                            "starter_code": None,
                        }
                    ],
                },
                {
                    "id": f"B{call_num}_P1",
                    "parent_ids": [f"B{call_num}_T1", f"B{call_num}_T2", f"B{call_num}_T3"],
                    "branch": "practice",
                    "block": f"Bloque {call_num} · Taller",
                    "title": f"Taller Integrador Bloque {call_num}",
                    "summary": f"Practica bloque {call_num}",
                    "story_script": (
                        f"Objetivo: resolver casos practicos del bloque {call_num} sin apuntes.\n"
                        "Integra encapsulacion, transporte y enrutamiento para aprobar con >= 7/10."
                    ),
                    "eval_prompts": [
                        {
                            "id": f"q{q_i}",
                            "question": f"Caso practico {q_i} del bloque {call_num}: diagnostica el trafico de red.",
                            "rubric_points": [f"Diagnostico {q_i}", "Justificacion tecnica"],
                            "challenge_type": "concept",
                            "language": "text",
                            "starter_code": None,
                        }
                        for q_i in range(1, 7)
                    ],
                },
            ]
        }
        return ai_router.AiCompletion(
            text=json.dumps(payload, ensure_ascii=False),
            provider="groq",
            model="llama-3.3-70b-versatile",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_complete_chat)
    monkeypatch.setattr(ai_router, "configured_providers", lambda: {"groq": True, "gemini": False, "ollama": False})

    res = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2324",
            "title": "Redes de Computadores",
            "mode": "replace",
        },
        files=files_payload,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["multi_pass"] is True
    assert body["batches_processed"] >= 2
    assert len(ai_calls) == body["batches_processed"]
    assert body["coverage_pct"] >= 90
    assert body["coverage_warning"] is None
    assert body["node_count"] >= 10
    assert body["provider"] == "groq"

    # Verificar que llamadas posteriores reciben el indice compacto de bloques previos
    assert "B1_T1" in ai_calls[1]["messages"][1]["content"]
    assert ai_calls[0]["kwargs"].get("max_tokens") == 6144
    assert ai_calls[0]["kwargs"].get("allow_small_fallback") is False

    # Verificar el DAG persistido en SQLite via GET /api/v1/courses/{course_id}/tree
    tree_res = client.get(f"/api/v1/courses/{body['course_id']}/tree")
    assert tree_res.status_code == 200, tree_res.text
    nodes = tree_res.json()["nodes"]
    assert len(nodes) == body["node_count"]
    node_ids = [n["id"] for n in nodes]
    assert len(node_ids) == len(set(node_ids))  # 100% IDs unicos
    valid_id_set = set(node_ids)
    for n in nodes:
        for pid in n["parent_ids"]:
            assert pid in valid_id_set
            assert pid != n["id"]
    practice_nodes = [n for n in nodes if n["branch"] == "practice"]
    assert len(practice_nodes) >= 2
    for pn in practice_nodes:
        assert len(pn["eval_prompts"]) >= 6
        assert len(pn["parent_ids"]) >= 1
    root_theory_nodes = [n for n in nodes if n["branch"] == "theory" and len(n["parent_ids"]) == 0]
    assert len(root_theory_nodes) >= body["batches_processed"]


def test_v150_small_upload_uses_single_pass_without_extra_latency(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ai_router

    calls = 0

    def fake_single_pass(messages: list[dict[str, str]], **kwargs: Any) -> ai_router.AiCompletion:
        nonlocal calls
        calls += 1
        nodes = [
            {
                "id": f"T{i}",
                "parent_ids": [] if i in (1, 3) else [f"T{i - 1}"],
                "branch": "theory",
                "block": f"Bloque {1 if i <= 2 else 2}",
                "title": f"Concepto {i} de Algoritmos",
                "summary": f"Resumen {i}",
                "story_script": f"Explicacion clara de **complejidad** y **recurrencias** para el concepto {i}.",
                "eval_prompts": [
                    {
                        "id": "q1",
                        "question": f"Explica el concepto {i}.",
                        "rubric_points": ["Define el concepto", "Aplica a un caso"],
                        "challenge_type": "concept",
                        "language": "text",
                        "starter_code": None,
                    }
                ],
            }
            for i in range(1, 6)
        ]
        nodes.append(
            {
                "id": "P1",
                "parent_ids": ["T1", "T3"],
                "branch": "practice",
                "block": "Bloque Practico",
                "title": "Taller de Algoritmos",
                "summary": "Taller",
                "story_script": "Objetivo: practicar complejidad y recurrencias sin apuntes.",
                "eval_prompts": [
                    {
                        "id": f"q{k}",
                        "question": f"Ejercicio {k} de analisis de algoritmos.",
                        "rubric_points": ["Calcula cota asintotica", "Justifica"],
                        "challenge_type": "concept",
                        "language": "text",
                        "starter_code": None,
                    }
                    for k in range(1, 7)
                ],
            }
        )
        return ai_router.AiCompletion(
            text=json.dumps({"nodes": nodes}, ensure_ascii=False),
            provider="groq",
            model="llama-3.3-70b-versatile",
        )

    monkeypatch.setattr(ai_router, "complete_chat", fake_single_pass)
    monkeypatch.setattr(ai_router, "configured_providers", lambda: {"groq": True, "gemini": False, "ollama": False})

    # 2 archivos pequenos (~10k chars totales)
    file1 = ("# Unidad 1: Notacion Asintotica\n" + ("Analisis Big-O, Omega y Theta en algoritmos iterativos. " * 90)).encode("utf-8")
    file2 = ("# Unidad 2: Divide y Venceras\n" + ("Teorema Maestro, MergeSort y QuickSort en arreglos grandes. " * 90)).encode("utf-8")
    assert 8000 <= len(file1) + len(file2) <= 14000

    res = client.post(
        "/api/v1/courses/ingest-local",
        data={
            "course_code": "INF2210",
            "title": "Analisis de Algoritmos",
            "mode": "replace",
        },
        files=[
            ("files", ("01_asintotica.md", file1, "text/markdown")),
            ("files", ("02_divide.md", file2, "text/markdown")),
        ],
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["multi_pass"] is False
    assert body["batches_processed"] == 1
    assert calls == 1
    assert body["coverage_pct"] == 100
    assert body["coverage_warning"] is None


def test_v151_markdown_tables_preserved_in_story_and_stripped_from_tts() -> None:
    """Regresion v1.5.1: tablas Markdown se preservan en historia y se excluyen del audio TTS."""
    from app.services.ai_router import _strip_bullets
    from app.services.ingest import _strip_bullet_lists
    from app.services.tts import strip_code_blocks_and_markdown_for_tts

    story = (
        "En Present Simple la regla cambia en tercera persona.\n\n"
        "| Pronombre | Afirmativo | Negativo | Pregunta |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| I / You / We / They | work | don't work | Do you work? |\n"
        "| He / She / It | **works** | doesn't work | Does she work? |\n\n"
        "Recuerda no agregar **-s** despues de `doesn't`."
    )

    # 1. TTS debe omitir completamente la tabla y conservar ambos parrafos
    spoken = strip_code_blocks_and_markdown_for_tts(story)
    assert "Pronombre" not in spoken
    assert "doesn't work" not in spoken
    assert "|" not in spoken
    assert "En Present Simple la regla cambia en tercera persona." in spoken
    assert "Recuerda no agregar -s despues de doesn't." in spoken

    # 2. Tabla sin pipes exteriores tambien se omite en TTS
    story_no_outer = "Intro.\n\nForma | Uso\n--- | ---\nmuch | incontable\n\nCierre."
    spoken2 = strip_code_blocks_and_markdown_for_tts(story_no_outer)
    assert "incontable" not in spoken2
    assert "Intro." in spoken2 and "Cierre." in spoken2

    # 3. _strip_bullets y _strip_bullet_lists preservan la tabla intacta
    assert "| Pronombre | Afirmativo | Negativo | Pregunta |" in _strip_bullets(story)
    assert "| :--- | :--- | :--- | :--- |" in _strip_bullets(story)
    assert "| Pronombre | Afirmativo | Negativo | Pregunta |" in _strip_bullet_lists(story)
    assert "| :--- | :--- | :--- | :--- |" in _strip_bullet_lists(story)


def test_v154_language_eval_strips_java_blocks_and_never_marks_failed_with_full_rubric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regresion v1.5.4: en language_studio no se cuela codigo Java y 2/2 criterios nunca es 'failed'."""
    from app.services import ai_router

    fake_json = {
        "score": 5.5,
        "covered_points": ["q1::0", "q1::1"],
        "imprecisions": ["Falta el verbo is en He is always late for class."],
        "re_explanation": (
            "Recuerda usar **to be** antes de late.\n\n"
            "```java\nString frase = \"He always late\";\n```"
        ),
        "routing_suggestion": "Reintenta este nodo reforzando to be.",
        "prompt_reviews": [
            {
                "prompt_id": "q1",
                "status": "failed",
                "diagnosis": "Falta el verbo principal is.",
                "code_fixes": [
                    {
                        "broken_snippet": "He always late for class",
                        "fixed_snippet": "He is always late for class",
                        "why": "Este cambio añade el verbo is.",
                    }
                ],
                "corrected_solution": "He is always late for class.",
            }
        ],
    }

    monkeypatch.setattr(
        ai_router,
        "complete_chat",
        lambda *args, **kwargs: ai_router.AiCompletion(
            text=json.dumps(fake_json), provider="groq", model="llama-3.3-70b-versatile"
        ),
    )

    res = ai_router.evaluate_with_ai(
        node_title="Present Simple",
        story_script="Present Simple routines",
        eval_prompts=[
            {
                "id": "q1",
                "question": "Traduce: Él siempre llega tarde a clase.",
                "rubric_points": ["Adverbio always", "Orden SVO"],
                "challenge_type": "translate",
                "language": "en",
            }
        ],
        answers_by_prompt={"q1": "He always late for class"},
        engine_type="language_studio",
    )
    assert res["re_explanation"] is not None
    assert "```java" not in res["re_explanation"]
    assert "String frase" not in res["re_explanation"]
    assert res["prompt_reviews"][0]["status"] == "partial"
