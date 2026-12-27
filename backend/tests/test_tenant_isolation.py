"""Tests de Fase 1: aislamiento multiusuario, capa dual SQLite/Postgres, ChunkSearchStore y auth Cloud."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.cloud.auth import CurrentUser, get_current_user
from app.config import db_path, dotenv_path, fixtures_dir
from app.db.adapter import (
    DbConnection,
    DbRow,
    resolve_db_dialect,
    translate_sql_placeholders,
)
from app.db.chunk_store import ChunkSearchStore
from app.db.database import SCHEMA_POSTGRES_PATH, init_db
from app.services.pack_manager import install_pack

_TEST_JWT_SECRET = "brotal-cloud-phase1-test-secret-key-256bits"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_jwt(
    payload: dict[str, Any],
    secret: str = _TEST_JWT_SECRET,
    *,
    alg: str = "HS256",
) -> str:
    header = {"alg": alg, "typ": "JWT"}
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    if alg == "none":
        return f"{h_b64}.{p_b64}."
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def _auth_headers(
    user_id: str,
    *,
    email: str | None = None,
    full_name: str | None = None,
    exp_offset: int = 3600,
    secret: str = _TEST_JWT_SECRET,
) -> dict[str, str]:
    payload: dict[str, Any] = {
        "sub": user_id,
        "aud": "authenticated",
        "exp": int(time.time()) + exp_offset,
    }
    if email is not None:
        payload["email"] = email
    if full_name is not None:
        payload["user_metadata"] = {"full_name": full_name}
    token = _make_jwt(payload, secret=secret)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def cloud_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_MODE", "cloud")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", _TEST_JWT_SECRET)
    monkeypatch.delenv("SUPABASE_JWKS_URL", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)


# ---------------- Autenticacion Cloud vs Bypass Local ----------------


def test_local_mode_bypasses_auth_and_returns_local_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_MODE", "local")
    user = get_current_user(None)
    assert user == CurrentUser(id="local", role="student", plan="local")


def test_cloud_auth_rejects_missing_invalid_expired_and_alg_none_tokens(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Sin token -> 401 en todos los routers protegidos
    for method, url in [
        ("GET", "/api/v1/profile"),
        ("GET", "/api/v1/courses"),
        ("GET", "/api/v1/settings/providers"),
        ("GET", "/api/v1/chat/cl-pucv-inf2324-ccna1"),
        ("GET", "/api/v1/careers/cl-pucv-inf-2022"),
    ]:
        resp = client.request(method, url)
        assert resp.status_code == 401, f"{method} {url} should require Bearer token"

    # 2. Firma invalida -> 401
    bad_sig = _auth_headers("user-bad", secret="wrong-secret")
    assert client.get("/api/v1/profile", headers=bad_sig).status_code == 401

    # 3. Token expirado -> 401
    expired = _auth_headers("user-exp", exp_offset=-600)
    assert client.get("/api/v1/profile", headers=expired).status_code == 401

    # 4. Ataque alg=none -> 401
    alg_none = _make_jwt({"sub": "attacker", "exp": int(time.time()) + 3600}, alg="none")
    assert (
        client.get("/api/v1/profile", headers={"Authorization": f"Bearer {alg_none}"}).status_code
        == 401
    )

    # 5. sub="local" bloqueado en modo Cloud -> 401
    spoof_local = _auth_headers("local")
    assert client.get("/api/v1/profile", headers=spoof_local).status_code == 401

    # 6. Sin configuracion JWT en Cloud -> 503 cuando viene token Bearer
    monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
    valid_fmt = _auth_headers("user-noconfig")
    assert client.get("/api/v1/profile", headers=valid_fmt).status_code == 503


def test_cloud_auth_auto_provisions_users_and_preserves_role_and_plan(
    client: TestClient,
    cloud_env: None,
) -> None:
    headers_a = _auth_headers("uuid-alice-001", email="alice@uni.cl", full_name="Alice Dev")
    res = client.get("/api/v1/profile", headers=headers_a)
    assert res.status_code == 200, res.text
    prof = res.json()
    assert prof["user_id"] == "uuid-alice-001"
    assert prof["display_name"] == "Alice Dev"

    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        u_row = raw.execute("SELECT * FROM users WHERE id = ?;", ("uuid-alice-001",)).fetchone()
        assert u_row is not None
        assert u_row["email"] == "alice@uni.cl"
        assert u_row["display_name"] == "Alice Dev"
        assert u_row["role"] == "student"
        assert u_row["plan"] == "free"

        # Simular upgrade a Plus/Teacher: llamadas posteriores no deben sobreescribirlo
        raw.execute(
            "UPDATE users SET role = 'teacher', plan = 'plus', plan_source = 'manual' WHERE id = ?;",
            ("uuid-alice-001",),
        )
        raw.commit()

    res2 = client.get("/api/v1/profile", headers=headers_a)
    assert res2.status_code == 200
    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        u_row2 = raw.execute("SELECT * FROM users WHERE id = ?;", ("uuid-alice-001",)).fetchone()
        assert u_row2["role"] == "teacher"
        assert u_row2["plan"] == "plus"
        assert u_row2["plan_source"] == "manual"


# ---------------- Aislamiento de Perfil ----------------


def test_tenant_isolation_profile(client: TestClient, cloud_env: None) -> None:
    headers_a = _auth_headers("tenant-a", email="a@example.com", full_name="Usuario A")
    headers_b = _auth_headers("tenant-b", email="b@example.com", full_name="Usuario B")

    patch_a = client.patch(
        "/api/v1/profile",
        headers=headers_a,
        json={
            "display_name": "Alice Custom",
            "career_id": "cl-pucv-inf-2022",
            "theme": "light",
            "cooldown_mode": "urgency",
            "explanation_style": "structured",
            "question_style": "scenario",
        },
    )
    assert patch_a.status_code == 200
    assert patch_a.json()["display_name"] == "Alice Custom"
    assert patch_a.json()["theme"] == "light"

    prof_b = client.get("/api/v1/profile", headers=headers_b)
    assert prof_b.status_code == 200
    body_b = prof_b.json()
    assert body_b["user_id"] == "tenant-b"
    assert body_b["display_name"] == "Usuario B"
    assert body_b["career_id"] is None
    assert body_b["theme"] == "dark"
    assert body_b["cooldown_mode"] == "semester"
    assert body_b["explanation_style"] == "narrative"
    assert body_b["question_style"] == "direct"

    patch_b = client.patch(
        "/api/v1/profile",
        headers=headers_b,
        json={"display_name": "Bob Custom", "curriculum_mode": "free"},
    )
    assert patch_b.status_code == 200

    # Usuario A sigue intacto
    prof_a_again = client.get("/api/v1/profile", headers=headers_a).json()
    assert prof_a_again["display_name"] == "Alice Custom"
    assert prof_a_again["curriculum_mode"] == "realistic"
    assert prof_a_again["career_id"] == "cl-pucv-inf-2022"


# ---------------- Aislamiento de Cursos, Nodos, Progreso, Evaluaciones y Derivados ----------------


def test_tenant_isolation_courses_nodes_progress_evals_and_careers(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.routers import study as study_router

    async def _fake_cinema_audios(_course_id: str, narrations: list[str]) -> list[None]:
        return [None for _ in narrations]

    monkeypatch.setattr(study_router, "synthesize_cinema_act_audios", _fake_cinema_audios)

    headers_a = _auth_headers("tenant-a", email="a@example.com", full_name="Alice")
    headers_b = _auth_headers("tenant-b", email="b@example.com", full_name="Bob")
    demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
    cid = demo_pack["id"]  # "cl-pucv-inf2324-ccna1"

    # 1. Ambos instalan el MISMO course_id sin colisiones
    r_a = client.post("/api/v1/courses/install-pack", headers=headers_a, json=demo_pack)
    r_b = client.post("/api/v1/courses/install-pack", headers=headers_b, json=demo_pack)
    assert r_a.status_code == 200, r_a.text
    assert r_b.status_code == 200, r_b.text
    assert r_a.json()["course_id"] == cid
    assert r_b.json()["course_id"] == cid

    # 2. Ambos crean un curso manual con el MISMO id explicito
    m_a = client.post(
        "/api/v1/courses/manual",
        headers=headers_a,
        json={"id": "manual-shared-id", "code": "ALGO1", "name": "Ramo Privado Alice"},
    )
    m_b = client.post(
        "/api/v1/courses/manual",
        headers=headers_b,
        json={"id": "manual-shared-id", "code": "ALGO1", "name": "Ramo Privado Bob"},
    )
    assert m_a.status_code == 201
    assert m_b.status_code == 201

    list_a = client.get("/api/v1/courses", headers=headers_a).json()
    list_b = client.get("/api/v1/courses", headers=headers_b).json()
    assert {c["title"] for c in list_a} == {demo_pack["title"], "Ramo Privado Alice"}
    assert {c["title"] for c in list_b} == {demo_pack["title"], "Ramo Privado Bob"}

    # 3. Usuario A evalua B1-P2, registra examen oral en B1-P1 y genera exam-route + storyboard
    ev_a = client.post(
        f"/api/v1/study/{cid}/B1-P2/evaluate",
        headers=headers_a,
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta de Alice"}], "score": 9.4},
    )
    assert ev_a.status_code == 200, ev_a.text
    assert ev_a.json()["progress"]["mastery_level"] == 1
    assert ev_a.json()["progress"]["best_score"] == 9.4

    oral_a = client.post(
        f"/api/v1/study/{cid}/B1-P1/oral-exam/register",
        headers=headers_a,
        json={"score_10": 8.5},
    )
    assert oral_a.status_code == 200, oral_a.text
    assert oral_a.json()["progress"]["mastery_level"] == 1

    route_a = client.post(
        f"/api/v1/courses/{cid}/exam-route",
        headers=headers_a,
        json={"exam_date": "2027-06-15", "hours_per_day": 2.5, "goal": "Certamen 1 Alice"},
    )
    assert route_a.status_code == 200, route_a.text

    sb_a = client.post(f"/api/v1/study/{cid}/B1-P2/storyboard", headers=headers_a)
    assert sb_a.status_code == 200, sb_a.text

    reel_a = client.post(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers_a)
    assert reel_a.status_code == 200, reel_a.text

    # 4. Usuario B no ve progreso, rutas, storyboards ni cinema reels de Usuario A
    tree_b = client.get(f"/api/v1/courses/{cid}/tree", headers=headers_b).json()
    assert all(p["mastery_level"] == 0 for p in tree_b["progress"].values())
    assert all(p["best_score"] == 0.0 for p in tree_b["progress"].values())
    assert client.get(f"/api/v1/courses/{cid}/exam-route", headers=headers_b).status_code == 404
    assert client.get(f"/api/v1/study/{cid}/B1-P2/storyboard", headers=headers_b).status_code == 404
    assert client.get(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers_b).status_code == 404

    # 5. Usuario A modifica historia y preguntas de nodo; Usuario B conserva los originales intactos
    orig_node_b = next(n for n in tree_b["nodes"] if n["id"] == "B1-P2")
    orig_story_b = orig_node_b["story_script"]
    orig_prompts_b = orig_node_b["eval_prompts"]
    regen_a = client.post(f"/api/v1/study/{cid}/B1-P2/regenerate-story", headers=headers_a)
    assert regen_a.status_code == 200
    regen_q_a = client.post(f"/api/v1/study/{cid}/B1-P2/regenerate-questions", headers=headers_a)
    assert regen_q_a.status_code == 200
    tree_b_after_regen = client.get(f"/api/v1/courses/{cid}/tree", headers=headers_b).json()
    node_b_after = next(n for n in tree_b_after_regen["nodes"] if n["id"] == "B1-P2")
    assert node_b_after["story_script"] == orig_story_b
    assert node_b_after["eval_prompts"] == orig_prompts_b

    # 6. Usuario B avanza en B1-P2; Usuario A resetea su propio progreso -> B sigue intacto
    ev_b = client.post(
        f"/api/v1/study/{cid}/B1-P2/evaluate",
        headers=headers_b,
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta de Bob"}], "score": 8.0},
    )
    assert ev_b.status_code == 200
    assert ev_b.json()["progress"]["mastery_level"] == 1

    reset_a = client.post(f"/api/v1/courses/{cid}/reset-progress", headers=headers_a)
    assert reset_a.status_code == 200

    tree_a_reset = client.get(f"/api/v1/courses/{cid}/tree", headers=headers_a).json()
    tree_b_intact = client.get(f"/api/v1/courses/{cid}/tree", headers=headers_b).json()
    assert tree_a_reset["progress"]["B1-P2"]["mastery_level"] == 0
    assert tree_b_intact["progress"]["B1-P2"]["mastery_level"] == 1
    assert tree_b_intact["progress"]["B1-P2"]["best_score"] == 8.0

    with sqlite3.connect(str(db_path())) as raw:
        att_a = raw.execute(
            "SELECT COUNT(*) FROM evaluation_attempts WHERE user_id = ? AND course_id = ?;",
            ("tenant-a", cid),
        ).fetchone()[0]
        att_b = raw.execute(
            "SELECT COUNT(*) FROM evaluation_attempts WHERE user_id = ? AND course_id = ?;",
            ("tenant-b", cid),
        ).fetchone()[0]
        assert att_a == 0
        assert att_b == 1

    # 7. Aislamiento en mallas (careers + bulk-status)
    bulk_a = client.post(
        "/api/v1/careers/cl-pucv-inf-2022/bulk-status",
        headers=headers_a,
        json={"up_to_semester": 2, "status": "passed"},
    )
    assert bulk_a.status_code == 200
    assert bulk_a.json()["changed"] > 0

    career_a = client.get("/api/v1/careers/cl-pucv-inf-2022", headers=headers_a).json()
    career_b = client.get("/api/v1/careers/cl-pucv-inf-2022", headers=headers_b).json()
    assert career_a["courses_passed"] > 0
    assert career_b["courses_passed"] == 0

    # 8. Usuario A borra su ramo -> Usuario B mantiene el suyo completamente intacto
    del_a = client.delete(f"/api/v1/courses/{cid}", headers=headers_a)
    assert del_a.status_code == 200
    assert client.get(f"/api/v1/courses/{cid}/tree", headers=headers_a).status_code == 404
    assert client.get(f"/api/v1/courses/{cid}/tree", headers=headers_b).status_code == 200


# ---------------- Aislamiento de Archivos/Chunks y Chat ----------------


def test_tenant_isolation_chat_and_files_chunks(client: TestClient, cloud_env: None) -> None:
    headers_a = _auth_headers("tenant-a", email="a@example.com", full_name="Alice")
    headers_b = _auth_headers("tenant-b", email="b@example.com", full_name="Bob")

    alice_md = (
        b"# Apuntes Privados de Alice\n"
        b"Token secreto exclusivo: ALICE_QUANTUM_KEY_999 en criptografia post-cuantica.\n"
        b"Los algoritmos de reticulos protegen claves frente a computacion cuantica.\n"
    )
    bob_md = (
        b"# Apuntes Privados de Bob\n"
        b"Token secreto exclusivo: BOB_DISTRIBUTED_LOCK_777 en consenso Raft.\n"
        b"El lider replica entradas de log antes de confirmar escrituras.\n"
    )

    ing_a = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_a,
        data={"course_code": "INF999", "title": "Sistemas Avanzados Alice", "mode": "replace"},
        files=[("files", ("secreto_alice.md", alice_md, "text/markdown"))],
    )
    assert ing_a.status_code == 202, ing_a.text
    job_a_id = ing_a.json()["job_id"]
    job_a = client.get(f"/api/v1/jobs/{job_a_id}", headers=headers_a)
    assert job_a.status_code == 200, job_a.text
    assert job_a.json()["status"] == "completed"
    assert client.get(f"/api/v1/jobs/{job_a_id}", headers=headers_b).status_code == 404
    cid_a = job_a.json()["result"]["course_id"]

    ing_b = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_b,
        data={"course_code": "INF999", "title": "Sistemas Avanzados Bob", "mode": "replace"},
        files=[("files", ("apunte_bob.md", bob_md, "text/markdown"))],
    )
    assert ing_b.status_code == 202, ing_b.text
    job_b_id = ing_b.json()["job_id"]
    job_b = client.get(f"/api/v1/jobs/{job_b_id}", headers=headers_b)
    assert job_b.status_code == 200, job_b.text
    assert job_b.json()["status"] == "completed"
    assert client.get(f"/api/v1/jobs/{job_b_id}", headers=headers_a).status_code == 404
    cid_b = job_b.json()["result"]["course_id"]
    assert cid_a == cid_b == "local-inf999"

    # 1. Listado de archivos 100 % aislado
    files_a = client.get(f"/api/v1/courses/{cid_a}/files", headers=headers_a).json()
    files_b = client.get(f"/api/v1/courses/{cid_b}/files", headers=headers_b).json()
    assert [f["filename"] for f in files_a["files"]] == ["secreto_alice.md"]
    assert [f["filename"] for f in files_b["files"]] == ["apunte_bob.md"]

    # 2. Chat tutor (fallback offline usa ChunkSearchStore): cero fuga de chunks entre usuarios
    chat_a = client.post(
        f"/api/v1/chat/{cid_a}",
        headers=headers_a,
        json={"message": "Explicame ALICE_QUANTUM_KEY_999 por favor"},
    )
    assert chat_a.status_code == 200, chat_a.text
    reply_a = chat_a.json()["assistant_message"]["content"]
    assert "ALICE_QUANTUM_KEY_999" in reply_a
    assert "BOB_DISTRIBUTED_LOCK_777" not in reply_a
    assert "apunte_bob.md" not in reply_a

    # Usuario B intenta buscar el token secreto de Alice -> no debe aparecer jamas
    chat_b = client.post(
        f"/api/v1/chat/{cid_b}",
        headers=headers_b,
        json={"message": "Que dice ALICE_QUANTUM_KEY_999 en los apuntes?"},
    )
    assert chat_b.status_code == 200, chat_b.text
    reply_b = chat_b.json()["assistant_message"]["content"]
    assert "ALICE_QUANTUM_KEY_999" not in reply_b
    assert "secreto_alice.md" not in reply_b
    assert "BOB_DISTRIBUTED_LOCK_777" in reply_b

    # 3. Historial de chat 100 % aislado
    hist_a = client.get(f"/api/v1/chat/{cid_a}", headers=headers_a).json()
    hist_b = client.get(f"/api/v1/chat/{cid_b}", headers=headers_b).json()
    assert len(hist_a) == 2
    assert len(hist_b) == 2
    assert all("BOB_DISTRIBUTED_LOCK_777" not in m["content"] for m in hist_a)
    assert all("secreto_alice.md" not in m["content"] for m in hist_b)

    # 4. Usuario A limpia su chat -> historial de Bob intacto
    del_chat_a = client.delete(f"/api/v1/chat/{cid_a}", headers=headers_a)
    assert del_chat_a.status_code == 200
    assert len(client.get(f"/api/v1/chat/{cid_a}", headers=headers_a).json()) == 0
    assert len(client.get(f"/api/v1/chat/{cid_b}", headers=headers_b).json()) == 2

    # 5. Usuario A no puede borrar el archivo de Usuario B (404)
    cross_del = client.delete(f"/api/v1/courses/{cid_a}/files/apunte_bob.md", headers=headers_a)
    assert cross_del.status_code == 404
    assert [f["filename"] for f in client.get(f"/api/v1/courses/{cid_b}/files", headers=headers_b).json()["files"]] == [
        "apunte_bob.md"
    ]

    # 6. Usuario A borra su propio archivo -> el de Usuario B sigue intacto
    own_del = client.delete(f"/api/v1/courses/{cid_a}/files/secreto_alice.md", headers=headers_a)
    assert own_del.status_code == 200
    assert client.get(f"/api/v1/courses/{cid_a}/files", headers=headers_a).json()["files"] == []
    assert [f["filename"] for f in client.get(f"/api/v1/courses/{cid_b}/files", headers=headers_b).json()["files"]] == [
        "apunte_bob.md"
    ]


# ---------------- Bloqueo de settings/providers y Ollama en Cloud ----------------


def test_cloud_blocks_put_settings_providers_and_ollama(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers_a = _auth_headers("tenant-a", email="a@example.com")
    env_file = dotenv_path()
    assert not env_file.exists()

    # PUT /api/v1/settings/providers responde 403 y nunca escribe ~/.brotal/.env
    res = client.put(
        "/api/v1/settings/providers",
        headers=headers_a,
        json={
            "ai_provider": "ollama",
            "groq_api_key": "gsk_should_never_be_written",
            "ollama_url": "http://127.0.0.1:11434",
        },
    )
    assert res.status_code == 403
    assert not env_file.exists()

    # GET /api/v1/settings/providers nunca reporta Ollama habilitado en Cloud
    monkeypatch.setenv("OLLAMA_URL", "http://internal-ollama:11434")
    get_res = client.get("/api/v1/settings/providers", headers=headers_a)
    assert get_res.status_code == 200
    body = get_res.json()
    assert body["providers"]["ollama"] is False
    assert body["models"]["ollama_url"] == ""

    # PATCH /api/v1/profile tampoco permite activar Ollama en Cloud
    patch_ollama = client.patch(
        "/api/v1/profile",
        headers=headers_a,
        json={"ai_provider": "ollama"},
    )
    assert patch_ollama.status_code == 403


# ---------------- Capa Dual SQLite <-> Postgres y ChunkSearchStore ----------------


def test_translate_sql_placeholders_and_dialect_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    sql = (
        "SELECT id, 'literal ? and 50%' AS txt, \"col?\" FROM courses "
        "WHERE user_id = ? AND title LIKE ? -- comment with ? and %\n"
        "/* block ? % */ AND status = ?;"
    )
    assert translate_sql_placeholders(sql, "sqlite") == sql

    pg_sql = translate_sql_placeholders(sql, "postgres")
    assert "'literal ? and 50%%'" in pg_sql
    assert '"col?"' in pg_sql
    assert "-- comment with ? and %%" in pg_sql
    assert "/* block ? %% */" in pg_sql
    assert "WHERE user_id = %s AND title LIKE %s" in pg_sql
    assert "AND status = %s;" in pg_sql

    # En APP_MODE=local siempre SQLite aunque exista DATABASE_URL
    monkeypatch.setenv("APP_MODE", "local")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/brotal")
    assert resolve_db_dialect() == "sqlite"

    # En APP_MODE=cloud + postgresql:// resuelve postgres
    monkeypatch.setenv("APP_MODE", "cloud")
    assert resolve_db_dialect() == "postgres"


class _FakePgCursor:
    def __init__(self, executed: list[tuple[str, Any]], rows: list[Any], description: Any = None) -> None:
        self._executed = executed
        self._rows = list(rows)
        self.description = description
        self.rowcount = len(rows)

    def execute(self, sql: str, params: Any = None) -> None:
        self._executed.append((sql, params))

    def executemany(self, sql: str, seq_params: Any) -> None:
        self._executed.append((sql, list(seq_params)))

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def close(self) -> None:
        pass


class _FakePgPool:
    def __init__(self) -> None:
        self.returned: list[Any] = []

    def putconn(self, conn: Any) -> None:
        self.returned.append(conn)


class _FakePgRawConn:
    def __init__(self, rows: list[Any], description: Any = None) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._rows = rows
        self._description = description
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(self.executed, self._rows, self._description)

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = True


def test_db_connection_postgres_adapter_dict_rows_datetime_and_pool() -> None:
    dt_utc = datetime(2026, 12, 26, 18, 30, 0, tzinfo=UTC)
    raw = _FakePgRawConn(
        rows=[{"id": "c1", "created_at": dt_utc, "exam_date": date(2027, 1, 15)}],
    )
    pool = _FakePgPool()

    with DbConnection(raw, "postgres", pool=pool) as conn:
        row = conn.execute("SELECT id, created_at, exam_date FROM courses WHERE user_id = ?;", ("u1",)).fetchone()
        assert isinstance(row, DbRow)
        assert row["id"] == "c1"
        assert row[0] == "c1"
        assert row["created_at"] == "2026-12-26T18:30:00Z"
        assert row["exam_date"] == "2027-01-15"

    assert raw.executed[0] == ("SELECT id, created_at, exam_date FROM courses WHERE user_id = %s;", ("u1",))
    assert raw.committed == 1
    assert raw.rolled_back == 0
    assert raw.closed is False
    assert pool.returned == [raw]

    # Tuple row + rollback ante excepcion
    raw_err = _FakePgRawConn(rows=[("u2", 42)], description=[("user_id",), ("cnt",)])
    with pytest.raises(RuntimeError), DbConnection(raw_err, "postgres") as conn_err:
        r2 = conn_err.execute("SELECT user_id, cnt FROM t WHERE user_id = ?;", ("u2",)).fetchone()
        assert r2 is not None and r2["user_id"] == "u2" and r2["cnt"] == 42
        raise RuntimeError("boom")
    assert raw_err.rolled_back == 1
    assert raw_err.closed is True


def test_chunk_store_postgres_backend_uses_tsvector_and_schema_postgres_is_complete() -> None:
    raw = _FakePgRawConn(
        rows=[{"source_file": "guia.pdf", "section_title": "Cap 1", "content": "Texto en espanol"}],
    )
    conn = DbConnection(raw, "postgres")
    store = ChunkSearchStore(conn)
    assert store.dialect == "postgres"

    results = store.search(
        user_id="user-pg-1",
        course_keys=["cl-pucv-inf2324-ccna1", "INF2324"],
        query="protocolo enrutamiento",
        limit=3,
    )
    assert len(results) == 1
    assert results[0].source_file == "guia.pdf"

    sql_sent, params_sent = raw.executed[0]
    assert "FROM course_chunks" in sql_sent
    assert "user_id = %s" in sql_sent
    assert "tsv @@ plainto_tsquery('spanish', %s)" in sql_sent
    assert "ts_rank(tsv, plainto_tsquery('spanish', %s))" in sql_sent
    assert params_sent[0] == "user-pg-1"

    # Validar schema_postgres.sql contiene las 12 tablas multiusuario + tsvector GIN
    pg_ddl = SCHEMA_POSTGRES_PATH.read_text(encoding="utf-8")
    for table in (
        "users",
        "user_profile",
        "installed_careers",
        "courses",
        "course_nodes",
        "node_progress",
        "evaluation_attempts",
        "chat_messages",
        "course_chunks",
        "exam_routes",
        "node_storyboards",
        "node_cinema_reels",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in pg_ddl
    assert "to_tsvector" in pg_ddl
    assert "USING GIN (tsv)" in pg_ddl


# ---------------- Migracion Idempotente No Destructiva desde SQLite Legacy ----------------


def test_idempotent_non_destructive_migration_from_legacy_sqlite_db(
    isolated_brotal_home: Path,
) -> None:
    db_file = db_path()
    if db_file.exists():
        db_file.unlink()

    # Construir una DB SQLite v1.6.1 legacy completa SIN columna user_id y con CHECK (id = 1)
    legacy_ddl = """
    PRAGMA foreign_keys = ON;
    CREATE TABLE user_profile (
      id                INTEGER PRIMARY KEY CHECK (id = 1),
      display_name      TEXT NOT NULL DEFAULT 'Estudiante',
      career_id         TEXT,
      curriculum_mode   TEXT NOT NULL DEFAULT 'realistic',
      cooldown_mode     TEXT NOT NULL DEFAULT 'semester',
      theme             TEXT NOT NULL DEFAULT 'dark',
      ai_provider       TEXT NOT NULL DEFAULT 'auto',
      created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE installed_careers (
      id                TEXT PRIMARY KEY,
      manifest_json     TEXT NOT NULL,
      installed_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE courses (
      id                TEXT PRIMARY KEY,
      career_id         TEXT,
      course_code       TEXT,
      title             TEXT NOT NULL,
      engine_type       TEXT NOT NULL DEFAULT 'concept_tree',
      status            TEXT NOT NULL DEFAULT 'pending',
      source_type       TEXT NOT NULL DEFAULT 'local',
      pack_version      TEXT,
      created_year      INTEGER,
      updated_year      INTEGER,
      pack_metadata_json TEXT,
      updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE course_nodes (
      id                TEXT NOT NULL,
      course_id         TEXT NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
      parent_ids_json   TEXT NOT NULL DEFAULT '[]',
      branch            TEXT NOT NULL DEFAULT 'theory',
      block_label       TEXT,
      title             TEXT NOT NULL,
      summary           TEXT,
      story_script      TEXT,
      eval_prompts_json TEXT NOT NULL DEFAULT '[]',
      storyboard_json   TEXT,
      PRIMARY KEY (course_id, id)
    );
    CREATE TABLE node_progress (
      course_id         TEXT NOT NULL,
      node_id           TEXT NOT NULL,
      mastery_level     INTEGER NOT NULL DEFAULT 0,
      next_review_at    TEXT,
      training_reps     INTEGER NOT NULL DEFAULT 0,
      best_score        REAL NOT NULL DEFAULT 0,
      last_score        REAL,
      last_practiced_at TEXT,
      PRIMARY KEY (course_id, node_id),
      FOREIGN KEY (course_id, node_id) REFERENCES course_nodes(course_id, id) ON DELETE CASCADE
    );
    CREATE TABLE evaluation_attempts (
      id                INTEGER PRIMARY KEY AUTOINCREMENT,
      course_id         TEXT NOT NULL,
      node_id           TEXT NOT NULL,
      answers_json      TEXT NOT NULL,
      score             REAL NOT NULL,
      passed            INTEGER NOT NULL,
      counted_mastery   INTEGER NOT NULL,
      feedback_json     TEXT NOT NULL,
      created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE chat_messages (
      id                INTEGER PRIMARY KEY AUTOINCREMENT,
      course_id         TEXT NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
      node_id           TEXT,
      role              TEXT NOT NULL,
      content           TEXT NOT NULL,
      created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE VIRTUAL TABLE local_chunks_fts USING fts5(
      course_id UNINDEXED,
      source_file,
      section_title,
      content
    );
    CREATE TABLE exam_routes (
      course_id         TEXT PRIMARY KEY REFERENCES courses(id) ON DELETE CASCADE,
      exam_date         TEXT NOT NULL,
      hours_per_day     REAL NOT NULL DEFAULT 3.0,
      goal              TEXT NOT NULL DEFAULT '',
      exam_topics       TEXT NOT NULL DEFAULT '',
      route_json        TEXT NOT NULL,
      provider          TEXT NOT NULL DEFAULT 'local_fallback',
      updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE node_storyboards (
      course_id         TEXT NOT NULL,
      node_id           TEXT NOT NULL,
      variant           TEXT NOT NULL,
      storyboard_json   TEXT NOT NULL,
      provider          TEXT NOT NULL DEFAULT 'local_fallback',
      updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (course_id, node_id),
      FOREIGN KEY (course_id, node_id) REFERENCES course_nodes(course_id, id) ON DELETE CASCADE
    );
    CREATE TABLE node_cinema_reels (
      course_id         TEXT NOT NULL,
      node_id           TEXT NOT NULL,
      reel_json         TEXT NOT NULL,
      provider          TEXT NOT NULL DEFAULT 'local_fallback',
      updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (course_id, node_id),
      FOREIGN KEY (course_id, node_id) REFERENCES course_nodes(course_id, id) ON DELETE CASCADE
    );
    """

    with sqlite3.connect(str(db_file)) as raw:
        raw.executescript(legacy_ddl)
        raw.execute(
            "INSERT INTO user_profile (id, display_name, theme) VALUES (1, 'Veterano Local', 'light');"
        )
        raw.execute(
            "INSERT INTO installed_careers (id, manifest_json) VALUES ('cl-pucv-inf-2022', '{}');"
        )
        raw.execute(
            "INSERT INTO courses (id, course_code, title, status, source_type) "
            "VALUES ('cl-pucv-inf2324-ccna1', 'INF2324', 'Redes Legacy', 'active', 'pack');"
        )
        raw.execute(
            "INSERT INTO course_nodes (id, course_id, title) VALUES ('N2', 'cl-pucv-inf2324-ccna1', 'Primero');"
        )
        raw.execute(
            "INSERT INTO course_nodes (id, course_id, title) VALUES ('N1', 'cl-pucv-inf2324-ccna1', 'Segundo');"
        )
        raw.execute(
            "INSERT INTO node_progress (course_id, node_id, mastery_level, best_score) "
            "VALUES ('cl-pucv-inf2324-ccna1', 'N2', 2, 9.1);"
        )
        raw.execute(
            "INSERT INTO evaluation_attempts (course_id, node_id, answers_json, score, passed, counted_mastery, feedback_json) "
            "VALUES ('cl-pucv-inf2324-ccna1', 'N2', '[]', 9.1, 1, 1, '[]');"
        )
        raw.execute(
            "INSERT INTO chat_messages (course_id, node_id, role, content) "
            "VALUES ('cl-pucv-inf2324-ccna1', 'N2', 'user', 'Hola legado');"
        )
        raw.execute(
            "INSERT INTO local_chunks_fts (course_id, source_file, section_title, content) "
            "VALUES ('cl-pucv-inf2324-ccna1', 'legacy.pdf', 'S1', 'Enrutamiento dinamico OSPF legacy');"
        )
        raw.execute(
            "INSERT INTO exam_routes (course_id, exam_date, route_json) "
            "VALUES ('cl-pucv-inf2324-ccna1', '2026-12-30', '{}');"
        )
        raw.execute(
            "INSERT INTO node_storyboards (course_id, node_id, variant, storyboard_json) "
            "VALUES ('cl-pucv-inf2324-ccna1', 'N2', 'execution_trace', '{}');"
        )
        raw.execute(
            "INSERT INTO node_cinema_reels (course_id, node_id, reel_json) "
            "VALUES ('cl-pucv-inf2324-ccna1', 'N2', '{}');"
        )
        raw.commit()

    # Ejecutar init_db() dos veces: migracion 100 % idempotente y sin perdida de datos
    init_db()
    init_db()

    with sqlite3.connect(str(db_file)) as raw:
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON;")
        assert raw.execute("PRAGMA foreign_key_check;").fetchall() == []

        prof = raw.execute("SELECT * FROM user_profile WHERE user_id = 'local';").fetchone()
        assert prof is not None
        assert prof["display_name"] == "Veterano Local"
        assert prof["theme"] == "light"
        assert prof["explanation_style"] == "narrative"

        nodes = raw.execute(
            "SELECT id, position FROM course_nodes WHERE user_id = 'local' ORDER BY position ASC;"
        ).fetchall()
        assert [(r["id"], r["position"]) for r in nodes] == [("N2", 0), ("N1", 1)]

        prog = raw.execute(
            "SELECT user_id, mastery_level, best_score, consecutive_fails FROM node_progress WHERE course_id = 'cl-pucv-inf2324-ccna1';"
        ).fetchone()
        assert prog["user_id"] == "local"
        assert prog["mastery_level"] == 2
        assert prog["best_score"] == 9.1
        assert prog["consecutive_fails"] == 0

        assert (
            raw.execute("SELECT user_id FROM evaluation_attempts;").fetchone()["user_id"]
            == "local"
        )
        assert raw.execute("SELECT user_id, content FROM chat_messages;").fetchone()["content"] == "Hola legado"
        assert raw.execute("SELECT user_id FROM exam_routes;").fetchone()["user_id"] == "local"
        assert raw.execute("SELECT user_id FROM node_storyboards;").fetchone()["user_id"] == "local"
        assert raw.execute("SELECT user_id FROM node_cinema_reels;").fetchone()["user_id"] == "local"

        # Chunks migrados son buscables por user_id='local' y NO visibles para otro usuario
        conn_wrap = DbConnection(raw, "sqlite")
        store = ChunkSearchStore(conn_wrap)
        hits_local = store.search(
            user_id="local",
            course_keys=["cl-pucv-inf2324-ccna1"],
            query="OSPF",
        )
        hits_other = store.search(
            user_id="other-user",
            course_keys=["cl-pucv-inf2324-ccna1"],
            query="OSPF",
        )
        assert len(hits_local) == 1
        assert "legacy.pdf" == hits_local[0].source_file
        assert hits_other == []

        # Ahora un segundo usuario puede instalar el mismo course_id en la DB migrada sin colision
        demo_pack = json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))
        install_pack(conn_wrap, demo_pack, user_id="cloud-user-2")
        cnt = raw.execute(
            "SELECT COUNT(*) FROM courses WHERE id = 'cl-pucv-inf2324-ccna1';"
        ).fetchone()[0]
        assert cnt == 2
