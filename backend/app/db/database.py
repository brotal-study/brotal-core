"""Capa de inicializacion, migraciones idempotentes y dependencia FastAPI get_conn.

Contrato:
- En APP_MODE=local (o sin DATABASE_URL postgres) usa SQLite en ~/.brotal/brotal.db sin login
  ni migraciones destructivas.
- En APP_MODE=cloud con DATABASE_URL=postgres(ql):// usa psycopg v3 + pool y schema_postgres.sql.
- init_db() es 100% idempotente: migra de forma segura DBs SQLite existentes a esquema multiusuario
  (user_id DEFAULT 'local' + llaves compuestas) y crea tablas/indices faltantes.
- get_conn() entrega un DbConnection listo para usar (asume que init_db() corrio en el lifespan).
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from app.db.adapter import DbConnection, close_db_pool, open_connection

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_POSTGRES_PATH = Path(__file__).with_name("schema_postgres.sql")


def _connect() -> DbConnection:
    return open_connection()


def _table_exists(conn: DbConnection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 AS ok FROM sqlite_master WHERE type = 'table' AND name = ?;",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: DbConnection, table_name: str) -> set[str]:
    return {
        str(row["name"])
        for row in conn.execute(f"PRAGMA table_info({table_name});").fetchall()
    }


def _table_pk_columns(conn: DbConnection, table_name: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
    pk_rows = [r for r in rows if int(r["pk"] or 0) > 0]
    pk_rows.sort(key=lambda r: int(r["pk"]))
    return [str(r["name"]) for r in pk_rows]


def _migrate_sqlite_user_profile(conn: DbConnection) -> None:
    if not _table_exists(conn, "user_profile"):
        return
    cols = _table_columns(conn, "user_profile")
    pk = _table_pk_columns(conn, "user_profile")
    if "user_id" in cols and pk == ["user_id"]:
        if "explanation_style" not in cols:
            conn.execute(
                "ALTER TABLE user_profile ADD COLUMN explanation_style TEXT NOT NULL DEFAULT 'narrative' "
                "CHECK (explanation_style IN ('narrative', 'direct', 'structured'));"
            )
        if "question_style" not in cols:
            conn.execute(
                "ALTER TABLE user_profile ADD COLUMN question_style TEXT NOT NULL DEFAULT 'direct' "
                "CHECK (question_style IN ('direct', 'scenario'));"
            )
        if "id" not in cols:
            conn.execute("ALTER TABLE user_profile ADD COLUMN id INTEGER NOT NULL DEFAULT 1;")
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    id_expr = "COALESCE(id, 1)" if "id" in cols else "1"
    exp_expr = "COALESCE(explanation_style, 'narrative')" if "explanation_style" in cols else "'narrative'"
    q_expr = "COALESCE(question_style, 'direct')" if "question_style" in cols else "'direct'"
    created_expr = "COALESCE(created_at, CURRENT_TIMESTAMP)" if "created_at" in cols else "CURRENT_TIMESTAMP"

    conn.execute("DROP TABLE IF EXISTS user_profile__v2;")
    conn.execute(
        """
        CREATE TABLE user_profile__v2 (
          user_id           TEXT PRIMARY KEY DEFAULT 'local',
          id                INTEGER NOT NULL DEFAULT 1,
          display_name      TEXT NOT NULL DEFAULT 'Estudiante',
          career_id         TEXT,
          curriculum_mode   TEXT NOT NULL DEFAULT 'realistic' CHECK (curriculum_mode IN ('realistic', 'free')),
          cooldown_mode     TEXT NOT NULL DEFAULT 'semester'  CHECK (cooldown_mode IN ('semester', 'urgency')),
          theme             TEXT NOT NULL DEFAULT 'dark'      CHECK (theme IN ('dark', 'light')),
          ai_provider       TEXT NOT NULL DEFAULT 'auto',
          explanation_style TEXT NOT NULL DEFAULT 'narrative' CHECK (explanation_style IN ('narrative', 'direct', 'structured')),
          question_style    TEXT NOT NULL DEFAULT 'direct'    CHECK (question_style IN ('direct', 'scenario')),
          created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO user_profile__v2 (
          user_id, id, display_name, career_id, curriculum_mode, cooldown_mode,
          theme, ai_provider, explanation_style, question_style, created_at
        )
        SELECT
          {user_id_expr},
          {id_expr},
          COALESCE(display_name, 'Estudiante'),
          career_id,
          COALESCE(curriculum_mode, 'realistic'),
          COALESCE(cooldown_mode, 'semester'),
          COALESCE(theme, 'dark'),
          COALESCE(ai_provider, 'auto'),
          {exp_expr},
          {q_expr},
          {created_expr}
        FROM user_profile;
        """
    )
    conn.execute("DROP TABLE user_profile;")
    conn.execute("ALTER TABLE user_profile__v2 RENAME TO user_profile;")


def _migrate_sqlite_installed_careers(conn: DbConnection) -> None:
    if not _table_exists(conn, "installed_careers"):
        return
    cols = _table_columns(conn, "installed_careers")
    pk = _table_pk_columns(conn, "installed_careers")
    if "user_id" in cols and pk == ["user_id", "id"]:
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    conn.execute("DROP TABLE IF EXISTS installed_careers__v2;")
    conn.execute(
        """
        CREATE TABLE installed_careers__v2 (
          user_id           TEXT NOT NULL DEFAULT 'local',
          id                TEXT NOT NULL,
          manifest_json     TEXT NOT NULL,
          installed_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (user_id, id)
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO installed_careers__v2 (user_id, id, manifest_json, installed_at)
        SELECT {user_id_expr}, id, manifest_json, COALESCE(installed_at, CURRENT_TIMESTAMP)
        FROM installed_careers;
        """
    )
    conn.execute("DROP TABLE installed_careers;")
    conn.execute("ALTER TABLE installed_careers__v2 RENAME TO installed_careers;")


def _migrate_sqlite_courses(conn: DbConnection) -> None:
    if not _table_exists(conn, "courses"):
        return
    cols = _table_columns(conn, "courses")
    pk = _table_pk_columns(conn, "courses")
    if "user_id" in cols and pk == ["user_id", "id"]:
        if "dominant_language" not in cols:
            conn.execute("ALTER TABLE courses ADD COLUMN dominant_language TEXT;")
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    dom_lang_expr = "dominant_language" if "dominant_language" in cols else "NULL"
    conn.execute("DROP TABLE IF EXISTS courses__v2;")
    conn.execute(
        """
        CREATE TABLE courses__v2 (
          user_id           TEXT NOT NULL DEFAULT 'local',
          id                TEXT NOT NULL,
          career_id         TEXT,
          course_code       TEXT,
          title             TEXT NOT NULL,
          engine_type       TEXT NOT NULL DEFAULT 'concept_tree',
          dominant_language TEXT,
          status            TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'passed', 'archived')),
          source_type       TEXT NOT NULL DEFAULT 'local'   CHECK (source_type IN ('pack', 'local')),
          pack_version      TEXT,
          created_year      INTEGER,
          updated_year      INTEGER,
          pack_metadata_json TEXT,
          updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (user_id, id)
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO courses__v2 (
          user_id, id, career_id, course_code, title, engine_type, dominant_language,
          status, source_type, pack_version, created_year, updated_year, pack_metadata_json, updated_at
        )
        SELECT
          {user_id_expr},
          id,
          career_id,
          course_code,
          title,
          COALESCE(engine_type, 'concept_tree'),
          {dom_lang_expr},
          COALESCE(status, 'pending'),
          COALESCE(source_type, 'local'),
          pack_version,
          created_year,
          updated_year,
          pack_metadata_json,
          COALESCE(updated_at, CURRENT_TIMESTAMP)
        FROM courses;
        """
    )
    conn.execute("DROP TABLE courses;")
    conn.execute("ALTER TABLE courses__v2 RENAME TO courses;")


def _migrate_sqlite_course_nodes(conn: DbConnection) -> None:
    if not _table_exists(conn, "course_nodes"):
        return
    cols = _table_columns(conn, "course_nodes")
    pk = _table_pk_columns(conn, "course_nodes")
    if "user_id" in cols and pk == ["user_id", "course_id", "id"]:
        if "position" not in cols:
            conn.execute("ALTER TABLE course_nodes ADD COLUMN position INTEGER NOT NULL DEFAULT 0;")
            conn.execute(
                """
                UPDATE course_nodes
                SET position = (
                    SELECT COUNT(*)
                    FROM course_nodes AS earlier
                    WHERE earlier.user_id = course_nodes.user_id
                      AND earlier.course_id = course_nodes.course_id
                      AND earlier.rowid < course_nodes.rowid
                );
                """
            )
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    pos_expr = (
        "COALESCE(position, 0)"
        if "position" in cols
        else f"ROW_NUMBER() OVER (PARTITION BY {user_id_expr}, course_id ORDER BY rowid ASC) - 1"
    )
    conn.execute("DROP TABLE IF EXISTS course_nodes__v2;")
    conn.execute(
        """
        CREATE TABLE course_nodes__v2 (
          user_id           TEXT NOT NULL DEFAULT 'local',
          id                TEXT NOT NULL,
          course_id         TEXT NOT NULL,
          position          INTEGER NOT NULL DEFAULT 0,
          parent_ids_json   TEXT NOT NULL DEFAULT '[]',
          branch            TEXT NOT NULL DEFAULT 'theory' CHECK (branch IN ('theory', 'practice')),
          block_label       TEXT,
          title             TEXT NOT NULL,
          summary           TEXT,
          story_script      TEXT,
          eval_prompts_json TEXT NOT NULL DEFAULT '[]',
          storyboard_json   TEXT,
          PRIMARY KEY (user_id, course_id, id),
          FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, id) ON DELETE CASCADE
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO course_nodes__v2 (
          user_id, id, course_id, position, parent_ids_json, branch, block_label,
          title, summary, story_script, eval_prompts_json, storyboard_json
        )
        SELECT
          {user_id_expr},
          id,
          course_id,
          {pos_expr},
          COALESCE(parent_ids_json, '[]'),
          COALESCE(branch, 'theory'),
          block_label,
          title,
          summary,
          story_script,
          COALESCE(eval_prompts_json, '[]'),
          storyboard_json
        FROM course_nodes;
        """
    )
    conn.execute("DROP TABLE course_nodes;")
    conn.execute("ALTER TABLE course_nodes__v2 RENAME TO course_nodes;")


def _migrate_sqlite_node_progress(conn: DbConnection) -> None:
    if not _table_exists(conn, "node_progress"):
        return
    cols = _table_columns(conn, "node_progress")
    pk = _table_pk_columns(conn, "node_progress")
    if "user_id" in cols and pk == ["user_id", "course_id", "node_id"]:
        if "consecutive_fails" not in cols:
            conn.execute(
                "ALTER TABLE node_progress ADD COLUMN consecutive_fails INTEGER NOT NULL DEFAULT 0;"
            )
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    fails_expr = "COALESCE(consecutive_fails, 0)" if "consecutive_fails" in cols else "0"
    conn.execute("DROP TABLE IF EXISTS node_progress__v2;")
    conn.execute(
        """
        CREATE TABLE node_progress__v2 (
          user_id           TEXT NOT NULL DEFAULT 'local',
          course_id         TEXT NOT NULL,
          node_id           TEXT NOT NULL,
          mastery_level     INTEGER NOT NULL DEFAULT 0 CHECK (mastery_level BETWEEN 0 AND 3),
          next_review_at    TEXT,
          training_reps     INTEGER NOT NULL DEFAULT 0,
          best_score        REAL NOT NULL DEFAULT 0,
          last_score        REAL,
          last_practiced_at TEXT,
          consecutive_fails INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (user_id, course_id, node_id),
          FOREIGN KEY (user_id, course_id, node_id) REFERENCES course_nodes(user_id, course_id, id) ON DELETE CASCADE
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO node_progress__v2 (
          user_id, course_id, node_id, mastery_level, next_review_at,
          training_reps, best_score, last_score, last_practiced_at, consecutive_fails
        )
        SELECT
          {user_id_expr},
          course_id,
          node_id,
          COALESCE(mastery_level, 0),
          next_review_at,
          COALESCE(training_reps, 0),
          COALESCE(best_score, 0),
          last_score,
          last_practiced_at,
          {fails_expr}
        FROM node_progress;
        """
    )
    conn.execute("DROP TABLE node_progress;")
    conn.execute("ALTER TABLE node_progress__v2 RENAME TO node_progress;")


def _migrate_sqlite_evaluation_attempts(conn: DbConnection) -> None:
    if not _table_exists(conn, "evaluation_attempts"):
        return
    cols = _table_columns(conn, "evaluation_attempts")
    if "user_id" not in cols:
        conn.execute(
            "ALTER TABLE evaluation_attempts ADD COLUMN user_id TEXT NOT NULL DEFAULT 'local';"
        )


def _migrate_sqlite_chat_messages(conn: DbConnection) -> None:
    if not _table_exists(conn, "chat_messages"):
        return
    cols = _table_columns(conn, "chat_messages")
    if "user_id" in cols:
        return

    conn.execute("DROP TABLE IF EXISTS chat_messages__v2;")
    conn.execute(
        """
        CREATE TABLE chat_messages__v2 (
          id                INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id           TEXT NOT NULL DEFAULT 'local',
          course_id         TEXT NOT NULL,
          node_id           TEXT,
          role              TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
          content           TEXT NOT NULL,
          created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, id) ON DELETE CASCADE
        );
        """
    )
    conn.execute(
        """
        INSERT INTO chat_messages__v2 (id, user_id, course_id, node_id, role, content, created_at)
        SELECT id, 'local', course_id, node_id, role, content, COALESCE(created_at, CURRENT_TIMESTAMP)
        FROM chat_messages;
        """
    )
    conn.execute("DROP TABLE chat_messages;")
    conn.execute("ALTER TABLE chat_messages__v2 RENAME TO chat_messages;")


def _migrate_sqlite_exam_routes(conn: DbConnection) -> None:
    if not _table_exists(conn, "exam_routes"):
        return
    cols = _table_columns(conn, "exam_routes")
    pk = _table_pk_columns(conn, "exam_routes")
    if "user_id" in cols and pk == ["user_id", "course_id"]:
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    conn.execute("DROP TABLE IF EXISTS exam_routes__v2;")
    conn.execute(
        """
        CREATE TABLE exam_routes__v2 (
          user_id           TEXT NOT NULL DEFAULT 'local',
          course_id         TEXT NOT NULL,
          exam_date         TEXT NOT NULL,
          hours_per_day     REAL NOT NULL DEFAULT 3.0,
          goal              TEXT NOT NULL DEFAULT '',
          exam_topics       TEXT NOT NULL DEFAULT '',
          route_json        TEXT NOT NULL,
          provider          TEXT NOT NULL DEFAULT 'local_fallback',
          updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (user_id, course_id),
          FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, id) ON DELETE CASCADE
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO exam_routes__v2 (
          user_id, course_id, exam_date, hours_per_day, goal, exam_topics, route_json, provider, updated_at
        )
        SELECT
          {user_id_expr},
          course_id,
          exam_date,
          COALESCE(hours_per_day, 3.0),
          COALESCE(goal, ''),
          COALESCE(exam_topics, ''),
          route_json,
          COALESCE(provider, 'local_fallback'),
          COALESCE(updated_at, CURRENT_TIMESTAMP)
        FROM exam_routes;
        """
    )
    conn.execute("DROP TABLE exam_routes;")
    conn.execute("ALTER TABLE exam_routes__v2 RENAME TO exam_routes;")


def _migrate_sqlite_node_storyboards(conn: DbConnection) -> None:
    if not _table_exists(conn, "node_storyboards"):
        return
    cols = _table_columns(conn, "node_storyboards")
    pk = _table_pk_columns(conn, "node_storyboards")
    if "user_id" in cols and pk == ["user_id", "course_id", "node_id"]:
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    conn.execute("DROP TABLE IF EXISTS node_storyboards__v2;")
    conn.execute(
        """
        CREATE TABLE node_storyboards__v2 (
          user_id           TEXT NOT NULL DEFAULT 'local',
          course_id         TEXT NOT NULL,
          node_id           TEXT NOT NULL,
          variant           TEXT NOT NULL,
          storyboard_json   TEXT NOT NULL,
          provider          TEXT NOT NULL DEFAULT 'local_fallback',
          updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (user_id, course_id, node_id),
          FOREIGN KEY (user_id, course_id, node_id) REFERENCES course_nodes(user_id, course_id, id) ON DELETE CASCADE
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO node_storyboards__v2 (
          user_id, course_id, node_id, variant, storyboard_json, provider, updated_at
        )
        SELECT
          {user_id_expr},
          course_id,
          node_id,
          variant,
          storyboard_json,
          COALESCE(provider, 'local_fallback'),
          COALESCE(updated_at, CURRENT_TIMESTAMP)
        FROM node_storyboards;
        """
    )
    conn.execute("DROP TABLE node_storyboards;")
    conn.execute("ALTER TABLE node_storyboards__v2 RENAME TO node_storyboards;")


def _migrate_sqlite_node_cinema_reels(conn: DbConnection) -> None:
    if not _table_exists(conn, "node_cinema_reels"):
        return
    cols = _table_columns(conn, "node_cinema_reels")
    pk = _table_pk_columns(conn, "node_cinema_reels")
    if "user_id" in cols and pk == ["user_id", "course_id", "node_id"]:
        return

    user_id_expr = "COALESCE(NULLIF(user_id, ''), 'local')" if "user_id" in cols else "'local'"
    conn.execute("DROP TABLE IF EXISTS node_cinema_reels__v2;")
    conn.execute(
        """
        CREATE TABLE node_cinema_reels__v2 (
          user_id           TEXT NOT NULL DEFAULT 'local',
          course_id         TEXT NOT NULL,
          node_id           TEXT NOT NULL,
          reel_json         TEXT NOT NULL,
          provider          TEXT NOT NULL DEFAULT 'local_fallback',
          updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (user_id, course_id, node_id),
          FOREIGN KEY (user_id, course_id, node_id) REFERENCES course_nodes(user_id, course_id, id) ON DELETE CASCADE
        );
        """
    )
    conn.execute(
        f"""
        INSERT INTO node_cinema_reels__v2 (
          user_id, course_id, node_id, reel_json, provider, updated_at
        )
        SELECT
          {user_id_expr},
          course_id,
          node_id,
          reel_json,
          COALESCE(provider, 'local_fallback'),
          COALESCE(updated_at, CURRENT_TIMESTAMP)
        FROM node_cinema_reels;
        """
    )
    conn.execute("DROP TABLE node_cinema_reels;")
    conn.execute("ALTER TABLE node_cinema_reels__v2 RENAME TO node_cinema_reels;")


def _migrate_sqlite_local_chunks_fts(conn: DbConnection) -> None:
    if not _table_exists(conn, "local_chunks_fts"):
        return
    cols = _table_columns(conn, "local_chunks_fts")
    if "user_id" in cols:
        return

    existing_rows = conn.execute(
        """
        SELECT course_id, source_file, section_title, content
        FROM local_chunks_fts
        ORDER BY rowid ASC;
        """
    ).fetchall()
    conn.execute("DROP TABLE local_chunks_fts;")
    conn.execute(
        """
        CREATE VIRTUAL TABLE local_chunks_fts USING fts5(
          user_id UNINDEXED,
          course_id UNINDEXED,
          source_file,
          section_title,
          content
        );
        """
    )
    for row in existing_rows:
        conn.execute(
            """
            INSERT INTO local_chunks_fts (user_id, course_id, source_file, section_title, content)
            VALUES ('local', ?, ?, ?, ?);
            """,
            (row["course_id"], row["source_file"], row["section_title"], row["content"]),
        )


def _migrate_sqlite_usage_events(conn: DbConnection) -> None:
    if not _table_exists(conn, "usage_events"):
        return
    cols = _table_columns(conn, "usage_events")
    additions: tuple[tuple[str, str], ...] = (
        ("user_id", "TEXT NOT NULL DEFAULT 'local'"),
        ("plan", "TEXT NOT NULL DEFAULT 'free'"),
        ("action", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("course_id", "TEXT"),
        ("node_id", "TEXT"),
        ("provider", "TEXT NOT NULL DEFAULT 'none'"),
        ("model", "TEXT NOT NULL DEFAULT ''"),
        ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("output_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("cost_microusd", "INTEGER NOT NULL DEFAULT 0"),
        ("quota_units", "INTEGER NOT NULL DEFAULT 0"),
        ("cache_hit", "INTEGER NOT NULL DEFAULT 0"),
        ("degraded", "INTEGER NOT NULL DEFAULT 0"),
        ("usage_date", "TEXT NOT NULL DEFAULT ''"),
    )
    for col_name, col_def in additions:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE usage_events ADD COLUMN {col_name} {col_def};")
    if "quota_units" not in cols and "units" in cols:
        conn.execute("UPDATE usage_events SET quota_units = COALESCE(units, 0);")
    if "usage_date" not in cols:
        conn.execute(
            """
            UPDATE usage_events
            SET usage_date = substr(COALESCE(NULLIF(created_at, ''), CURRENT_TIMESTAMP), 1, 10)
            WHERE usage_date = '';
            """
        )


def _migrate_sqlite_weekly_quota(conn: DbConnection) -> None:
    if not _table_exists(conn, "weekly_quota"):
        return
    cols = _table_columns(conn, "weekly_quota")
    if "units_used" not in cols:
        conn.execute("ALTER TABLE weekly_quota ADD COLUMN units_used INTEGER NOT NULL DEFAULT 0;")
    if "units_limit" not in cols:
        conn.execute("ALTER TABLE weekly_quota ADD COLUMN units_limit INTEGER NOT NULL DEFAULT 100;")
    if "microusd_used" not in cols:
        conn.execute("ALTER TABLE weekly_quota ADD COLUMN microusd_used INTEGER NOT NULL DEFAULT 0;")
    if "microusd_cap" not in cols:
        conn.execute("ALTER TABLE weekly_quota ADD COLUMN microusd_cap INTEGER NOT NULL DEFAULT 100000;")
    if "updated_at" not in cols:
        conn.execute("ALTER TABLE weekly_quota ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';")
        conn.execute(
            "UPDATE weekly_quota SET updated_at = CURRENT_TIMESTAMP WHERE updated_at = '';"
        )


def _migrate_sqlite_phase3_tables(conn: DbConnection) -> None:
    """Migra de forma idempotente columnas faltantes en tablas Fase 3 si ya existian en SQLite."""
    if _table_exists(conn, "catalog_courses"):
        cols = _table_columns(conn, "catalog_courses")
        additions: tuple[tuple[str, str], ...] = (
            ("career_id", "TEXT"),
            ("language", "TEXT NOT NULL DEFAULT 'es'"),
            ("engine_type", "TEXT NOT NULL DEFAULT 'concept_tree'"),
            ("pack_version", "TEXT NOT NULL DEFAULT '1.0.0'"),
            ("created_year", "INTEGER"),
            ("updated_year", "INTEGER"),
            ("pack_metadata_json", "TEXT"),
            ("pack_hash", "TEXT NOT NULL DEFAULT ''"),
            ("curated", "INTEGER NOT NULL DEFAULT 1"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        )
        for col_name, col_def in additions:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE catalog_courses ADD COLUMN {col_name} {col_def};")
        if "created_at" not in cols:
            conn.execute("UPDATE catalog_courses SET created_at = CURRENT_TIMESTAMP WHERE created_at = '';")
        if "updated_at" not in cols:
            conn.execute("UPDATE catalog_courses SET updated_at = CURRENT_TIMESTAMP WHERE updated_at = '';")

    if _table_exists(conn, "catalog_nodes"):
        cols = _table_columns(conn, "catalog_nodes")
        additions = (
            ("position", "INTEGER NOT NULL DEFAULT 0"),
            ("parent_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("branch", "TEXT NOT NULL DEFAULT 'theory'"),
            ("block_label", "TEXT"),
            ("summary", "TEXT"),
            ("story_script", "TEXT"),
            ("eval_prompts_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("storyboard_json", "TEXT"),
            ("story_hash", "TEXT NOT NULL DEFAULT ''"),
        )
        for col_name, col_def in additions:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE catalog_nodes ADD COLUMN {col_name} {col_def};")

    if _table_exists(conn, "catalog_artifacts"):
        cols = _table_columns(conn, "catalog_artifacts")
        additions = (
            ("variant", "TEXT NOT NULL DEFAULT ''"),
            ("provider", "TEXT NOT NULL DEFAULT 'local_fallback'"),
            ("model", "TEXT NOT NULL DEFAULT ''"),
            ("hit_count", "INTEGER NOT NULL DEFAULT 0"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        )
        for col_name, col_def in additions:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE catalog_artifacts ADD COLUMN {col_name} {col_def};")
        if "created_at" not in cols:
            conn.execute("UPDATE catalog_artifacts SET created_at = CURRENT_TIMESTAMP WHERE created_at = '';")
        if "updated_at" not in cols:
            conn.execute("UPDATE catalog_artifacts SET updated_at = CURRENT_TIMESTAMP WHERE updated_at = '';")

    if _table_exists(conn, "ai_artifact_cache"):
        cols = _table_columns(conn, "ai_artifact_cache")
        additions = (
            ("artifact_type", "TEXT NOT NULL DEFAULT 'ingest_tree'"),
            ("model", "TEXT NOT NULL DEFAULT ''"),
            ("hit_count", "INTEGER NOT NULL DEFAULT 0"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
        )
        for col_name, col_def in additions:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE ai_artifact_cache ADD COLUMN {col_name} {col_def};")
        if "created_at" not in cols:
            conn.execute("UPDATE ai_artifact_cache SET created_at = CURRENT_TIMESTAMP WHERE created_at = '';")

    if _table_exists(conn, "ingest_jobs"):
        cols = _table_columns(conn, "ingest_jobs")
        additions = (
            ("user_id", "TEXT NOT NULL DEFAULT 'local'"),
            ("course_id", "TEXT"),
            ("status", "TEXT NOT NULL DEFAULT 'queued'"),
            ("progress_pct", "INTEGER NOT NULL DEFAULT 0"),
            ("stage_label", "TEXT NOT NULL DEFAULT ''"),
            ("result_json", "TEXT"),
            ("error_message", "TEXT"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        )
        for col_name, col_def in additions:
            if col_name not in cols:
                conn.execute(f"ALTER TABLE ingest_jobs ADD COLUMN {col_name} {col_def};")
        if "created_at" not in cols:
            conn.execute("UPDATE ingest_jobs SET created_at = CURRENT_TIMESTAMP WHERE created_at = '';")
        if "updated_at" not in cols:
            conn.execute("UPDATE ingest_jobs SET updated_at = CURRENT_TIMESTAMP WHERE updated_at = '';")


def _table_has_unique_index_on(conn: DbConnection, table_name: str, column_name: str) -> bool:
    for idx in conn.execute(f"PRAGMA index_list({table_name});").fetchall():
        if not int(idx["unique"] or 0):
            continue
        idx_name = str(idx["name"]).replace('"', '""')
        cols = [
            str(r["name"])
            for r in conn.execute(f'PRAGMA index_info("{idx_name}");').fetchall()
        ]
        if cols == [column_name]:
            return True
    return False


def _migrate_sqlite_billing_events(conn: DbConnection) -> None:
    """Migra de forma idempotente columnas e indice unico de billing_events si ya existia en SQLite."""
    if not _table_exists(conn, "billing_events"):
        return
    cols = _table_columns(conn, "billing_events")
    additions: tuple[tuple[str, str], ...] = (
        ("user_id", "TEXT NOT NULL DEFAULT ''"),
        ("provider", "TEXT NOT NULL DEFAULT 'manual'"),
        ("external_id", "TEXT NOT NULL DEFAULT ''"),
        ("kind", "TEXT NOT NULL DEFAULT 'manual_grant'"),
        ("amount_clp", "INTEGER NOT NULL DEFAULT 0"),
        ("days_granted", "INTEGER NOT NULL DEFAULT 0"),
        ("raw_status", "TEXT NOT NULL DEFAULT ''"),
        ("created_at", "TEXT NOT NULL DEFAULT ''"),
    )
    for col_name, col_def in additions:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE billing_events ADD COLUMN {col_name} {col_def};")
    if "created_at" not in cols:
        conn.execute(
            "UPDATE billing_events SET created_at = CURRENT_TIMESTAMP WHERE created_at = '';"
        )
    if not _table_has_unique_index_on(conn, "billing_events", "external_id"):
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_billing_events_external_id "
            "ON billing_events (external_id);"
        )


def _migrate_postgres_quota_tables(conn: DbConnection) -> None:
    """Asegura columnas e indices de usage_events y weekly_quota de forma idempotente en PostgreSQL."""
    conn.execute(
        """
        ALTER TABLE usage_events
            ADD COLUMN IF NOT EXISTS plan TEXT NOT NULL DEFAULT 'free',
            ADD COLUMN IF NOT EXISTS course_id TEXT,
            ADD COLUMN IF NOT EXISTS node_id TEXT,
            ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'none',
            ADD COLUMN IF NOT EXISTS model TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS input_tokens INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS output_tokens INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS cost_microusd BIGINT NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS quota_units INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS cache_hit INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS degraded INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS usage_date TEXT NOT NULL DEFAULT TO_CHAR(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD');
        """
    )
    conn.execute(
        """
        ALTER TABLE weekly_quota
            ADD COLUMN IF NOT EXISTS units_used INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS units_limit INTEGER NOT NULL DEFAULT 100,
            ADD COLUMN IF NOT EXISTS microusd_used BIGINT NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS microusd_cap BIGINT NOT NULL DEFAULT 100000,
            ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )


def _migrate_postgres_phase3_tables(conn: DbConnection) -> None:
    """Asegura columnas de catalog_*, ai_artifact_cache e ingest_jobs de forma idempotente en PostgreSQL."""
    conn.execute(
        """
        ALTER TABLE catalog_courses
            ADD COLUMN IF NOT EXISTS career_id TEXT,
            ADD COLUMN IF NOT EXISTS language TEXT NOT NULL DEFAULT 'es',
            ADD COLUMN IF NOT EXISTS engine_type TEXT NOT NULL DEFAULT 'concept_tree',
            ADD COLUMN IF NOT EXISTS pack_version TEXT NOT NULL DEFAULT '1.0.0',
            ADD COLUMN IF NOT EXISTS created_year INTEGER,
            ADD COLUMN IF NOT EXISTS updated_year INTEGER,
            ADD COLUMN IF NOT EXISTS pack_metadata_json TEXT,
            ADD COLUMN IF NOT EXISTS pack_hash TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS curated INTEGER NOT NULL DEFAULT 1,
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )
    conn.execute(
        """
        ALTER TABLE catalog_nodes
            ADD COLUMN IF NOT EXISTS position INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS parent_ids_json TEXT NOT NULL DEFAULT '[]',
            ADD COLUMN IF NOT EXISTS branch TEXT NOT NULL DEFAULT 'theory',
            ADD COLUMN IF NOT EXISTS block_label TEXT,
            ADD COLUMN IF NOT EXISTS summary TEXT,
            ADD COLUMN IF NOT EXISTS story_script TEXT,
            ADD COLUMN IF NOT EXISTS eval_prompts_json TEXT NOT NULL DEFAULT '[]',
            ADD COLUMN IF NOT EXISTS storyboard_json TEXT,
            ADD COLUMN IF NOT EXISTS story_hash TEXT NOT NULL DEFAULT '';
        """
    )
    conn.execute(
        """
        ALTER TABLE catalog_artifacts
            ADD COLUMN IF NOT EXISTS variant TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'local_fallback',
            ADD COLUMN IF NOT EXISTS model TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS hit_count INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )
    conn.execute(
        """
        ALTER TABLE ai_artifact_cache
            ADD COLUMN IF NOT EXISTS artifact_type TEXT NOT NULL DEFAULT 'ingest_tree',
            ADD COLUMN IF NOT EXISTS model TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS hit_count INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )
    conn.execute(
        """
        ALTER TABLE ingest_jobs
            ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'local',
            ADD COLUMN IF NOT EXISTS course_id TEXT,
            ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'queued',
            ADD COLUMN IF NOT EXISTS progress_pct INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS stage_label TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS result_json TEXT,
            ADD COLUMN IF NOT EXISTS error_message TEXT,
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )


def _migrate_postgres_billing_events(conn: DbConnection) -> None:
    """Asegura columnas e indices de billing_events de forma idempotente en PostgreSQL."""
    conn.execute(
        """
        ALTER TABLE billing_events
            ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'manual',
            ADD COLUMN IF NOT EXISTS external_id TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'manual_grant',
            ADD COLUMN IF NOT EXISTS amount_clp INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS days_granted INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS raw_status TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_billing_events_external_id "
        "ON billing_events (external_id);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_billing_events_user_created "
        "ON billing_events (user_id, created_at);"
    )


def _migrate_sqlite_multitenant(conn: DbConnection) -> None:
    """Migra de forma no destructiva e idempotente cualquier tabla SQLite legacy al esquema multiusuario."""
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        _migrate_sqlite_user_profile(conn)
        _migrate_sqlite_installed_careers(conn)
        _migrate_sqlite_courses(conn)
        _migrate_sqlite_course_nodes(conn)
        _migrate_sqlite_node_progress(conn)
        _migrate_sqlite_evaluation_attempts(conn)
        _migrate_sqlite_chat_messages(conn)
        _migrate_sqlite_exam_routes(conn)
        _migrate_sqlite_node_storyboards(conn)
        _migrate_sqlite_node_cinema_reels(conn)
        _migrate_sqlite_local_chunks_fts(conn)
        _migrate_sqlite_usage_events(conn)
        _migrate_sqlite_weekly_quota(conn)
        _migrate_sqlite_phase3_tables(conn)
        _migrate_sqlite_billing_events(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def ensure_user_profile(
    conn: DbConnection,
    user_id: str = "local",
    *,
    display_name: str = "Estudiante",
) -> None:
    """Asegura de forma idempotente que exista una fila en user_profile para user_id."""
    conn.execute(
        """
        INSERT INTO user_profile (user_id, id, display_name)
        VALUES (?, 1, ?)
        ON CONFLICT(user_id) DO NOTHING;
        """,
        (user_id, display_name or "Estudiante"),
    )


def init_db() -> None:
    conn = _connect()
    try:
        if conn.dialect == "postgres":
            # Serializa DDL entre multiples workers uvicorn al arrancar en produccion
            conn.execute("SELECT pg_advisory_xact_lock(728391045);")
            conn.executescript(SCHEMA_POSTGRES_PATH.read_text(encoding="utf-8"))
            _migrate_postgres_quota_tables(conn)
            _migrate_postgres_phase3_tables(conn)
            _migrate_postgres_billing_events(conn)
            conn.commit()
            return

        # 1. Migrar tablas legacy ANTES de ejecutar indices sobre user_id en schema.sql
        _migrate_sqlite_multitenant(conn)

        # 2. Crear tablas e indices faltantes de forma idempotente
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.execute("PRAGMA foreign_keys = ON;")

        # 3. Sembrar usuario y perfil por defecto 'local' (sin INSERT OR IGNORE)
        conn.execute(
            """
            INSERT INTO users (id, email, display_name, role, plan)
            VALUES ('local', NULL, 'Estudiante', 'student', 'local')
            ON CONFLICT(id) DO NOTHING;
            """
        )
        ensure_user_profile(conn, "local")
        conn.commit()
    finally:
        conn.close()


def get_conn() -> Iterator[DbConnection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


__all__ = [
    "SCHEMA_PATH",
    "SCHEMA_POSTGRES_PATH",
    "DbConnection",
    "_connect",
    "close_db_pool",
    "ensure_user_profile",
    "get_conn",
    "init_db",
]
