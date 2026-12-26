"""Abstraccion dual de busqueda e indexacion de chunks de apuntes (ChunkSearchStore).

Contrato:
- En SQLite (APP_MODE=local o fallback local): mantiene la tabla virtual FTS5 `local_chunks_fts`
  aislada por `user_id` (con retrocompatibilidad para filas legacy sin `user_id` solo cuando
  `user_id == 'local'`).
- En PostgreSQL (APP_MODE=cloud + DATABASE_URL): usa la tabla `course_chunks` con columna
  generada `tsv tsvector` + indice GIN y consultas `plainto_tsquery('spanish', ...)`.
- Encapsula todas las operaciones de chunks usadas en ingest.py, pack_manager.py, courses.py y chat.py.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.db.adapter import DbDialect, get_connection_dialect

_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9áéíóúÁÉÍÓÚñÑ]+")


@dataclass(frozen=True, slots=True)
class ChunkRecord:
    source_file: str
    section_title: str
    content: str


def _extract_chunk_fields(chunk: Any) -> tuple[str, str, str]:
    if isinstance(chunk, Mapping):
        return (
            str(chunk.get("source_file", "")),
            str(chunk.get("section_title", "")),
            str(chunk.get("content", "")),
        )
    return (
        str(getattr(chunk, "source_file", "")),
        str(getattr(chunk, "section_title", "")),
        str(getattr(chunk, "content", "")),
    )


def _normalize_keys(course_keys: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for key in course_keys:
        k = str(key).strip()
        if k and k not in seen:
            seen.add(k)
            cleaned.append(k)
    return cleaned


class ChunkSearchStore:
    """Almacen de chunks multiusuario con backend SQLite FTS5 o PostgreSQL tsvector/GIN."""

    def __init__(self, conn: Any, dialect: DbDialect | None = None) -> None:
        self._conn = conn
        self._dialect: DbDialect = dialect or get_connection_dialect(conn)

    @property
    def dialect(self) -> DbDialect:
        return self._dialect

    def _sqlite_user_clause(self, user_id: str) -> tuple[str, list[Any]]:
        if user_id == "local":
            return "(user_id = ? OR user_id IS NULL OR user_id = '')", [user_id]
        return "user_id = ?", [user_id]

    def replace_chunks(
        self,
        *,
        user_id: str,
        course_id: str,
        course_keys: Sequence[str],
        chunks: Sequence[Any],
    ) -> int:
        """Reemplaza todos los chunks del usuario para un ramo y reindexa los nuevos."""
        keys = _normalize_keys([course_id, *course_keys])
        if keys:
            self.delete_course_chunks(user_id=user_id, course_keys=keys)

        table = "course_chunks" if self._dialect == "postgres" else "local_chunks_fts"
        for ch in chunks:
            source_file, section_title, content = _extract_chunk_fields(ch)
            self._conn.execute(
                f"""
                INSERT INTO {table} (user_id, course_id, source_file, section_title, content)
                VALUES (?, ?, ?, ?, ?);
                """,
                (user_id, course_id, source_file, section_title, content),
            )
        return len(chunks)

    def append_chunks(
        self,
        *,
        user_id: str,
        course_id: str,
        course_keys: Sequence[str],
        chunks: Sequence[Any],
    ) -> int:
        """Agrega chunks nuevos conservando archivos previos (reemplaza solo filenames repetidos)."""
        keys = _normalize_keys([course_id, *course_keys])
        if not keys:
            return 0
        key_placeholders = ",".join("?" for _ in keys)
        uploaded_files = sorted({_extract_chunk_fields(ch)[0] for ch in chunks})

        if self._dialect == "postgres":
            if uploaded_files:
                file_placeholders = ",".join("?" for _ in uploaded_files)
                self._conn.execute(
                    f"""
                    DELETE FROM course_chunks
                    WHERE user_id = ?
                      AND course_id IN ({key_placeholders})
                      AND source_file IN ({file_placeholders});
                    """,
                    (user_id, *keys, *uploaded_files),
                )
            for ch in chunks:
                source_file, section_title, content = _extract_chunk_fields(ch)
                self._conn.execute(
                    """
                    INSERT INTO course_chunks (user_id, course_id, source_file, section_title, content)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (user_id, course_id, source_file, section_title, content),
                )
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) AS total
                FROM course_chunks
                WHERE user_id = ? AND course_id IN ({key_placeholders});
                """,
                (user_id, *keys),
            ).fetchone()
            return int(row["total"]) if row else len(chunks)

        user_clause, user_params = self._sqlite_user_clause(user_id)
        if uploaded_files:
            file_placeholders = ",".join("?" for _ in uploaded_files)
            self._conn.execute(
                f"""
                DELETE FROM local_chunks_fts
                WHERE {user_clause}
                  AND course_id IN ({key_placeholders})
                  AND source_file IN ({file_placeholders});
                """,
                (*user_params, *keys, *uploaded_files),
            )
        for ch in chunks:
            source_file, section_title, content = _extract_chunk_fields(ch)
            self._conn.execute(
                """
                INSERT INTO local_chunks_fts (user_id, course_id, source_file, section_title, content)
                VALUES (?, ?, ?, ?, ?);
                """,
                (user_id, course_id, source_file, section_title, content),
            )
        row = self._conn.execute(
            f"""
            SELECT COUNT(*) AS total
            FROM local_chunks_fts
            WHERE {user_clause} AND course_id IN ({key_placeholders});
            """,
            (*user_params, *keys),
        ).fetchone()
        return int(row["total"]) if row else len(chunks)

    def search(
        self,
        *,
        user_id: str,
        course_keys: Sequence[str],
        query: str,
        limit: int = 3,
        fallback_limit: int = 2,
    ) -> list[ChunkRecord]:
        """Busca chunks relevantes del usuario en el ramo con fallback a los primeros chunks."""
        keys = _normalize_keys(course_keys)
        if not keys:
            return []
        key_placeholders = ",".join("?" for _ in keys)

        if self._dialect == "postgres":
            rows: list[Any] = []
            cleaned_query = (query or "").strip()
            if cleaned_query:
                rows = self._conn.execute(
                    f"""
                    SELECT source_file, section_title, content
                    FROM course_chunks
                    WHERE user_id = ?
                      AND course_id IN ({key_placeholders})
                      AND tsv @@ plainto_tsquery('spanish', ?)
                    ORDER BY ts_rank(tsv, plainto_tsquery('spanish', ?)) DESC, id ASC
                    LIMIT ?;
                    """,
                    (user_id, *keys, cleaned_query, cleaned_query, limit),
                ).fetchall()
            if not rows:
                rows = self._conn.execute(
                    f"""
                    SELECT source_file, section_title, content
                    FROM course_chunks
                    WHERE user_id = ?
                      AND course_id IN ({key_placeholders})
                    ORDER BY id ASC
                    LIMIT ?;
                    """,
                    (user_id, *keys, fallback_limit),
                ).fetchall()
            return [
                ChunkRecord(
                    source_file=str(r["source_file"]),
                    section_title=str(r["section_title"]),
                    content=str(r["content"]),
                )
                for r in rows
            ]

        user_clause, user_params = self._sqlite_user_clause(user_id)
        tokens = [w for w in _TOKEN_SPLIT_RE.split(query or "") if len(w) >= 3][:6]
        rows = []
        if tokens:
            fts_query = " OR ".join(f'"{t}"' for t in tokens)
            try:
                rows = self._conn.execute(
                    f"""
                    SELECT source_file, section_title, content
                    FROM local_chunks_fts
                    WHERE local_chunks_fts MATCH ?
                      AND {user_clause}
                      AND course_id IN ({key_placeholders})
                    LIMIT ?;
                    """,
                    (fts_query, *user_params, *keys, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []

        if not rows:
            rows = self._conn.execute(
                f"""
                SELECT source_file, section_title, content
                FROM local_chunks_fts
                WHERE {user_clause}
                  AND course_id IN ({key_placeholders})
                LIMIT ?;
                """,
                (*user_params, *keys, fallback_limit),
            ).fetchall()

        return [
            ChunkRecord(
                source_file=str(r["source_file"]),
                section_title=str(r["section_title"]),
                content=str(r["content"]),
            )
            for r in rows
        ]

    def list_files(
        self,
        *,
        user_id: str,
        course_keys: Sequence[str],
    ) -> list[dict[str, Any]]:
        """Lista los archivos unicos indexados para un ramo del usuario."""
        keys = _normalize_keys(course_keys)
        if not keys:
            return []
        key_placeholders = ",".join("?" for _ in keys)

        if self._dialect == "postgres":
            rows = self._conn.execute(
                f"""
                SELECT source_file AS filename,
                       COUNT(*) AS sections,
                       COALESCE(SUM(LENGTH(content)), 0) AS chars
                FROM course_chunks
                WHERE user_id = ? AND course_id IN ({key_placeholders})
                GROUP BY source_file
                ORDER BY MIN(id) ASC;
                """,
                (user_id, *keys),
            ).fetchall()
        else:
            user_clause, user_params = self._sqlite_user_clause(user_id)
            rows = self._conn.execute(
                f"""
                SELECT source_file AS filename,
                       COUNT(*) AS sections,
                       COALESCE(SUM(LENGTH(content)), 0) AS chars
                FROM local_chunks_fts
                WHERE {user_clause} AND course_id IN ({key_placeholders})
                GROUP BY source_file
                ORDER BY MIN(rowid) ASC;
                """,
                (*user_params, *keys),
            ).fetchall()

        return [
            {
                "filename": str(r["filename"]),
                "sections": int(r["sections"]),
                "chars": int(r["chars"]),
            }
            for r in rows
        ]

    def delete_file(
        self,
        *,
        user_id: str,
        course_keys: Sequence[str],
        filename: str,
    ) -> int:
        """Elimina los chunks de un archivo especifico del usuario y devuelve cuantos se borraron."""
        keys = _normalize_keys(course_keys)
        if not keys:
            return 0
        key_placeholders = ",".join("?" for _ in keys)

        if self._dialect == "postgres":
            cur = self._conn.execute(
                f"""
                DELETE FROM course_chunks
                WHERE user_id = ? AND course_id IN ({key_placeholders}) AND source_file = ?;
                """,
                (user_id, *keys, filename),
            )
            return max(0, cur.rowcount)

        user_clause, user_params = self._sqlite_user_clause(user_id)
        cur = self._conn.execute(
            f"""
            DELETE FROM local_chunks_fts
            WHERE {user_clause} AND course_id IN ({key_placeholders}) AND source_file = ?;
            """,
            (*user_params, *keys, filename),
        )
        return max(0, cur.rowcount)

    def delete_course_chunks(
        self,
        *,
        user_id: str,
        course_keys: Sequence[str],
    ) -> int:
        """Elimina todos los chunks de un ramo pertenecientes al usuario."""
        keys = _normalize_keys(course_keys)
        if not keys:
            return 0
        key_placeholders = ",".join("?" for _ in keys)

        if self._dialect == "postgres":
            cur = self._conn.execute(
                f"""
                DELETE FROM course_chunks
                WHERE user_id = ? AND course_id IN ({key_placeholders});
                """,
                (user_id, *keys),
            )
            return max(0, cur.rowcount)

        user_clause, user_params = self._sqlite_user_clause(user_id)
        cur = self._conn.execute(
            f"""
            DELETE FROM local_chunks_fts
            WHERE {user_clause} AND course_id IN ({key_placeholders});
            """,
            (*user_params, *keys),
        )
        return max(0, cur.rowcount)
