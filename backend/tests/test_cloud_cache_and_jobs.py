"""Tests obligatorios de Fase 3: catalogo compartido de packs, deduplicacion content_hash, limites de subida, ingest_jobs async y cache TTS R2 vs disco local."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import sqlite3
import sys
import time
import types
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.cloud.cache import (
    INGEST_PIPELINE_VERSION,
    compute_ingest_cache_key,
    create_ingest_job,
    get_ai_artifact_cache,
    get_catalog_artifact,
    get_ingest_job,
    put_ai_artifact_cache,
    put_catalog_artifact,
    update_ingest_job,
    upsert_catalog_pack,
)
from app.cloud.quota import get_weekly_quota_usage, set_clock_for_tests
from app.cloud.storage import (
    CloudTempMediaCache,
    LocalDiskMediaCache,
    R2MediaCache,
    clear_r2_client_cache,
    compute_cloud_tts_hash,
    get_media_cache,
)
from app.config import db_path, fixtures_dir, tts_cache_dir
from app.db.adapter import DbConnection
from app.db.database import SCHEMA_PATH, SCHEMA_POSTGRES_PATH, init_db
from app.routers import courses as courses_router
from app.routers import study as study_router
from app.services import ai_router, tts

_TEST_JWT_SECRET = "brotal-cloud-phase3-cache-r2-jobs-secret-256bits"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_jwt(payload: dict[str, Any], secret: str = _TEST_JWT_SECRET) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def _auth_headers(user_id: str, *, email: str | None = None) -> dict[str, str]:
    payload: dict[str, Any] = {
        "sub": user_id,
        "aud": "authenticated",
        "exp": int(time.time()) + 3600,
    }
    if email is not None:
        payload["email"] = email
    return {"Authorization": f"Bearer {_make_jwt(payload)}"}


def _load_demo_pack() -> dict[str, Any]:
    return json.loads((fixtures_dir() / "demo_pack.json").read_text(encoding="utf-8"))


def _set_user_plan(user_id: str, plan: str, plan_expires_at: str | None = None) -> None:
    with sqlite3.connect(str(db_path())) as raw:
        raw.execute(
            "UPDATE users SET plan = ?, plan_expires_at = ? WHERE id = ?;",
            (plan, plan_expires_at, user_id),
        )
        raw.commit()


def _make_llm_http_mock(
    content_obj: dict[str, Any] | str,
    *,
    counter: dict[str, int] | None = None,
    model: str = "llama-3.3-70b-versatile",
    prompt_tokens: int = 600,
    completion_tokens: int = 300,
) -> Any:
    text = content_obj if isinstance(content_obj, str) else json.dumps(content_obj, ensure_ascii=False)

    def _fake_post(url: str, *args: Any, **kwargs: Any) -> httpx.Response:
        if counter is not None:
            counter["calls"] = counter.get("calls", 0) + 1
        req = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=req,
            json={
                "model": model,
                "choices": [{"message": {"content": text}}],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )

    return _fake_post


def _sample_ai_tree_payload(prefix: str = "N") -> dict[str, Any]:
    nodes = []
    for i in range(1, 7):
        branch = "theory" if i <= 4 else "practice"
        parent_ids = [] if i == 1 else ([f"{prefix}{i - 1}"] if branch == "theory" else [f"{prefix}1", f"{prefix}2"])
        nodes.append(
            {
                "id": f"{prefix}{i}",
                "parent_ids": parent_ids,
                "branch": branch,
                "block": "Bloque 1" if i <= 3 else "Bloque 2",
                "title": f"Concepto Clave {i} de Redes Distribuidas",
                "summary": f"Resumen estructurado del concepto {i}.",
                "story_script": (
                    f"Imagina que el modulo {i} coordina paquetes y replicacion de estado en el cluster. "
                    f"Cada nodo valida su reloj logico antes de confirmar una escritura."
                ),
                "eval_prompts": [
                    {
                        "id": f"q{i}",
                        "question": f"Explica el rol del concepto clave {i} en el cluster.",
                        "rubric_points": [
                            "Menciona coordinacion de estado",
                            "Explica validacion antes de confirmar",
                        ],
                        "challenge_type": "concept",
                    }
                ],
            }
        )
    return {"world_metaphor": "Estacion Orbital de Redes", "nodes": nodes}


def _make_pdf_bytes(num_pages: int, *, text_per_page: str = "Apunte universitario de redes.") -> bytes:
    """Genera un PDF valido en memoria con exactamente `num_pages` paginas (con texto extraible en pagina 1)."""
    from pypdf import PdfWriter  # type: ignore[import-untyped]
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject  # type: ignore[import-untyped]

    writer = PdfWriter()
    safe_text = text_per_page.replace("(", "[").replace(")", "]")
    for idx in range(num_pages):
        page = writer.add_blank_page(width=612, height=792)
        if idx == 0:
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            font_ref = writer._add_object(font)
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
            )
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 72 720 Td ({safe_text}) Tj ET".encode("latin-1"))
            page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_fake_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class FakeS3Client:
    """Mock S3/R2 en memoria que replica put_object, get_object, head_object y delete_object."""

    def __init__(self, *, init_kwargs: dict[str, Any] | None = None) -> None:
        self.init_kwargs = init_kwargs or {}
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_calls: list[tuple[str, str, str]] = []
        self.get_calls: list[tuple[str, str]] = []
        self.head_calls: list[tuple[str, str]] = []

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str = "application/octet-stream",
        CacheControl: str = "",
    ) -> dict[str, Any]:
        self.put_calls.append((Bucket, Key, ContentType))
        self.objects[(Bucket, Key)] = {
            "Body": bytes(Body),
            "ContentType": ContentType,
            "CacheControl": CacheControl,
        }
        return {"ETag": "fake-etag"}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.get_calls.append((Bucket, Key))
        entry = self.objects.get((Bucket, Key))
        if entry is None:
            err = Exception("NoSuchKey")
            err.response = {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}  # type: ignore[attr-defined]
            raise err
        return {"Body": io.BytesIO(entry["Body"]), "ContentType": entry["ContentType"]}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.head_calls.append((Bucket, Key))
        if (Bucket, Key) not in self.objects:
            err = Exception("404 Not Found")
            err.response = {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}  # type: ignore[attr-defined]
            raise err
        return {"ContentLength": len(self.objects[(Bucket, Key)]["Body"])}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.objects.pop((Bucket, Key), None)
        return {}


@pytest.fixture()
def cloud_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("APP_MODE", "cloud")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", _TEST_JWT_SECRET)
    monkeypatch.delenv("SUPABASE_JWKS_URL", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("R2_ENDPOINT", raising=False)
    monkeypatch.delenv("R2_BUCKET", raising=False)
    monkeypatch.delenv("R2_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("R2_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("R2_PUBLIC_URL", raising=False)
    monkeypatch.setenv("CLOUD_TTS_FALLBACK_DIR", str(tmp_path / "cloud_tts_tmp"))
    monkeypatch.delenv("CLOUD_FREE_WEEKLY_UNITS", raising=False)
    monkeypatch.delenv("CLOUD_PLUS_WEEKLY_UNITS", raising=False)
    monkeypatch.delenv("CLOUD_DAILY_BUDGET_USD", raising=False)
    clear_r2_client_cache()
    set_clock_for_tests(lambda: datetime(2026, 12, 23, 15, 0, tzinfo=UTC))
    yield
    set_clock_for_tests(None)
    clear_r2_client_cache()


# ---------------- 1. Esquema dual SQLite/PostgreSQL, migraciones idempotentes y cero INSERT OR ----------------


def test_phase3_tables_present_in_both_schemas_idempotent_migrations_and_zero_insert_or(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_tables = {
        "catalog_courses",
        "catalog_nodes",
        "catalog_artifacts",
        "ai_artifact_cache",
        "ingest_jobs",
    }
    sqlite_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    pg_sql = SCHEMA_POSTGRES_PATH.read_text(encoding="utf-8")

    for tbl in expected_tables:
        assert f"CREATE TABLE IF NOT EXISTS {tbl}" in sqlite_sql
        assert f"CREATE TABLE IF NOT EXISTS {tbl}" in pg_sql

    # Cero INSERT OR en sentencias SQL (excluyendo comentarios/docstrings) en todos los modulos Fase 3 y DB
    repo_app = Path(__file__).parents[1] / "app"
    checked_files = [
        repo_app / "cloud" / "cache.py",
        repo_app / "cloud" / "storage.py",
        repo_app / "cloud" / "quota.py",
        repo_app / "routers" / "jobs.py",
        repo_app / "routers" / "courses.py",
        repo_app / "routers" / "study.py",
        repo_app / "services" / "ingest.py",
        repo_app / "db" / "database.py",
    ]
    insert_or_sql_re = re.compile(r"\bINSERT\s+OR\s+(?:IGNORE|REPLACE|ABORT|ROLLBACK|FAIL)\b", re.IGNORECASE)
    for fpath in checked_files:
        for line_no, line in enumerate(fpath.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert not insert_or_sql_re.search(line), f"Found SQL INSERT OR in {fpath}:{line_no}: {line}"

    # Migracion idempotente sobre tablas parciales pre-existentes en SQLite
    legacy_home = tmp_path / "legacy_p3_home"
    legacy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BROTAL_HOME", str(legacy_home))
    with sqlite3.connect(str(legacy_home / "brotal.db")) as raw:
        raw.executescript(
            """
            CREATE TABLE catalog_courses (id TEXT PRIMARY KEY, course_code TEXT NOT NULL, title TEXT NOT NULL);
            CREATE TABLE ai_artifact_cache (cache_key TEXT PRIMARY KEY, payload_json TEXT NOT NULL);
            CREATE TABLE ingest_jobs (id TEXT PRIMARY KEY);
            INSERT INTO ai_artifact_cache (cache_key, payload_json) VALUES ('k-legacy', '{"nodes":[]}');
            """
        )
        raw.commit()

    init_db()
    init_db()  # segunda ejecucion debe ser 100 % idempotente

    with sqlite3.connect(str(legacy_home / "brotal.db")) as raw:
        raw.row_factory = sqlite3.Row
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
        assert expected_tables <= tables
        ai_cols = {r["name"] for r in raw.execute("PRAGMA table_info(ai_artifact_cache);").fetchall()}
        assert {"cache_key", "artifact_type", "payload_json", "model", "hit_count", "created_at"} <= ai_cols
        job_cols = {r["name"] for r in raw.execute("PRAGMA table_info(ingest_jobs);").fetchall()}
        assert {
            "id",
            "user_id",
            "course_id",
            "status",
            "progress_pct",
            "stage_label",
            "result_json",
            "error_message",
            "created_at",
            "updated_at",
        } <= job_cols
        preserved = raw.execute("SELECT payload_json FROM ai_artifact_cache WHERE cache_key = 'k-legacy';").fetchone()
        assert preserved is not None and preserved["payload_json"] == '{"nodes":[]}'


def test_phase3_sql_helpers_are_postgres_compatible() -> None:
    executed_sql: list[tuple[str, tuple[Any, ...]]] = []

    class FakePgCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []
            self.description = None
            self.rowcount = 1

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            executed_sql.append((sql, params))
            if "SELECT 1 AS ok FROM catalog_nodes" in sql:
                self._rows = [{"ok": 1}]
            elif "FROM catalog_artifacts" in sql:
                self._rows = [
                    {
                        "course_id": "c1",
                        "node_id": "n1",
                        "artifact_type": "storyboard",
                        "variant": "execution_trace",
                        "payload_json": '{"variant":"execution_trace","title":"Demo"}',
                        "provider": "groq",
                        "model": "llama-3.3-70b-versatile",
                        "hit_count": 2,
                        "updated_at": "2026-12-23T15:00:00Z",
                    }
                ]
            elif "FROM ai_artifact_cache" in sql:
                self._rows = [
                    {
                        "cache_key": "abc",
                        "artifact_type": "ingest_tree",
                        "payload_json": '{"nodes":[]}',
                        "model": "llama-3.3-70b-versatile",
                        "hit_count": 1,
                        "created_at": "2026-12-23T15:00:00Z",
                    }
                ]
            elif "FROM ingest_jobs" in sql:
                self._rows = [
                    {
                        "id": "job-1",
                        "user_id": "u1",
                        "course_id": "local-inf101",
                        "status": "completed",
                        "progress_pct": 100,
                        "stage_label": "Ingesta completada",
                        "result_json": '{"course_id":"local-inf101"}',
                        "error_message": None,
                        "created_at": "2026-12-23T15:00:00Z",
                        "updated_at": "2026-12-23T15:00:01Z",
                    }
                ]
            else:
                self._rows = []

        def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class FakePgRawConn:
        def cursor(self) -> FakePgCursor:
            return FakePgCursor()

        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    pg_conn = DbConnection(FakePgRawConn(), "postgres")
    upsert_catalog_pack(pg_conn, _load_demo_pack())
    assert put_catalog_artifact(
        pg_conn,
        course_id="c1",
        node_id="n1",
        artifact_type="storyboard",
        payload={"title": "Demo"},
        variant="execution_trace",
        provider="groq",
        model="llama-3.3-70b-versatile",
    )
    assert get_catalog_artifact(pg_conn, "c1", "n1", "storyboard") is not None
    put_ai_artifact_cache(pg_conn, cache_key="abc", artifact_type="ingest_tree", payload={"nodes": []}, model="m1")
    assert get_ai_artifact_cache(pg_conn, "abc", artifact_type="ingest_tree") is not None
    job = create_ingest_job(pg_conn, user_id="u1", course_id="local-inf101", job_id="job-1")
    assert job.status == "queued"
    update_ingest_job(pg_conn, "job-1", status="completed", progress_pct=100, result={"course_id": "local-inf101"})
    fetched = get_ingest_job(pg_conn, "job-1", user_id="u1")
    assert fetched is not None and fetched.status == "completed"

    for sql, params in executed_sql:
        assert "INSERT OR" not in sql.upper()
        if params:
            assert "?" not in sql
            assert "%s" in sql


# ---------------- 2. Catalogo compartido de Course Packs (0 u cuota + progreso privado) ----------------


def test_shared_pack_catalog_install_and_artifacts_zero_quota_cache_hit(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "test_phase3_catalog_key")
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "20")

    async def _fake_cinema_audios(_course_id: str, narrations: list[str]) -> list[None]:
        return [None for _ in narrations]

    monkeypatch.setattr(study_router, "synthesize_cinema_act_audios", _fake_cinema_audios)

    headers_a = _auth_headers("cat-user-a", email="a@uni.cl")
    headers_b = _auth_headers("cat-user-b", email="b@uni.cl")
    headers_c = _auth_headers("cat-user-c", email="c@uni.cl")
    demo_pack = _load_demo_pack()
    cid = demo_pack["id"]

    # 1) Usuario A instala el pack -> entra a catalog_courses + catalog_nodes (0 cuota)
    r_a = client.post("/api/v1/courses/install-pack", headers=headers_a, json=demo_pack)
    assert r_a.status_code == 200, r_a.text
    assert r_a.json()["cache_hit"] is False
    assert get_weekly_quota_usage("cat-user-a", "2026-12-21") == 0

    # Usuario A avanza progreso privado
    ev_a = client.post(
        f"/api/v1/study/{cid}/B1-P2/evaluate",
        headers=headers_a,
        json={"answers": [{"prompt_id": "q1", "text": "Respuesta de A"}], "score": 9.2},
    )
    assert ev_a.status_code == 200
    assert ev_a.json()["progress"]["mastery_level"] == 1

    # 2) Usuario B instala el mismo pack (por pack_id desde el catalogo compartido) -> cache_hit=True, 0 cuota
    r_b = client.post("/api/v1/courses/install-pack", headers=headers_b, json={"pack_id": cid})
    assert r_b.status_code == 200, r_b.text
    assert r_b.json()["cache_hit"] is True
    assert get_weekly_quota_usage("cat-user-b", "2026-12-21") == 0

    # Progreso y evaluation_attempts de B estan 100 % separados de A
    tree_b = client.get(f"/api/v1/courses/{cid}/tree", headers=headers_b).json()
    assert all(p["mastery_level"] == 0 for p in tree_b["progress"].values())

    # 3) Usuario A genera storyboard con LLM -> cobra 5 u y publica en catalog_artifacts
    sb_calls = {"calls": 0}
    sb_payload = {
        "variant": "execution_trace",
        "title": "Traza TCP Compartida",
        "language": "python",
        "source_code": (
            "def handshake():\n"
            "    state = 'SYN_SENT'\n"
            "    ack = True\n"
            "    state = 'ESTABLISHED'\n"
            "    return state\n"
        ),
        "fixed_code": None,
        "subgoals": [
            {"id": "sg1", "label": "Enviar SYN"},
            {"id": "sg2", "label": "Confirmar ACK"},
        ],
        "steps": [
            {
                "index": 0,
                "subgoal_id": "sg1",
                "active_lines": [1, 2],
                "caption": "Cliente envia paquete SYN inicial",
                "sentence_index": 0,
                "checkpoint": {"enabled": False},
                "state": {
                    "frames": [{"name": "handshake", "active": True, "vars": [{"name": "state", "value": "SYN_SENT", "type": "str", "changed": True}]}],
                    "heap": [],
                    "stdout": [],
                    "delta": "state = SYN_SENT",
                },
            },
            {
                "index": 1,
                "subgoal_id": "sg2",
                "active_lines": [3, 4],
                "caption": "Servidor responde y sesion queda establecida",
                "sentence_index": 1,
                "checkpoint": {"enabled": False},
                "state": {
                    "frames": [{"name": "handshake", "active": True, "vars": [{"name": "state", "value": "ESTABLISHED", "type": "str", "changed": True}]}],
                    "heap": [],
                    "stdout": ["ESTABLISHED"],
                    "delta": "state = ESTABLISHED",
                },
            },
            {
                "index": 2,
                "subgoal_id": "sg2",
                "active_lines": [4],
                "caption": "Actualiza estado interno a ESTABLISHED",
                "sentence_index": 2,
                "checkpoint": {"enabled": False},
                "state": {
                    "frames": [{"name": "handshake", "active": True, "vars": [{"name": "state", "value": "ESTABLISHED", "type": "str", "changed": True}]}],
                    "heap": [],
                    "stdout": ["ESTABLISHED"],
                    "delta": "state = ESTABLISHED",
                },
            },
            {
                "index": 3,
                "subgoal_id": "sg2",
                "active_lines": [5],
                "caption": "Retorna estado final establecido",
                "sentence_index": 3,
                "checkpoint": {"enabled": False},
                "state": {
                    "frames": [{"name": "handshake", "active": True, "vars": [{"name": "state", "value": "ESTABLISHED", "type": "str", "changed": False}]}],
                    "heap": [],
                    "stdout": ["ESTABLISHED"],
                    "delta": "return ESTABLISHED",
                },
            },
        ],
    }
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock(sb_payload, counter=sb_calls))
    sb_a = client.post(f"/api/v1/study/{cid}/B1-P2/storyboard", headers=headers_a)
    assert sb_a.status_code == 200, sb_a.text
    assert sb_a.json()["provider"] == "groq"
    assert sb_calls["calls"] == 1
    assert get_weekly_quota_usage("cat-user-a", "2026-12-21") == 5

    # Usuario B pide el mismo storyboard -> hit en catalog_artifacts (0 llamadas LLM, 0 u cuota)
    assert client.get(f"/api/v1/study/{cid}/B1-P2/storyboard", headers=headers_b).status_code == 404
    sb_b = client.post(f"/api/v1/study/{cid}/B1-P2/storyboard", headers=headers_b)
    assert sb_b.status_code == 200, sb_b.text
    assert sb_b.json()["title"] == "Traza TCP Compartida"
    assert sb_b.json()["steps"] == sb_a.json()["steps"]
    assert sb_calls["calls"] == 1  # cero llamadas LLM adicionales
    assert get_weekly_quota_usage("cat-user-b", "2026-12-21") == 0

    # 4) Usuario A genera cinema-reel con LLM -> cobra 8 u (acumulado 13 u) y publica en catalog_artifacts
    reel_calls = {"calls": 0}
    reel_payload = {
        "title": "TCP en 5 actos compartidos",
        "acts": [
            {
                "index": i,
                "kind": ["hook", "problem", "mechanism", "example", "takeaway"][i],
                "kicker": f"Acto {i + 1}",
                "headline": f"Titulo acto {i + 1}",
                "accent_words": ["TCP"],
                "narration_es": f"Narracion compartida del acto {i + 1} sobre el protocolo TCP.",
                "visual_type": "concept_flow",
                "nodes": [{"id": "n1", "label": "TCP", "detail": "Conexion"}],
                "duration_sec": 6.0,
            }
            for i in range(5)
        ],
    }
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock(reel_payload, counter=reel_calls))
    reel_a = client.post(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers_a)
    assert reel_a.status_code == 200, reel_a.text
    assert reel_a.json()["provider"] == "groq"
    assert reel_calls["calls"] == 1
    assert get_weekly_quota_usage("cat-user-a", "2026-12-21") == 13

    # Usuario B pide el mismo cinema-reel -> hit en catalog_artifacts (0 llamadas LLM, 0 u cuota)
    reel_b = client.post(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers_b)
    assert reel_b.status_code == 200, reel_b.text
    assert reel_b.json()["title"] == reel_a.json()["title"]
    assert len(reel_b.json()["acts"]) == len(reel_a.json()["acts"]) == 5
    assert reel_calls["calls"] == 1
    assert get_weekly_quota_usage("cat-user-b", "2026-12-21") == 0

    # 5) Usuario C con 0% de cuota restante instala el pack y abre SSE storyboard/cinema-reel -> 0 u, 0 LLM
    assert client.post("/api/v1/courses/install-pack", headers=headers_c, json=demo_pack).status_code == 200
    with sqlite3.connect(str(db_path())) as raw:
        raw.execute(
            """
            INSERT INTO weekly_quota (user_id, week_start_date, units_used, units_limit, microusd_used, microusd_cap)
            VALUES ('cat-user-c', '2026-12-21', 20, 20, 0, 100000)
            ON CONFLICT(user_id, week_start_date) DO UPDATE SET units_used = 20, units_limit = 20;
            """
        )
        raw.commit()

    sse_sb = client.get(f"/api/v1/study/{cid}/B1-P2/storyboard/stream", headers=headers_c)
    assert sse_sb.status_code == 200
    assert sb_a.json()["title"] in sse_sb.text
    assert sb_calls["calls"] == 1

    sse_reel = client.get(f"/api/v1/study/{cid}/B1-P2/cinema-reel/stream", headers=headers_c)
    assert sse_reel.status_code == 200
    assert reel_a.json()["title"] in sse_reel.text
    assert reel_calls["calls"] == 1

    # 6) Auditar usage_events de Usuario B: cache_hit=1 y quota_units=0 en install_pack, storyboard y cinema_reel
    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        b_events = raw.execute(
            "SELECT action, provider, quota_units, cache_hit, cost_microusd FROM usage_events "
            "WHERE user_id = 'cat-user-b' ORDER BY id ASC;"
        ).fetchall()
        by_action = {r["action"]: r for r in b_events}
        assert {"install_pack", "storyboard", "cinema_reel"} <= set(by_action.keys())
        for act in ("install_pack", "storyboard", "cinema_reel"):
            assert by_action[act]["cache_hit"] == 1
            assert by_action[act]["quota_units"] == 0
            assert by_action[act]["cost_microusd"] == 0
            assert by_action[act]["provider"] == "catalog_cache"

    # 7) Si Usuario A personaliza su story_script, su storyboard nuevo NO sobreescribe catalog_artifacts
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "50")
    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock("Historia personalizada exclusiva de Alice sobre paquetes TCP."),
    )
    assert client.post(f"/api/v1/study/{cid}/B1-P2/regenerate-story", headers=headers_a).status_code == 200
    custom_sb = dict(sb_payload, title="Storyboard Privado Alice")
    monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock(custom_sb))
    sb_a_custom = client.post(f"/api/v1/study/{cid}/B1-P2/storyboard?force=true", headers=headers_a)
    assert sb_a_custom.status_code == 200
    assert sb_a_custom.json()["title"] == "Storyboard Privado Alice"

    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        cat_sb_row = raw.execute(
            "SELECT payload_json, hit_count FROM catalog_artifacts "
            "WHERE course_id = ? AND node_id = 'B1-P2' AND artifact_type = 'storyboard';",
            (cid,),
        ).fetchone()
        assert cat_sb_row is not None
        assert json.loads(cat_sb_row["payload_json"])["title"] == "Traza TCP Compartida"
        assert int(cat_sb_row["hit_count"]) >= 2


# ---------------- 3. Deduplicacion en ingest.py por content_hash (ai_artifact_cache) ----------------


def test_ingest_content_hash_deduplication_zero_quota_and_no_pii_or_pdf_stored(
    client: TestClient,
    cloud_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "test_phase3_ingest_cache_key")
    monkeypatch.setenv("CLOUD_FREE_WEEKLY_UNITS", "50")

    llm_counter = {"calls": 0}
    monkeypatch.setattr(
        ai_router.httpx,
        "post",
        _make_llm_http_mock(_sample_ai_tree_payload("RD"), counter=llm_counter),
    )

    headers_a = _auth_headers("ing-user-a", email="alice@uni.cl")
    headers_b = _auth_headers("ing-user-b", email="bob@uni.cl")

    notes_v1 = (
        b"# Consenso Distribuido y Raft\n"
        b"Un cluster replicado elige un lider por terminos crecientes.\n"
        b"El lider replica entradas en el log antes de confirmar escrituras.\n\n"
        b"# Tolerancia a Particiones\n"
        b"El teorema CAP establece la tension entre consistencia y disponibilidad ante particiones.\n"
    )

    # Mismo texto normalizado con nombre distinto, CRLF y espacios extra -> debe dar el MISMO cache_key
    notes_v2 = (
        b"# Consenso Distribuido y Raft   \r\n"
        b"Un cluster replicado elige un lider por terminos crecientes.  \r\n"
        b"El lider replica entradas en el log antes de confirmar escrituras.\r\n\r\n\r\n"
        b"# Tolerancia a Particiones\r\n"
        b"El teorema CAP establece la tension entre consistencia y disponibilidad ante particiones.\r\n"
    )

    # 1) Usuario A ingesta -> 202 Accepted -> polling completed -> 15 u cuota + puebla ai_artifact_cache
    r_a = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_a,
        data={"course_code": "INF410", "title": "Sistemas Distribuidos", "mode": "replace"},
        files=[("files", ("apuntes_privados_alice.md", notes_v1, "text/markdown"))],
    )
    assert r_a.status_code == 202, r_a.text
    job_a_id = r_a.json()["job_id"]
    job_a = client.get(f"/api/v1/jobs/{job_a_id}", headers=headers_a).json()
    assert job_a["status"] == "completed"
    assert job_a["progress_pct"] == 100
    assert job_a["result"]["cache_hit"] is False
    assert job_a["result"]["node_count"] == 6
    calls_after_a = llm_counter["calls"]
    assert calls_after_a >= 1
    assert get_weekly_quota_usage("ing-user-a", "2026-12-21") == 15

    # Verificar que ai_artifact_cache solo guarda JSON educativo (nunca user_id ni nombre/bytes del archivo)
    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        cache_rows = raw.execute(
            "SELECT cache_key, artifact_type, payload_json, model, hit_count FROM ai_artifact_cache;"
        ).fetchall()
        assert len(cache_rows) == 1
        entry = cache_rows[0]
        assert entry["artifact_type"] == "ingest_tree"
        assert entry["model"] == "llama-3.3-70b-versatile"
        assert entry["hit_count"] == 0
        raw_payload = str(entry["payload_json"])
        assert "ing-user-a" not in raw_payload
        assert "alice@uni.cl" not in raw_payload
        assert "apuntes_privados_alice.md" not in raw_payload
        parsed_payload = json.loads(raw_payload)
        assert "nodes" in parsed_payload and len(parsed_payload["nodes"]) == 6
        assert "user_id" not in parsed_payload

    # 2) Usuario B (incluso con 0 cuota disponible!) sube archivo repetido renombrado -> cache_hit=True, 0 u, 0 LLM
    # Provisionar a B y dejar su cuota en 50/50 (0 restante)
    assert client.get("/api/v1/quota", headers=headers_b).status_code == 200
    with sqlite3.connect(str(db_path())) as raw:
        raw.execute(
            """
            INSERT INTO weekly_quota (user_id, week_start_date, units_used, units_limit, microusd_used, microusd_cap)
            VALUES ('ing-user-b', '2026-12-21', 50, 50, 0, 100000)
            ON CONFLICT(user_id, week_start_date) DO UPDATE SET units_used = 50, units_limit = 50;
            """
        )
        raw.commit()

    r_b = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_b,
        data={"course_code": "SD2026", "title": "Distribuidos Bob", "mode": "replace"},
        files=[("files", ("copia_bob_final.md", notes_v2, "text/markdown"))],
    )
    assert r_b.status_code == 202, r_b.text
    job_b_id = r_b.json()["job_id"]
    job_b = client.get(f"/api/v1/jobs/{job_b_id}", headers=headers_b).json()
    assert job_b["status"] == "completed"
    assert job_b["result"]["cache_hit"] is True
    assert job_b["result"]["node_count"] == 6
    assert llm_counter["calls"] == calls_after_a  # cero llamadas LLM nuevas!
    assert get_weekly_quota_usage("ing-user-b", "2026-12-21") == 50  # 0 unidades adicionales cobradas

    # Verificar hit_count incrementado y usage_events con cache_hit=1 y quota_units=0
    with sqlite3.connect(str(db_path())) as raw:
        raw.row_factory = sqlite3.Row
        hit_cnt = raw.execute("SELECT hit_count FROM ai_artifact_cache;").fetchone()["hit_count"]
        assert hit_cnt == 1
        ev_b = raw.execute(
            "SELECT action, provider, quota_units, cache_hit, cost_microusd FROM usage_events "
            "WHERE user_id = 'ing-user-b' AND action = 'ingest';"
        ).fetchone()
        assert ev_b is not None
        assert ev_b["cache_hit"] == 1
        assert ev_b["quota_units"] == 0
        assert ev_b["cost_microusd"] == 0

    # Verificar que los archivos/chunks privados de B estan aislados
    files_b = client.get(f"/api/v1/courses/{job_b['result']['course_id']}/files", headers=headers_b).json()
    assert [f["filename"] for f in files_b["files"]] == ["copia_bob_final.md"]

    # Verificar que cambiar engine_type, dominant_language o pipeline_version cambia la clave de cache
    k1 = compute_ingest_cache_key("hola mundo", engine_type="concept_tree", dominant_language="text")
    k2 = compute_ingest_cache_key("hola mundo", engine_type="code_lab", dominant_language="text")
    k3 = compute_ingest_cache_key("hola mundo", engine_type="concept_tree", dominant_language="java")
    k4 = compute_ingest_cache_key(
        "hola mundo",
        engine_type="concept_tree",
        dominant_language="text",
        pipeline_version=f"{INGEST_PIPELINE_VERSION}-next",
    )
    assert len({k1, k2, k3, k4}) == 4


# ---------------- 4. Limites de subida (free vs plus) y validacion real de tipo de archivo ----------------


def test_cloud_upload_limits_free_vs_plus_and_real_file_type_validation(
    client: TestClient,
    cloud_env: None,
) -> None:
    headers_free = _auth_headers("limit-free", email="free@uni.cl")
    headers_plus = _auth_headers("limit-plus", email="plus@uni.cl")
    headers_exp = _auth_headers("limit-expired", email="exp@uni.cl")

    # Auto-aprovisionar y configurar planes
    assert client.get("/api/v1/quota", headers=headers_free).status_code == 200
    assert client.get("/api/v1/quota", headers=headers_plus).status_code == 200
    assert client.get("/api/v1/quota", headers=headers_exp).status_code == 200
    future_iso = (datetime(2026, 12, 23, 15, 0, tzinfo=UTC) + timedelta(days=30)).isoformat().replace("+00:00", "Z")
    past_iso = (datetime(2026, 12, 23, 15, 0, tzinfo=UTC) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    _set_user_plan("limit-plus", "plus", future_iso)
    _set_user_plan("limit-expired", "plus", past_iso)

    # 1) Free excede 5 MB -> HTTP 413 antes de crear job o cobrar cuota
    oversized_free = b"# Apunte gigante\n" + (b"a" * (5 * 1024 * 1024 + 512))
    r_big_free = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_free,
        data={"course_code": "LIM101", "title": "Limite Tamano", "mode": "replace"},
        files=[("files", ("enorme.txt", oversized_free, "text/plain"))],
    )
    assert r_big_free.status_code == 413, r_big_free.text
    assert get_weekly_quota_usage("limit-free", "2026-12-21") == 0

    # 2) Free excede 30 paginas en PDF (aunque pese pocos KB!) -> HTTP 413
    pdf_31_pages = _make_pdf_bytes(31)
    assert len(pdf_31_pages) < 5 * 1024 * 1024
    r_pages_free = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_free,
        data={"course_code": "LIM102", "title": "Limite Paginas", "mode": "replace"},
        files=[("files", ("libro_31p.pdf", pdf_31_pages, "application/pdf"))],
    )
    assert r_pages_free.status_code == 413, r_pages_free.text

    # 3) Plus vigente SI acepta PDF de 31 paginas (<= 150) -> 202 Accepted
    r_pages_plus = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_plus,
        data={"course_code": "LIM103", "title": "Plus 31p", "mode": "replace"},
        files=[("files", ("libro_31p.pdf", pdf_31_pages, "application/pdf"))],
    )
    assert r_pages_plus.status_code == 202, r_pages_plus.text
    job_plus = client.get(f"/api/v1/jobs/{r_pages_plus.json()['job_id']}", headers=headers_plus).json()
    assert job_plus["status"] == "completed"

    # 4) Plus expirado cae a limites Free (rechaza PDF de 31 paginas con 413)
    r_pages_exp = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_exp,
        data={"course_code": "LIM104", "title": "Expirado", "mode": "replace"},
        files=[("files", ("libro_31p.pdf", pdf_31_pages, "application/pdf"))],
    )
    assert r_pages_exp.status_code == 413, r_pages_exp.text

    # 5) Plus excede 150 paginas -> HTTP 413
    pdf_151_pages = _make_pdf_bytes(151)
    r_151_plus = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_plus,
        data={"course_code": "LIM105", "title": "Plus 151p", "mode": "replace"},
        files=[("files", ("enciclopedia_151p.pdf", pdf_151_pages, "application/pdf"))],
    )
    assert r_151_plus.status_code == 413, r_151_plus.text

    # 6) Validacion real de tipo de archivo (spoofing / firmas invalidas -> HTTP 400)
    # 6a) Texto plano renombrado a .pdf
    r_fake_pdf = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_free,
        data={"course_code": "SPOOF1", "title": "Fake PDF", "mode": "replace"},
        files=[("files", ("falso.pdf", b"Esto no es un PDF real", "application/pdf"))],
    )
    assert r_fake_pdf.status_code == 400, r_fake_pdf.text

    # 6b) Binario ELF renombrado a .txt
    r_fake_txt = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_free,
        data={"course_code": "SPOOF2", "title": "Fake TXT", "mode": "replace"},
        files=[("files", ("binario.txt", b"\x7fELF\x02\x01\x01\x00\x00\x00", "text/plain"))],
    )
    assert r_fake_txt.status_code == 400, r_fake_txt.text

    # 6c) ZIP arbitrario sin word/document.xml renombrado a .docx
    fake_docx = _make_fake_zip_bytes({"hello.txt": b"not a docx"})
    r_fake_docx = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_free,
        data={"course_code": "SPOOF3", "title": "Fake DOCX", "mode": "replace"},
        files=[("files", ("trampa.docx", fake_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))],
    )
    assert r_fake_docx.status_code == 400, r_fake_docx.text

    # 6d) ZIP arbitrario sin ppt/presentation.xml renombrado a .pptx
    fake_pptx = _make_fake_zip_bytes({"[Content_Types].xml": b"<Types/>", "other.xml": b"<x/>"})
    r_fake_pptx = client.post(
        "/api/v1/courses/ingest-local",
        headers=headers_free,
        data={"course_code": "SPOOF4", "title": "Fake PPTX", "mode": "replace"},
        files=[("files", ("trampa.pptx", fake_pptx, "application/vnd.openxmlformats-officedocument.presentationml.presentation"))],
    )
    assert r_fake_pptx.status_code == 400, r_fake_pptx.text


# ---------------- 5. Flujo ingest_jobs (202 -> polling completed, aislamiento, error+reembolso y modo local 200) ----------------


def test_async_ingest_jobs_polling_isolation_failure_refund_and_local_compat(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Modo local: POST /courses/ingest-local mantiene comportamiento sincrono 200 OK
    monkeypatch.setenv("APP_MODE", "local")
    r_local = client.post(
        "/api/v1/courses/ingest-local",
        data={"course_code": "LOC101", "title": "Curso Local", "mode": "replace"},
        files=[("files", ("local.md", b"# Tema Local\nContenido directo en modo local sin jobs.", "text/markdown"))],
    )
    assert r_local.status_code == 200, r_local.text
    assert r_local.json()["course_id"] == "local-loc101"

    # 2) Modo cloud: 202 Accepted -> polling GET /api/v1/jobs/{job_id} -> aislamiento estricto por user_id
    monkeypatch.setenv("APP_MODE", "cloud")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", _TEST_JWT_SECRET)
    monkeypatch.setenv("GROQ_API_KEY", "test_phase3_jobs_key")
    set_clock_for_tests(lambda: datetime(2026, 12, 23, 15, 0, tzinfo=UTC))
    try:
        headers_a = _auth_headers("job-user-a", email="ja@uni.cl")
        headers_b = _auth_headers("job-user-b", email="jb@uni.cl")

        monkeypatch.setattr(
            ai_router.httpx,
            "post",
            _make_llm_http_mock(_sample_ai_tree_payload("JB")),
        )
        r_acc = client.post(
            "/api/v1/courses/ingest-local",
            headers=headers_a,
            data={"course_code": "JOB201", "title": "Curso Async", "mode": "replace"},
            files=[("files", ("async.md", b"# Tema Async\nContenido procesado en segundo plano.", "text/markdown"))],
        )
        assert r_acc.status_code == 202, r_acc.text
        acc_body = r_acc.json()
        job_id = acc_body["job_id"]
        assert job_id.startswith("job-")
        assert acc_body["poll_url"] == f"/api/v1/jobs/{job_id}"

        # Polling del dueno -> completed
        r_poll = client.get(f"/api/v1/jobs/{job_id}", headers=headers_a)
        assert r_poll.status_code == 200, r_poll.text
        poll_data = r_poll.json()
        assert poll_data["job_id"] == job_id
        assert poll_data["status"] == "completed"
        assert poll_data["progress_pct"] == 100
        assert poll_data["result"]["course_id"] == "local-job201"
        assert poll_data["error_message"] is None

        # Aislamiento: Usuario B no puede consultar job_id de Usuario A -> 404; sin token -> 401
        assert client.get(f"/api/v1/jobs/{job_id}", headers=headers_b).status_code == 404
        assert client.get(f"/api/v1/jobs/{job_id}").status_code == 401

        # 3) Si el job falla en segundo plano -> status='failed' y reembolsa 100% de la cuota reservada
        def _boom_ingest(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("Fallo simulado del worker Map-Reduce")

        monkeypatch.setattr(courses_router, "ingest_local_files", _boom_ingest)
        r_fail = client.post(
            "/api/v1/courses/ingest-local",
            headers=headers_b,
            data={"course_code": "JOBERR", "title": "Curso Fallido", "mode": "replace"},
            files=[("files", ("fail.md", b"# Fallo\nContenido unico que provoca excepcion en worker.", "text/markdown"))],
        )
        assert r_fail.status_code == 202, r_fail.text
        fail_job_id = r_fail.json()["job_id"]
        fail_state = client.get(f"/api/v1/jobs/{fail_job_id}", headers=headers_b).json()
        assert fail_state["status"] == "failed"
        assert "Fallo simulado" in (fail_state["error_message"] or "")
        assert get_weekly_quota_usage("job-user-b", "2026-12-21") == 0
    finally:
        set_clock_for_tests(None)


# ---------------- 6. Cache compartida de Audio TTS (R2 mock vs disco local vs fallback temporal) ----------------


def test_tts_storage_local_disk_vs_mocked_r2_and_cloud_temp_fallback(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    demo_pack = _load_demo_pack()
    cid = demo_pack["id"]

    synth_calls = 0

    async def fake_run_edge_tts(text: str, voice: str, out_path: Path) -> dict[str, Any]:
        nonlocal synth_calls
        synth_calls += 1
        out_path.write_bytes(b"ID3-PHASE3-MP3-" + voice.encode("utf-8") + b"-" + str(synth_calls).encode("utf-8"))
        sentences = tts.split_story_sentences(text)
        return {
            "sentences": [
                {"text": s, "start": round(i * 1.5, 3), "end": round((i + 1) * 1.5, 3)}
                for i, s in enumerate(sentences)
            ],
            "words": [],
        }

    monkeypatch.setattr(tts, "_run_edge_tts", fake_run_edge_tts)

    # A) APP_MODE=local -> sigue usando ~/.brotal/tts_cache/ (LocalDiskMediaCache)
    monkeypatch.setenv("APP_MODE", "local")
    monkeypatch.delenv("R2_ENDPOINT", raising=False)
    local_cache = get_media_cache()
    assert isinstance(local_cache, LocalDiskMediaCache)
    assert local_cache.is_shared_cloud is False

    assert client.post("/api/v1/courses/install-pack", json=demo_pack).status_code == 200
    r_loc_1 = client.post(f"/api/v1/study/{cid}/B1-P2/tts")
    assert r_loc_1.status_code == 200
    assert synth_calls == 1
    assert any(tts_cache_dir().rglob("*.mp3"))
    assert any(tts_cache_dir().rglob("*.timings.json"))
    r_loc_2 = client.post(f"/api/v1/study/{cid}/B1-P2/tts")
    assert r_loc_2.status_code == 200
    assert r_loc_2.content == r_loc_1.content
    assert synth_calls == 1

    # B) APP_MODE=cloud + R2_ENDPOINT configurado -> usa Cloudflare R2 via boto3 S3-compatible compartido
    fake_s3 = FakeS3Client()
    fake_boto3 = types.SimpleNamespace(
        client=lambda service, **kwargs: (
            fake_s3.init_kwargs.update({"service": service, **kwargs}) or fake_s3
        )
    )
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setenv("APP_MODE", "cloud")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", _TEST_JWT_SECRET)
    monkeypatch.setenv("R2_ENDPOINT", "https://acct123.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_BUCKET", "brotal-tts-test")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "r2-key-id")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "r2-secret")
    monkeypatch.setenv("R2_PUBLIC_URL", "https://tts.brotal.example")
    clear_r2_client_cache()
    set_clock_for_tests(lambda: datetime(2026, 12, 23, 15, 0, tzinfo=UTC))

    try:
        r2_cache = get_media_cache()
        assert isinstance(r2_cache, R2MediaCache)
        assert r2_cache.is_shared_cloud is True
        assert fake_s3.init_kwargs["service"] == "s3"
        assert fake_s3.init_kwargs["endpoint_url"] == "https://acct123.r2.cloudflarestorage.com"
        assert fake_s3.init_kwargs["aws_access_key_id"] == "r2-key-id"
        assert fake_s3.init_kwargs["aws_secret_access_key"] == "r2-secret"
        assert r2_cache.get_public_url("tts/demo.mp3") == "https://tts.brotal.example/tts/demo.mp3"

        headers_a = _auth_headers("tts-user-a", email="ta@uni.cl")
        headers_b = _auth_headers("tts-user-b", email="tb@uni.cl")
        assert client.post("/api/v1/courses/install-pack", headers=headers_a, json=demo_pack).status_code == 200
        assert client.post("/api/v1/courses/install-pack", headers=headers_b, json=demo_pack).status_code == 200

        synth_before_r2 = synth_calls
        # Usuario A sintetiza -> guarda .mp3 y .timings.json en R2 por sha256(voice + texto)
        r_r2_a = client.post(f"/api/v1/study/{cid}/B1-P2/tts", headers=headers_a)
        assert r_r2_a.status_code == 200
        assert r_r2_a.headers["content-type"].startswith("audio/mpeg")
        assert synth_calls == synth_before_r2 + 1

        node_b1p2 = next(n for n in demo_pack["nodes"] if n["id"] == "B1-P2")
        cleaned_story = tts.strip_code_blocks_and_markdown_for_tts(node_b1p2["story_script"])
        expected_hash = compute_cloud_tts_hash(tts.DEFAULT_VOICES[0], cleaned_story)
        expected_mp3_key = f"tts/{expected_hash}.mp3"
        expected_timings_key = f"tts/{expected_hash}.timings.json"
        assert ("brotal-tts-test", expected_mp3_key) in fake_s3.objects
        assert ("brotal-tts-test", expected_timings_key) in fake_s3.objects

        # Usuario B pide el mismo audio -> HIT compartido desde R2 a costo $0 (sin llamar edge-tts!)
        r_r2_b = client.post(f"/api/v1/study/{cid}/B1-P2/tts", headers=headers_b)
        assert r_r2_b.status_code == 200
        assert r_r2_b.content == r_r2_a.content
        assert synth_calls == synth_before_r2 + 1  # compartido entre usuarios sin re-sintetizar
        assert get_weekly_quota_usage("tts-user-b", "2026-12-21") == 0

        # Timings de Usuario B se leen directamente desde R2
        r_timings_b = client.get(f"/api/v1/study/{cid}/B1-P2/tts-timings", headers=headers_b)
        assert r_timings_b.status_code == 200
        t_data = r_timings_b.json()
        assert len(t_data["sentences"]) >= 1
        assert t_data["sentences"][0]["start"] == 0.0
        assert t_data["sentences"][0]["end"] == 1.5

        # Verificar cache_hit=1 y quota_units=0 en usage_events para Usuario B en TTS
        with sqlite3.connect(str(db_path())) as raw:
            raw.row_factory = sqlite3.Row
            tts_ev = raw.execute(
                "SELECT provider, quota_units, cache_hit FROM usage_events "
                "WHERE user_id = 'tts-user-b' AND action = 'tts';"
            ).fetchone()
            assert tts_ev is not None
            assert tts_ev["provider"] == "r2"
            assert tts_ev["quota_units"] == 0
            assert tts_ev["cache_hit"] == 1

        # Phrase TTS tambien se comparte en R2 entre Usuario A y Usuario B
        phrase_calls_before = synth_calls
        p_a = client.post(
            f"/api/v1/study/{cid}/tts-phrase",
            headers=headers_a,
            json={"text": "Packet switching improves utilization.", "lang": "en", "accent": "us"},
        )
        assert p_a.status_code == 200
        assert synth_calls == phrase_calls_before + 1
        p_b = client.post(
            f"/api/v1/study/{cid}/tts-phrase",
            headers=headers_b,
            json={"text": "Packet switching improves utilization.", "lang": "en", "accent": "us"},
        )
        assert p_b.status_code == 200
        assert p_b.content == p_a.content
        assert synth_calls == phrase_calls_before + 1

        # Cinema Reel audio tambien comparte MP3 en R2 entre Usuario A y Usuario B
        monkeypatch.setenv("GROQ_API_KEY", "test_cinema_r2_key")
        cinema_payload = {
            "title": "Cinema R2 Compartido",
            "acts": [
                {
                    "index": i,
                    "kind": ["hook", "problem", "mechanism", "example", "takeaway"][i],
                    "kicker": f"Acto {i + 1}",
                    "headline": f"Titulo {i + 1}",
                    "accent_words": ["TCP"],
                    "narration_es": f"Narracion R2 acto {i + 1} sobre enrutamiento IP.",
                    "visual_type": "concept_flow",
                    "nodes": [{"id": "n1", "label": "IP", "detail": "Paquete"}],
                    "duration_sec": 5.0,
                }
                for i in range(5)
            ],
        }
        monkeypatch.setattr(ai_router.httpx, "post", _make_llm_http_mock(cinema_payload))
        cinema_calls_before = synth_calls
        cr_a = client.post(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers_a)
        assert cr_a.status_code == 200
        assert synth_calls == cinema_calls_before + 5
        aud_a = client.get(f"/api/v1/study/{cid}/B1-P2/cinema-reel/audio/0", headers=headers_a)
        assert aud_a.status_code == 200
        assert aud_a.headers["content-type"].startswith("audio/mpeg")

        cr_b = client.post(f"/api/v1/study/{cid}/B1-P2/cinema-reel", headers=headers_b)
        assert cr_b.status_code == 200
        assert synth_calls == cinema_calls_before + 5  # todos los 5 actos reusados desde R2!
        aud_b = client.get(f"/api/v1/study/{cid}/B1-P2/cinema-reel/audio/0", headers=headers_b)
        assert aud_b.status_code == 200
        assert aud_b.content == aud_a.content

        # C) APP_MODE=cloud SIN R2_ENDPOINT -> fallback seguro a CloudTempMediaCache (compartido en temp dir)
        monkeypatch.delenv("R2_ENDPOINT", raising=False)
        fallback_dir = tmp_path / "cloud_tts_fallback_test"
        monkeypatch.setenv("CLOUD_TTS_FALLBACK_DIR", str(fallback_dir))
        clear_r2_client_cache()
        fb_cache = get_media_cache()
        assert isinstance(fb_cache, CloudTempMediaCache)
        assert fb_cache.is_shared_cloud is True

        fb_calls_before = synth_calls
        r_fb_a = client.post(f"/api/v1/study/{cid}/B1-P1/tts", headers=headers_a)
        assert r_fb_a.status_code == 200
        assert synth_calls == fb_calls_before + 1
        assert any(fallback_dir.rglob("*.mp3"))
        assert any(fallback_dir.rglob("*.timings.json"))

        r_fb_b = client.post(f"/api/v1/study/{cid}/B1-P1/tts", headers=headers_b)
        assert r_fb_b.status_code == 200
        assert r_fb_b.content == r_fb_a.content
        assert synth_calls == fb_calls_before + 1
    finally:
        set_clock_for_tests(None)
        clear_r2_client_cache()
