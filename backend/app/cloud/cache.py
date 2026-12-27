"""Catalogo compartido de Course Packs, cache deduplicada por content_hash, limites de subida e ingest_jobs (Fase 3).

Contrato:
- `catalog_courses`, `catalog_nodes` y `catalog_artifacts` (storyboard / cinema_reel base)
  comparten contenido curado/comunitario entre estudiantes en Cloud a costo 0 de cuota,
  manteniendo estrictamente privados `node_progress` y `evaluation_attempts`.
- `ai_artifact_cache` guarda exclusivamente el JSON educativo estructurado resultante del
  Map-Reduce indexado por `sha256(texto_normalizado) + (engine_type, dominant_language, pipeline_version)`.
  Nunca almacena bytes de PDF/archivos originales ni `user_id` del remitente.
- `validate_cloud_upload_files` valida tamano maximo y paginas segun plan efectivo
  (`free`: 5 MB / 30 paginas; `plus`: 25 MB / 150 paginas) y firmas reales de archivo.
- `ingest_jobs` persiste el estado de trabajos asincronos aislados estrictamente por `user_id`.
- Todo SQL es 100 % portable entre SQLite y PostgreSQL (`DbConnection` + `ON CONFLICT`, cero `INSERT OR`).
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import re
import unicodedata
import uuid
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.config import get_cloud_max_pages, get_cloud_max_upload_bytes
from app.db.adapter import DbConnection, DbRowLike
from app.schemas.pack import CoursePack, PackMetadata

INGEST_PIPELINE_VERSION = "v1.6.1-f3"

CatalogArtifactType = Literal["storyboard", "cinema_reel"]
IngestJobStatus = Literal["queued", "running", "completed", "failed"]

ALLOWED_UPLOAD_EXTENSIONS = frozenset({".pdf", ".pptx", ".docx", ".md", ".txt"})

_FORBIDDEN_CACHE_PAYLOAD_KEYS = frozenset(
    {
        "user_id",
        "email",
        "display_name",
        "raw_bytes",
        "file_bytes",
        "pdf_bytes",
        "raw_files",
        "source_files",
        "file_path",
        "local_path",
    }
)

_BINARY_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"%PDF-", "PDF"),
    (b"PK\x03\x04", "ZIP/Office"),
    (b"PK\x05\x06", "ZIP/Office"),
    (b"PK\x07\x08", "ZIP/Office"),
    (b"\x7fELF", "ELF executable"),
    (b"\x89PNG\r\n\x1a\n", "PNG image"),
    (b"\xff\xd8\xff", "JPEG image"),
    (b"GIF87a", "GIF image"),
    (b"GIF89a", "GIF image"),
    (b"RIFF", "RIFF media"),
    (b"\x1f\x8b\x08", "GZIP archive"),
    (b"Rar!\x1a\x07", "RAR archive"),
    (b"7z\xbc\xaf\x27\x1c", "7z archive"),
    (b"\xca\xfe\xba\xbe", "Mach-O/Java binary"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "Legacy Office binary"),
)

_SLIDE_XML_RE = re.compile(r"^ppt/slides/slide\d+\.xml$", re.IGNORECASE)
_DOCX_PAGES_RE = re.compile(r"<Pages>\s*(\d+)\s*</Pages>", re.IGNORECASE)
_DOCX_XML_TAGS_RE = re.compile(r"<[^>]+>")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def normalize_text_for_hash(text: str) -> str:
    """Normaliza texto extraido para hashing determinista (NFKC + saltos y espacios canonicos)."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text)
    norm = norm.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in norm.split("\n")]
    joined = "\n".join(lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def compute_story_hash(story_script: str | None) -> str:
    """Calcula sha256 del story_script normalizado para detectar divergencia frente al catalogo base."""
    normalized = normalize_text_for_hash(story_script or "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_pack_hash(pack: CoursePack) -> str:
    """Calcula sha256 determinista del contenido educativo de un CoursePack."""
    canonical = json.dumps(
        pack.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------- 1. Catalogo compartido de Course Packs ----------------


@dataclass(frozen=True)
class CatalogArtifactRecord:
    course_id: str
    node_id: str
    artifact_type: CatalogArtifactType
    variant: str
    payload: dict[str, Any]
    provider: str
    model: str
    hit_count: int
    updated_at: str


def has_catalog_pack(
    conn: DbConnection,
    course_id: str,
    *,
    pack_version: str | None = None,
    pack_hash: str | None = None,
) -> bool:
    """Indica si el CoursePack ya existe en catalog_courses con version/hash compatible."""
    row = conn.execute(
        "SELECT id, pack_version, pack_hash FROM catalog_courses WHERE id = ?;",
        (course_id,),
    ).fetchone()
    if row is None:
        return False
    if pack_hash and str(row["pack_hash"] or "") and str(row["pack_hash"]) != pack_hash:
        return False
    if pack_version and str(row["pack_version"] or "") and str(row["pack_version"]) != pack_version:
        return False
    node_cnt = conn.execute(
        "SELECT COUNT(*) AS cnt FROM catalog_nodes WHERE course_id = ?;",
        (course_id,),
    ).fetchone()
    return bool(node_cnt is not None and int(node_cnt["cnt"]) > 0)


def get_catalog_pack(
    conn: DbConnection,
    course_id_or_code: str,
) -> dict[str, Any] | None:
    """Reconstruye un CoursePack validado desde catalog_courses + catalog_nodes."""
    row = conn.execute(
        """
        SELECT * FROM catalog_courses
        WHERE id = ? OR course_code = ?
        ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, updated_at DESC
        LIMIT 1;
        """,
        (course_id_or_code, course_id_or_code, course_id_or_code),
    ).fetchone()
    if row is None:
        return None

    real_id = str(row["id"])
    node_rows = conn.execute(
        """
        SELECT * FROM catalog_nodes
        WHERE course_id = ?
        ORDER BY position ASC, id ASC;
        """,
        (real_id,),
    ).fetchall()
    if not node_rows:
        return None

    raw_meta: dict[str, Any] = {}
    if row["pack_metadata_json"]:
        try:
            loaded = json.loads(row["pack_metadata_json"])
            if isinstance(loaded, dict):
                raw_meta = loaded
        except json.JSONDecodeError:
            raw_meta = {}

    language = str(row["language"] or raw_meta.get("language") or "es")
    metadata = PackMetadata(
        university_id=str(raw_meta.get("university_id") or "community"),
        career_ids=list(raw_meta.get("career_ids") or ([row["career_id"]] if row["career_id"] else [])),
        created_year=int(row["created_year"] or raw_meta.get("created_year") or 2026),
        updated_year=int(row["updated_year"] or raw_meta.get("updated_year") or 2026),
        version=str(row["pack_version"] or raw_meta.get("version") or "1.0.0"),
        authors=list(raw_meta.get("authors") or ["Comunidad Brotal"]),
        license=str(raw_meta.get("license") or "CC-BY-SA-4.0"),
        world_metaphor=raw_meta.get("world_metaphor"),
    )

    nodes: list[dict[str, Any]] = []
    for n in node_rows:
        storyboard_ref = None
        if n["storyboard_json"]:
            try:
                storyboard_ref = json.loads(n["storyboard_json"])
            except json.JSONDecodeError:
                storyboard_ref = None
        nodes.append(
            {
                "id": str(n["id"]),
                "parent_ids": json.loads(n["parent_ids_json"] or "[]"),
                "branch": str(n["branch"] or "theory"),
                "block": str(n["block_label"] or ""),
                "title": str(n["title"]),
                "summary": str(n["summary"] or ""),
                "story_script": str(n["story_script"] or ""),
                "eval_prompts": json.loads(n["eval_prompts_json"] or "[]"),
                "storyboard_ref": storyboard_ref,
            }
        )

    pack_obj = CoursePack(
        schema_version="1.0",
        id=real_id,
        course_code=str(row["course_code"] or real_id),
        title=str(row["title"]),
        language=language,
        engine_type=str(row["engine_type"] or "concept_tree"),
        metadata=metadata,
        nodes=nodes,
    )
    return pack_obj.model_dump()


def upsert_catalog_pack(
    conn: DbConnection,
    pack: CoursePack | dict[str, Any],
    *,
    curated: bool = True,
) -> tuple[str, bool]:
    """Inserta o actualiza un CoursePack en el catalogo compartido.

    Devuelve `(course_id, already_cached)` donde `already_cached=True` indica que la misma
    version/hash del pack ya estaba publicada en `catalog_courses`.
    """
    validated = pack if isinstance(pack, CoursePack) else CoursePack.model_validate(pack)
    course_id = validated.id
    pack_hash = compute_pack_hash(validated)

    if has_catalog_pack(
        conn,
        course_id,
        pack_version=validated.metadata.version,
        pack_hash=pack_hash,
    ):
        return course_id, True

    now_iso = _utc_now_iso()
    career_id = validated.metadata.career_ids[0] if validated.metadata.career_ids else None
    clean_meta = validated.metadata.model_dump()
    clean_meta["language"] = validated.language

    existing_hashes_rows = conn.execute(
        "SELECT id, story_hash FROM catalog_nodes WHERE course_id = ?;",
        (course_id,),
    ).fetchall()
    existing_story_hashes = {str(r["id"]): str(r["story_hash"] or "") for r in existing_hashes_rows}

    conn.execute(
        """
        INSERT INTO catalog_courses (
            id, career_id, course_code, title, language, engine_type, pack_version,
            created_year, updated_year, pack_metadata_json, pack_hash, curated,
            created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            career_id = excluded.career_id,
            course_code = excluded.course_code,
            title = excluded.title,
            language = excluded.language,
            engine_type = excluded.engine_type,
            pack_version = excluded.pack_version,
            created_year = excluded.created_year,
            updated_year = excluded.updated_year,
            pack_metadata_json = excluded.pack_metadata_json,
            pack_hash = excluded.pack_hash,
            curated = excluded.curated,
            updated_at = excluded.updated_at;
        """,
        (
            course_id,
            career_id,
            validated.course_code,
            validated.title,
            validated.language,
            validated.engine_type,
            validated.metadata.version,
            validated.metadata.created_year,
            validated.metadata.updated_year,
            json.dumps(clean_meta, ensure_ascii=False),
            pack_hash,
            1 if curated else 0,
            now_iso,
            now_iso,
        ),
    )

    new_node_ids = [n.id for n in validated.nodes]
    if new_node_ids:
        placeholders = ",".join("?" for _ in new_node_ids)
        conn.execute(
            f"DELETE FROM catalog_nodes WHERE course_id = ? AND id NOT IN ({placeholders});",
            (course_id, *new_node_ids),
        )

    for position, node in enumerate(validated.nodes):
        s_hash = compute_story_hash(node.story_script)
        old_hash = existing_story_hashes.get(node.id)
        if old_hash is not None and old_hash != s_hash:
            conn.execute(
                "DELETE FROM catalog_artifacts WHERE course_id = ? AND node_id = ?;",
                (course_id, node.id),
            )
        conn.execute(
            """
            INSERT INTO catalog_nodes (
                course_id, id, position, parent_ids_json, branch, block_label,
                title, summary, story_script, eval_prompts_json, storyboard_json, story_hash
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(course_id, id) DO UPDATE SET
                position = excluded.position,
                parent_ids_json = excluded.parent_ids_json,
                branch = excluded.branch,
                block_label = excluded.block_label,
                title = excluded.title,
                summary = excluded.summary,
                story_script = excluded.story_script,
                eval_prompts_json = excluded.eval_prompts_json,
                storyboard_json = excluded.storyboard_json,
                story_hash = excluded.story_hash;
            """,
            (
                course_id,
                node.id,
                position,
                json.dumps(node.parent_ids, ensure_ascii=False),
                node.branch,
                node.block,
                node.title,
                node.summary,
                node.story_script,
                json.dumps([p.model_dump() for p in node.eval_prompts], ensure_ascii=False),
                json.dumps(node.storyboard_ref) if node.storyboard_ref is not None else None,
                s_hash,
            ),
        )

    conn.commit()
    return course_id, False


def catalog_node_matches_story(
    conn: DbConnection,
    course_id: str,
    node_id: str,
    story_script: str | None,
) -> bool:
    """Verifica si el nodo del estudiante coincide con el nodo base publicado en catalog_nodes."""
    row = conn.execute(
        "SELECT story_hash, story_script FROM catalog_nodes WHERE course_id = ? AND id = ?;",
        (course_id, node_id),
    ).fetchone()
    if row is None:
        return False
    expected = str(row["story_hash"] or "").strip() or compute_story_hash(str(row["story_script"] or ""))
    return compute_story_hash(story_script) == expected


def get_catalog_artifact(
    conn: DbConnection,
    course_id: str,
    node_id: str,
    artifact_type: CatalogArtifactType,
    *,
    increment_hit: bool = True,
) -> CatalogArtifactRecord | None:
    """Lee un artefacto compartido base (`storyboard` o `cinema_reel`) desde `catalog_artifacts`."""
    row = conn.execute(
        """
        SELECT course_id, node_id, artifact_type, variant, payload_json, provider, model, hit_count, updated_at
        FROM catalog_artifacts
        WHERE course_id = ? AND node_id = ? AND artifact_type = ?;
        """,
        (course_id, node_id, artifact_type),
    ).fetchone()
    if row is None:
        return None

    try:
        payload = json.loads(row["payload_json"] or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or not payload:
        return None

    hit_count = int(row["hit_count"] or 0)
    if increment_hit:
        conn.execute(
            """
            UPDATE catalog_artifacts
            SET hit_count = hit_count + 1
            WHERE course_id = ? AND node_id = ? AND artifact_type = ?;
            """,
            (course_id, node_id, artifact_type),
        )
        conn.commit()
        hit_count += 1

    return CatalogArtifactRecord(
        course_id=str(row["course_id"]),
        node_id=str(row["node_id"]),
        artifact_type=artifact_type,
        variant=str(row["variant"] or ""),
        payload=payload,
        provider=str(row["provider"] or "cache"),
        model=str(row["model"] or ""),
        hit_count=hit_count,
        updated_at=str(row["updated_at"] or _utc_now_iso()),
    )


def put_catalog_artifact(
    conn: DbConnection,
    *,
    course_id: str,
    node_id: str,
    artifact_type: CatalogArtifactType,
    payload: dict[str, Any],
    variant: str = "",
    provider: str = "groq",
    model: str = "",
) -> bool:
    """Publica o actualiza un artefacto compartido base (`storyboard` | `cinema_reel`) si el nodo esta en catalogo."""
    exists = conn.execute(
        "SELECT 1 AS ok FROM catalog_nodes WHERE course_id = ? AND id = ?;",
        (course_id, node_id),
    ).fetchone()
    if exists is None:
        return False

    clean_payload = {
        k: v for k, v in payload.items() if k not in _FORBIDDEN_CACHE_PAYLOAD_KEYS
    }
    now_iso = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO catalog_artifacts (
            course_id, node_id, artifact_type, variant, payload_json,
            provider, model, hit_count, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        ON CONFLICT(course_id, node_id, artifact_type) DO UPDATE SET
            variant = excluded.variant,
            payload_json = excluded.payload_json,
            provider = excluded.provider,
            model = excluded.model,
            updated_at = excluded.updated_at;
        """,
        (
            course_id,
            node_id,
            artifact_type,
            (variant or "").strip(),
            json.dumps(clean_payload, ensure_ascii=False),
            (provider or "groq").strip() or "groq",
            (model or "").strip(),
            now_iso,
            now_iso,
        ),
    )
    conn.commit()
    return True


# ---------------- 2. Cache global deduplicada por content_hash (`ai_artifact_cache`) ----------------


@dataclass(frozen=True)
class CachedAiArtifact:
    cache_key: str
    artifact_type: str
    payload: dict[str, Any]
    model: str
    hit_count: int
    created_at: str


def normalize_chunks_for_hash(chunks: Sequence[Any]) -> str:
    """Normaliza el texto extraido de los chunks excluyendo nombres de archivo o metadatos del usuario."""
    parts: list[str] = []
    for chunk in chunks:
        if isinstance(chunk, str):
            norm_body = normalize_text_for_hash(chunk)
            if norm_body:
                parts.append(norm_body)
            continue
        sec_raw = getattr(chunk, "section_title", None)
        body_raw = getattr(chunk, "content", None)
        if body_raw is None and isinstance(chunk, dict):
            sec_raw = chunk.get("section_title")
            body_raw = chunk.get("content")
        norm_sec = normalize_text_for_hash(str(sec_raw or ""))
        norm_body = normalize_text_for_hash(str(body_raw or ""))
        if norm_body:
            parts.append(f"{norm_sec}\n{norm_body}" if norm_sec else norm_body)
    return "\n\n---\n\n".join(parts)


def compute_ingest_cache_key(
    chunks_or_text: Sequence[Any] | str,
    *,
    engine_type: str,
    dominant_language: str,
    pipeline_version: str = INGEST_PIPELINE_VERSION,
    artifact_type: str = "ingest_tree",
) -> str:
    """Calcula `sha256` determinista del texto normalizado + (engine_type, dominant_language, pipeline_version)."""
    normalized_text = (
        normalize_text_for_hash(chunks_or_text)
        if isinstance(chunks_or_text, str)
        else normalize_chunks_for_hash(chunks_or_text)
    )
    content_sha256 = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
    material = json.dumps(
        {
            "artifact_type": (artifact_type or "ingest_tree").strip().lower(),
            "content_sha256": content_sha256,
            "engine_type": (engine_type or "concept_tree").strip().lower(),
            "dominant_language": (dominant_language or "text").strip().lower(),
            "pipeline_version": (pipeline_version or INGEST_PIPELINE_VERSION).strip(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _sanitize_cache_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Garantiza que ai_artifact_cache nunca persista bytes de archivos, rutas ni user_id."""
    cleaned: dict[str, Any] = {}
    for k, v in payload.items():
        if k in _FORBIDDEN_CACHE_PAYLOAD_KEYS:
            continue
        if isinstance(v, (bytes, bytearray)):
            continue
        cleaned[k] = v
    return cleaned


def get_ai_artifact_cache(
    conn: DbConnection,
    cache_key: str,
    *,
    artifact_type: str | None = None,
    increment_hit: bool = True,
) -> CachedAiArtifact | None:
    """Busca un artefacto educativo en `ai_artifact_cache` por `cache_key`."""
    if artifact_type:
        row = conn.execute(
            """
            SELECT cache_key, artifact_type, payload_json, model, hit_count, created_at
            FROM ai_artifact_cache
            WHERE cache_key = ? AND artifact_type = ?;
            """,
            (cache_key, artifact_type),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT cache_key, artifact_type, payload_json, model, hit_count, created_at
            FROM ai_artifact_cache
            WHERE cache_key = ?;
            """,
            (cache_key,),
        ).fetchone()
    if row is None:
        return None

    try:
        payload = json.loads(row["payload_json"] or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or not payload:
        return None

    hit_count = int(row["hit_count"] or 0)
    if increment_hit:
        conn.execute(
            "UPDATE ai_artifact_cache SET hit_count = hit_count + 1 WHERE cache_key = ?;",
            (cache_key,),
        )
        conn.commit()
        hit_count += 1

    return CachedAiArtifact(
        cache_key=str(row["cache_key"]),
        artifact_type=str(row["artifact_type"]),
        payload=payload,
        model=str(row["model"] or ""),
        hit_count=hit_count,
        created_at=str(row["created_at"] or _utc_now_iso()),
    )


def put_ai_artifact_cache(
    conn: DbConnection,
    *,
    cache_key: str,
    artifact_type: str,
    payload: dict[str, Any],
    model: str = "",
) -> None:
    """Guarda solo el JSON educativo estructurado en `ai_artifact_cache` (sin PDF ni user_id)."""
    safe_payload = _sanitize_cache_payload(payload)
    now_iso = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO ai_artifact_cache (
            cache_key, artifact_type, payload_json, model, hit_count, created_at
        )
        VALUES (?, ?, ?, ?, 0, ?)
        ON CONFLICT(cache_key) DO UPDATE SET
            artifact_type = excluded.artifact_type,
            payload_json = excluded.payload_json,
            model = excluded.model;
        """,
        (
            cache_key,
            (artifact_type or "ingest_tree").strip(),
            json.dumps(safe_payload, ensure_ascii=False),
            (model or "").strip(),
            now_iso,
        ),
    )
    conn.commit()


# ---------------- 3. Validacion real de archivos y limites por plan en Cloud ----------------


class CloudUploadError(Exception):
    """Error de validacion de archivo en Cloud (413 tamano/paginas excedidas o 400 tipo invalido)."""

    def __init__(self, message: str, *, status_code: int = 400, code: str = "INVALID_UPLOAD") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


@dataclass(frozen=True)
class ValidatedUploadSummary:
    total_bytes: int
    total_pages: int
    file_count: int


def _validate_pdf_bytes(safe_name: str, data: bytes) -> int:
    header_window = data[:1024]
    if b"%PDF-" not in header_window:
        raise CloudUploadError(
            f"El archivo '{safe_name}' no tiene una firma PDF valida (%PDF-).",
            status_code=400,
            code="INVALID_FILE_TYPE",
        )
    try:
        from pypdf import PdfReader  # type: ignore[import-untyped]

        reader = PdfReader(io.BytesIO(data))
        if getattr(reader, "is_encrypted", False):
            try:
                decrypted = reader.decrypt("")
            except Exception as exc:
                raise CloudUploadError(
                    f"El PDF '{safe_name}' esta protegido con contrasena.",
                    status_code=400,
                    code="ENCRYPTED_PDF",
                ) from exc
            if not decrypted:
                raise CloudUploadError(
                    f"El PDF '{safe_name}' esta protegido con contrasena.",
                    status_code=400,
                    code="ENCRYPTED_PDF",
                )
        page_count = len(reader.pages)
    except CloudUploadError:
        raise
    except Exception as exc:
        raise CloudUploadError(
            f"El archivo '{safe_name}' no es un PDF valido o esta danado.",
            status_code=400,
            code="INVALID_FILE_TYPE",
        ) from exc

    if page_count <= 0:
        raise CloudUploadError(
            f"El PDF '{safe_name}' no contiene paginas.",
            status_code=400,
            code="EMPTY_FILE",
        )
    return page_count


def _validate_ooxml_zip(
    safe_name: str,
    data: bytes,
    *,
    required_entry: str,
    expected_label: str,
    max_uncompressed_bytes: int,
) -> list[str]:
    if not data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        raise CloudUploadError(
            f"El archivo '{safe_name}' no corresponde a un {expected_label} valido (firma ZIP invalida).",
            status_code=400,
            code="INVALID_FILE_TYPE",
        )
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            total_uncompressed = sum(max(0, int(info.file_size)) for info in infos)
            if total_uncompressed > max_uncompressed_bytes:
                raise CloudUploadError(
                    f"El archivo '{safe_name}' excede el tamano descomprimido permitido.",
                    status_code=413,
                    code="UPLOAD_TOO_LARGE",
                )
            names = [info.filename for info in infos]
            name_set = set(names)
            if "[Content_Types].xml" not in name_set or required_entry not in name_set:
                raise CloudUploadError(
                    f"El archivo '{safe_name}' no tiene estructura valida de {expected_label}.",
                    status_code=400,
                    code="INVALID_FILE_TYPE",
                )
            return names
    except CloudUploadError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise CloudUploadError(
            f"El archivo '{safe_name}' no es un {expected_label} valido o esta corrupto.",
            status_code=400,
            code="INVALID_FILE_TYPE",
        ) from exc


def _validate_pptx_bytes(safe_name: str, data: bytes, *, max_uncompressed_bytes: int) -> int:
    names = _validate_ooxml_zip(
        safe_name,
        data,
        required_entry="ppt/presentation.xml",
        expected_label="PPTX",
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    slide_count = sum(1 for name in names if _SLIDE_XML_RE.match(name))
    return max(1, slide_count)


def _validate_docx_bytes(safe_name: str, data: bytes, *, max_uncompressed_bytes: int) -> int:
    names = _validate_ooxml_zip(
        safe_name,
        data,
        required_entry="word/document.xml",
        expected_label="DOCX",
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        if "docProps/app.xml" in names:
            try:
                app_xml = zf.read("docProps/app.xml").decode("utf-8", errors="ignore")
                match = _DOCX_PAGES_RE.search(app_xml)
                if match:
                    pages = int(match.group(1))
                    if pages > 0:
                        return pages
            except (KeyError, ValueError, OSError, zipfile.BadZipFile):
                pass
        try:
            doc_xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
            plain = _DOCX_XML_TAGS_RE.sub(" ", doc_xml)
            plain_len = len(re.sub(r"\s+", " ", plain).strip())
            return max(1, math.ceil(plain_len / 2800))
        except (KeyError, ValueError, OSError, zipfile.BadZipFile):
            return 1


def _validate_plain_text_bytes(safe_name: str, data: bytes) -> int:
    for sig, label in _BINARY_SIGNATURES:
        if data.startswith(sig):
            raise CloudUploadError(
                f"El archivo '{safe_name}' contiene contenido binario ({label}) y no texto plano/Markdown.",
                status_code=400,
                code="INVALID_FILE_TYPE",
            )
    if data.startswith(b"MZ") and b"\x00" in data[:1024]:
        raise CloudUploadError(
            f"El archivo '{safe_name}' contiene un ejecutable binario y no texto plano/Markdown.",
            status_code=400,
            code="INVALID_FILE_TYPE",
        )
    if b"\x00" in data:
        raise CloudUploadError(
            f"El archivo '{safe_name}' contiene bytes nulos binarios y no es texto valido.",
            status_code=400,
            code="INVALID_FILE_TYPE",
        )
    try:
        decoded = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CloudUploadError(
            f"El archivo '{safe_name}' no es texto UTF-8 valido.",
            status_code=400,
            code="INVALID_FILE_TYPE",
        ) from exc

    if decoded:
        bad_ctrl = sum(
            1
            for ch in decoded[:8192]
            if ord(ch) < 32 and ch not in ("\n", "\r", "\t", "\f")
        )
        if bad_ctrl / max(1, min(len(decoded), 8192)) > 0.02:
            raise CloudUploadError(
                f"El archivo '{safe_name}' contiene caracteres de control binarios no validos.",
                status_code=400,
                code="INVALID_FILE_TYPE",
            )
    return max(1, math.ceil(len(decoded.strip()) / 3000))


def validate_cloud_upload_files(
    files: Sequence[tuple[str, bytes]],
    *,
    plan: str = "free",
) -> ValidatedUploadSummary:
    """Valida tamano total, limite de paginas por plan y tipo real de archivo en APP_MODE=cloud."""
    if not files:
        raise CloudUploadError("Debes adjuntar al menos un archivo.", status_code=400, code="EMPTY_UPLOAD")

    max_bytes = get_cloud_max_upload_bytes(plan)
    max_pages = get_cloud_max_pages(plan)
    max_mb = max_bytes / (1024 * 1024)
    plan_label = "Plus" if (plan or "").strip().lower() == "plus" else "Free"
    max_uncompressed = max_bytes * 10

    total_bytes = 0
    total_pages = 0

    for raw_name, data in files:
        safe_name = Path(raw_name or "apunte.txt").name or "apunte.txt"
        ext = Path(safe_name).suffix.lower()
        if ext not in ALLOWED_UPLOAD_EXTENSIONS:
            raise CloudUploadError(
                f"Formato no soportado '{ext}'. Usa PDF, PPTX, DOCX, MD o TXT.",
                status_code=400,
                code="UNSUPPORTED_EXTENSION",
            )
        if not data:
            raise CloudUploadError(
                f"El archivo '{safe_name}' esta vacio.",
                status_code=400,
                code="EMPTY_FILE",
            )

        total_bytes += len(data)
        if len(data) > max_bytes or total_bytes > max_bytes:
            raise CloudUploadError(
                f"El tamano de la subida supera el limite maximo del plan {plan_label} "
                f"({max_mb:.0f} MB / {max_pages} paginas).",
                status_code=413,
                code="UPLOAD_TOO_LARGE",
            )

        if ext == ".pdf":
            pages = _validate_pdf_bytes(safe_name, data)
        elif ext == ".pptx":
            pages = _validate_pptx_bytes(safe_name, data, max_uncompressed_bytes=max_uncompressed)
        elif ext == ".docx":
            pages = _validate_docx_bytes(safe_name, data, max_uncompressed_bytes=max_uncompressed)
        else:
            pages = _validate_plain_text_bytes(safe_name, data)

        total_pages += pages
        if total_pages > max_pages:
            raise CloudUploadError(
                f"El documento ({total_pages} paginas/diapositivas) supera el limite maximo del plan "
                f"{plan_label} ({max_pages} paginas / {max_mb:.0f} MB).",
                status_code=413,
                code="UPLOAD_PAGES_EXCEEDED",
            )

    return ValidatedUploadSummary(
        total_bytes=total_bytes,
        total_pages=total_pages,
        file_count=len(files),
    )


# ---------------- 4. Cola persistente de trabajos de ingesta (`ingest_jobs`) ----------------


class IngestJobOut(BaseModel):
    job_id: str
    id: str
    course_id: str | None = None
    status: IngestJobStatus
    progress_pct: int = Field(ge=0, le=100)
    stage_label: str = ""
    result: dict[str, Any] | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str


def _row_to_ingest_job(row: DbRowLike) -> IngestJobOut:
    parsed_result: dict[str, Any] | None = None
    if row["result_json"]:
        try:
            loaded = json.loads(row["result_json"])
            if isinstance(loaded, dict):
                parsed_result = loaded
        except json.JSONDecodeError:
            parsed_result = None
    job_id = str(row["id"])
    return IngestJobOut(
        job_id=job_id,
        id=job_id,
        course_id=str(row["course_id"]) if row["course_id"] is not None else None,
        status=row["status"],
        progress_pct=max(0, min(100, int(row["progress_pct"] or 0))),
        stage_label=str(row["stage_label"] or ""),
        result=parsed_result,
        error_message=str(row["error_message"]) if row["error_message"] is not None else None,
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


def create_ingest_job(
    conn: DbConnection,
    *,
    user_id: str,
    course_id: str | None = None,
    stage_label: str = "En cola para procesamiento...",
    progress_pct: int = 5,
    job_id: str | None = None,
) -> IngestJobOut:
    """Crea un trabajo persistente en `ingest_jobs` en estado 'queued'."""
    jid = job_id or f"job-{uuid.uuid4().hex}"
    now_iso = _utc_now_iso()
    pct = max(0, min(100, int(progress_pct)))
    conn.execute(
        """
        INSERT INTO ingest_jobs (
            id, user_id, course_id, status, progress_pct, stage_label,
            result_json, error_message, created_at, updated_at
        )
        VALUES (?, ?, ?, 'queued', ?, ?, NULL, NULL, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            course_id = excluded.course_id,
            status = excluded.status,
            progress_pct = excluded.progress_pct,
            stage_label = excluded.stage_label,
            updated_at = excluded.updated_at;
        """,
        (jid, user_id, course_id, pct, stage_label, now_iso, now_iso),
    )
    conn.commit()
    return IngestJobOut(
        job_id=jid,
        id=jid,
        course_id=course_id,
        status="queued",
        progress_pct=pct,
        stage_label=stage_label,
        result=None,
        error_message=None,
        created_at=now_iso,
        updated_at=now_iso,
    )


def update_ingest_job(
    conn: DbConnection,
    job_id: str,
    *,
    status: IngestJobStatus | None = None,
    course_id: str | None = None,
    progress_pct: int | None = None,
    stage_label: str | None = None,
    result: dict[str, Any] | None = None,
    error_message: str | None = None,
) -> None:
    """Actualiza estado, progreso y resultado de un trabajo existente en `ingest_jobs`."""
    updates: list[str] = ["updated_at = ?"]
    params: list[Any] = [_utc_now_iso()]

    if status is not None:
        updates.append("status = ?")
        params.append(status)
    if course_id is not None:
        updates.append("course_id = ?")
        params.append(course_id)
    if progress_pct is not None:
        updates.append("progress_pct = ?")
        params.append(max(0, min(100, int(progress_pct))))
    if stage_label is not None:
        updates.append("stage_label = ?")
        params.append(stage_label)
    if result is not None:
        updates.append("result_json = ?")
        params.append(json.dumps(result, ensure_ascii=False))
    if error_message is not None:
        updates.append("error_message = ?")
        params.append(error_message[:2000])

    params.append(job_id)
    conn.execute(
        f"UPDATE ingest_jobs SET {', '.join(updates)} WHERE id = ?;",
        tuple(params),
    )
    conn.commit()


def get_ingest_job(
    conn: DbConnection,
    job_id: str,
    *,
    user_id: str,
) -> IngestJobOut | None:
    """Obtiene un trabajo de ingesta aislado estrictamente por `user_id`."""
    row = conn.execute(
        """
        SELECT id, user_id, course_id, status, progress_pct, stage_label,
               result_json, error_message, created_at, updated_at
        FROM ingest_jobs
        WHERE id = ? AND user_id = ?;
        """,
        (job_id, user_id),
    ).fetchone()
    if row is None:
        return None
    return _row_to_ingest_job(row)
