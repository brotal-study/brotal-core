"""Capa de datos dual SQLite (local) <-> PostgreSQL/psycopg3 (cloud).

Contrato:
- En APP_MODE=local (o sin DATABASE_URL postgres) usa sqlite3 en ~/.brotal/brotal.db.
- En APP_MODE=cloud con DATABASE_URL=postgres(ql):// usa psycopg v3 + psycopg_pool.ConnectionPool.
- Traduce placeholders '?' -> '%s' en Postgres (respetando literales y comentarios SQL).
- Devuelve filas DbRow accesibles por nombre de columna (dict-like) y por indice posicional.
- Normaliza datetime/date de Postgres a ISO-8601 str para mantener paridad exacta con SQLite.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime
from types import TracebackType
from typing import Any, Literal, Self

from app.config import db_path, get_database_url, is_cloud_mode

logger = logging.getLogger(__name__)

DbDialect = Literal["sqlite", "postgres"]

_POOL_LOCK = threading.Lock()
_PG_POOL: Any = None
_PG_POOL_URL: str = ""


def _normalize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


class DbRow(dict[str, Any]):
    """Fila dict-like compatible con sqlite3.Row (acceso por nombre de columna e indice entero)."""

    def __init__(self, data: Mapping[str, Any] | Iterable[tuple[str, Any]] = ()) -> None:
        if isinstance(data, Mapping):
            normalized = {k: _normalize_value(v) for k, v in data.items()}
        else:
            normalized = {k: _normalize_value(v) for k, v in data}
        super().__init__(normalized)
        self._ordered_values: tuple[Any, ...] = tuple(self.values())

    def __setitem__(self, key: str, value: Any) -> None:
        super().__setitem__(key, _normalize_value(value))
        self._ordered_values = tuple(self.values())

    def __getitem__(self, key: str | int) -> Any:  # type: ignore[override]
        if isinstance(key, int):
            return self._ordered_values[key]
        return super().__getitem__(key)


def _wrap_row(raw: Any, description: Any) -> DbRow | None:
    if raw is None:
        return None
    if isinstance(raw, DbRow):
        return raw
    if isinstance(raw, sqlite3.Row):
        return DbRow(dict(raw))
    if isinstance(raw, Mapping):
        return DbRow(raw)
    if description:
        cols = [col[0] for col in description]
        return DbRow(zip(cols, raw, strict=False))
    return DbRow((str(i), val) for i, val in enumerate(raw))


def translate_sql_placeholders(sql: str, dialect: DbDialect) -> str:
    """Traduce placeholders '?' a '%s' para PostgreSQL evitando strings y comentarios SQL."""
    if dialect == "sqlite":
        return sql

    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Literal de texto '...' (con escape '')
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                if c == "%":
                    out.append("%%")
                else:
                    out.append(c)
                i += 1
                if c == "'":
                    if i < n and sql[i] == "'":
                        out.append("'")
                        i += 1
                    else:
                        break
            continue

        # Identificador entre comillas dobles "..." (con escape "")
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                if c == "%":
                    out.append("%%")
                else:
                    out.append(c)
                i += 1
                if c == '"':
                    if i < n and sql[i] == '"':
                        out.append('"')
                        i += 1
                    else:
                        break
            continue

        # Comentario de linea -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            out.append("--")
            i += 2
            while i < n:
                c = sql[i]
                out.append("%%" if c == "%" else c)
                i += 1
                if c == "\n":
                    break
            continue

        # Comentario de bloque /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            out.append("/*")
            i += 2
            while i < n:
                if sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    out.append("*/")
                    i += 2
                    break
                c = sql[i]
                out.append("%%" if c == "%" else c)
                i += 1
            continue

        if ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
        i += 1

    return "".join(out)


class DbCursor:
    """Cursor uniforme sobre sqlite3.Cursor y psycopg.Cursor que devuelve DbRow."""

    def __init__(self, raw_cursor: Any, dialect: DbDialect) -> None:
        self._raw = raw_cursor
        self._dialect = dialect

    @property
    def rowcount(self) -> int:
        return int(getattr(self._raw, "rowcount", -1))

    @property
    def lastrowid(self) -> int | None:
        return getattr(self._raw, "lastrowid", None)

    @property
    def description(self) -> Any:
        return getattr(self._raw, "description", None)

    def fetchone(self) -> DbRow | None:
        return _wrap_row(self._raw.fetchone(), self.description)

    def fetchall(self) -> list[DbRow]:
        rows = self._raw.fetchall()
        desc = self.description
        return [wrapped for r in rows if (wrapped := _wrap_row(r, desc)) is not None]

    def fetchmany(self, size: int | None = None) -> list[DbRow]:
        rows = self._raw.fetchmany() if size is None else self._raw.fetchmany(size)
        desc = self.description
        return [wrapped for r in rows if (wrapped := _wrap_row(r, desc)) is not None]

    def close(self) -> None:
        close_fn = getattr(self._raw, "close", None)
        if callable(close_fn):
            close_fn()

    def __iter__(self) -> Iterator[DbRow]:
        desc = self.description
        for r in self._raw:
            wrapped = _wrap_row(r, desc)
            if wrapped is not None:
                yield wrapped


class DbConnection:
    """Conexion uniforme sobre sqlite3 y psycopg3 (con soporte de pool)."""

    def __init__(
        self,
        raw_conn: Any,
        dialect: DbDialect,
        *,
        pool: Any = None,
    ) -> None:
        self._raw = raw_conn
        self._dialect: DbDialect = dialect
        self._pool = pool
        self._closed = False

    @property
    def dialect(self) -> DbDialect:
        return self._dialect

    @property
    def raw(self) -> Any:
        return self._raw

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> DbCursor:
        if self._dialect == "sqlite":
            if params is None:
                cur = self._raw.execute(sql)
            else:
                cur = self._raw.execute(sql, tuple(params))
            return DbCursor(cur, "sqlite")

        cur = self._raw.cursor()
        if params is None or len(params) == 0:
            cur.execute(sql)
        else:
            translated = translate_sql_placeholders(sql, "postgres")
            cur.execute(translated, tuple(params))
        return DbCursor(cur, "postgres")

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> DbCursor:
        rows_params = [tuple(p) for p in seq_of_params]
        if self._dialect == "sqlite":
            cur = self._raw.executemany(sql, rows_params)
            return DbCursor(cur, "sqlite")

        cur = self._raw.cursor()
        translated = translate_sql_placeholders(sql, "postgres")
        cur.executemany(translated, rows_params)
        return DbCursor(cur, "postgres")

    def executescript(self, script: str) -> None:
        if self._dialect == "sqlite":
            self._raw.executescript(script)
            return

        cur = self._raw.cursor()
        try:
            cur.execute(script)
        finally:
            close_fn = getattr(cur, "close", None)
            if callable(close_fn):
                close_fn()

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._pool is not None:
            self._pool.putconn(self._raw)
        else:
            self._raw.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()


def resolve_db_dialect() -> DbDialect:
    """Resuelve el motor activo: siempre 'sqlite' en modo local; 'postgres' en cloud con DATABASE_URL."""
    if is_cloud_mode():
        url = get_database_url().strip().lower()
        if url.startswith(("postgres://", "postgresql://")):
            return "postgres"
    return "sqlite"


def _get_or_create_pg_pool(database_url: str) -> Any:
    global _PG_POOL, _PG_POOL_URL
    with _POOL_LOCK:
        if _PG_POOL is not None and _PG_POOL_URL == database_url:
            return _PG_POOL
        if _PG_POOL is not None:
            try:
                _PG_POOL.close()
            except Exception:
                logger.warning("Failed to close previous PostgreSQL connection pool", exc_info=True)
            _PG_POOL = None
            _PG_POOL_URL = ""

        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ImportError as exc:
            raise RuntimeError(
                "PostgreSQL requiere dependencias cloud. Instala con: pip install -e '.[cloud]'"
            ) from exc

        _PG_POOL = ConnectionPool(
            conninfo=database_url,
            min_size=1,
            max_size=10,
            open=True,
            kwargs={"row_factory": dict_row},
        )
        _PG_POOL_URL = database_url
        return _PG_POOL


def close_db_pool() -> None:
    """Cierra limpiamente el pool de PostgreSQL si esta activo (no-op en SQLite)."""
    global _PG_POOL, _PG_POOL_URL
    with _POOL_LOCK:
        if _PG_POOL is not None:
            try:
                _PG_POOL.close()
            finally:
                _PG_POOL = None
                _PG_POOL_URL = ""


def open_sqlite_connection() -> DbConnection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(str(path), timeout=15.0, check_same_thread=False)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON;")
    raw.execute("PRAGMA busy_timeout = 15000;")
    return DbConnection(raw, "sqlite")


def open_connection() -> DbConnection:
    """Abre una conexion DbConnection usando SQLite (local) o psycopg3 pool (cloud+DATABASE_URL)."""
    dialect = resolve_db_dialect()
    if dialect == "postgres":
        pool = _get_or_create_pg_pool(get_database_url().strip())
        raw = pool.getconn()
        return DbConnection(raw, "postgres", pool=pool)
    return open_sqlite_connection()


def get_connection_dialect(conn: Any) -> DbDialect:
    """Infiere el dialecto de una conexion DbConnection o sqlite3.Connection cruda."""
    dialect = getattr(conn, "dialect", None)
    if dialect in ("sqlite", "postgres"):
        return dialect
    return "sqlite"


DbRowLike = DbRow | sqlite3.Row | Mapping[str, Any]
