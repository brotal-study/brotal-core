-- Brotal schema multiusuario (SQLite local + migracion idempotente).
PRAGMA foreign_keys = ON;

-- 0. Usuarios (local usa id='local'; en Cloud se auto-aprovisiona desde JWT Supabase)
CREATE TABLE IF NOT EXISTS users (
  id                TEXT PRIMARY KEY,
  email             TEXT,
  display_name      TEXT NOT NULL DEFAULT 'Estudiante',
  role              TEXT NOT NULL DEFAULT 'student' CHECK (role IN ('student', 'teacher', 'admin')),
  plan              TEXT NOT NULL DEFAULT 'local'   CHECK (plan IN ('local', 'free', 'plus')),
  plan_expires_at   TEXT,
  plan_source       TEXT,
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_users_email ON users (email);

-- 1. Perfil de usuario (1 fila por user_id; id=1 conservado por retrocompatibilidad)
CREATE TABLE IF NOT EXISTS user_profile (
  user_id           TEXT PRIMARY KEY DEFAULT 'local',
  id                INTEGER NOT NULL DEFAULT 1,
  display_name      TEXT NOT NULL DEFAULT 'Estudiante',
  career_id         TEXT,                         -- NULL si es autodidacta
  curriculum_mode   TEXT NOT NULL DEFAULT 'realistic' CHECK (curriculum_mode IN ('realistic', 'free')),
  cooldown_mode     TEXT NOT NULL DEFAULT 'semester'  CHECK (cooldown_mode IN ('semester', 'urgency')),
  theme             TEXT NOT NULL DEFAULT 'dark'      CHECK (theme IN ('dark', 'light')),
  ai_provider       TEXT NOT NULL DEFAULT 'auto', -- auto | groq | gemini | ollama
  explanation_style TEXT NOT NULL DEFAULT 'narrative' CHECK (explanation_style IN ('narrative', 'direct', 'structured')),
  question_style    TEXT NOT NULL DEFAULT 'direct'    CHECK (question_style IN ('direct', 'scenario')),
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 2. Malla cargada por usuario (cache del CareerManifest o malla propia)
CREATE TABLE IF NOT EXISTS installed_careers (
  user_id           TEXT NOT NULL DEFAULT 'local',
  id                TEXT NOT NULL,
  manifest_json     TEXT NOT NULL,
  installed_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id, id)
);

-- 3. Ramos del usuario (conectados a malla o libres; llave compuesta para aislamiento)
CREATE TABLE IF NOT EXISTS courses (
  user_id           TEXT NOT NULL DEFAULT 'local',
  id                TEXT NOT NULL,                -- ej. "cl-pucv-inf2324-ccna1" o uuid local
  career_id         TEXT,                         -- NULL si es ramo libre
  course_code       TEXT,                         -- ej. "INF2324"
  title             TEXT NOT NULL,
  engine_type       TEXT NOT NULL DEFAULT 'concept_tree',
  dominant_language TEXT,                         -- ej. "java" | "sql" | "python" | "c" | "r" | "en" | "text"
  status            TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'passed', 'archived')),
  source_type       TEXT NOT NULL DEFAULT 'local'   CHECK (source_type IN ('pack', 'local')),
  pack_version      TEXT,
  created_year      INTEGER,
  updated_year      INTEGER,
  pack_metadata_json TEXT,
  updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id, id)
);

CREATE INDEX IF NOT EXISTS idx_courses_user_code ON courses (user_id, course_code);
CREATE INDEX IF NOT EXISTS idx_courses_user_career ON courses (user_id, career_id);

-- 4. Nodos del arbol de habilidades por usuario y ramo
CREATE TABLE IF NOT EXISTS course_nodes (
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

-- 5. Progreso pedagogico honesto (Retencion 0/3->3/3 vs Entrenamiento Reps/Best)
CREATE TABLE IF NOT EXISTS node_progress (
  user_id           TEXT NOT NULL DEFAULT 'local',
  course_id         TEXT NOT NULL,
  node_id           TEXT NOT NULL,
  mastery_level     INTEGER NOT NULL DEFAULT 0 CHECK (mastery_level BETWEEN 0 AND 3),
  next_review_at    TEXT,                         -- NULL si disponible para subir nivel
  training_reps     INTEGER NOT NULL DEFAULT 0,
  best_score        REAL NOT NULL DEFAULT 0,
  last_score        REAL,
  last_practiced_at TEXT,
  consecutive_fails INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (user_id, course_id, node_id),
  FOREIGN KEY (user_id, course_id, node_id) REFERENCES course_nodes(user_id, course_id, id) ON DELETE CASCADE
);

-- 6. Historial de intentos a ciegas (auditoria + futura analitica de patrones)
CREATE TABLE IF NOT EXISTS evaluation_attempts (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id           TEXT NOT NULL DEFAULT 'local',
  course_id         TEXT NOT NULL,
  node_id           TEXT NOT NULL,
  answers_json      TEXT NOT NULL,
  score             REAL NOT NULL,                -- 1.0 a 10.0
  passed            INTEGER NOT NULL,             -- 1 si score >= 7.0
  counted_mastery   INTEGER NOT NULL,             -- 1 si subio 0/3->3/3, 0 si fue entrenamiento en cooldown
  feedback_json     TEXT NOT NULL,
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_eval_attempts_user_course ON evaluation_attempts (user_id, course_id, node_id);

-- 7. Memoria acotada del Chat Tutor transversal por ramo
CREATE TABLE IF NOT EXISTS chat_messages (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id           TEXT NOT NULL DEFAULT 'local',
  course_id         TEXT NOT NULL,
  node_id           TEXT,                         -- contexto de pantalla actual
  role              TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
  content           TEXT NOT NULL,
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_user_course ON chat_messages (user_id, course_id, id);

-- 8. Indice local FTS5 de apuntes subidos por el usuario (BYOF, aislado por user_id)
CREATE VIRTUAL TABLE IF NOT EXISTS local_chunks_fts USING fts5(
  user_id UNINDEXED,
  course_id UNINDEXED,
  source_file,
  section_title,
  content
);

-- 9. Ruta de preparacion para examen por usuario y ramo (v1.1.2)
CREATE TABLE IF NOT EXISTS exam_routes (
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

-- 10. Animaciones explicativas auto-adaptativas por nodo (v1.2.2)
CREATE TABLE IF NOT EXISTS node_storyboards (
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

-- 11. Mini-video narrado en Modo Cine de 5 actos por nodo (v1.2.4)
CREATE TABLE IF NOT EXISTS node_cinema_reels (
  user_id           TEXT NOT NULL DEFAULT 'local',
  course_id         TEXT NOT NULL,
  node_id           TEXT NOT NULL,
  reel_json         TEXT NOT NULL,
  provider          TEXT NOT NULL DEFAULT 'local_fallback',
  updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id, course_id, node_id),
  FOREIGN KEY (user_id, course_id, node_id) REFERENCES course_nodes(user_id, course_id, id) ON DELETE CASCADE
);

-- 12. Registro exacto de eventos de uso IA y cuotas para auditoria y circuit breaker (Fase 2)
CREATE TABLE IF NOT EXISTS usage_events (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id           TEXT NOT NULL DEFAULT 'local',
  plan              TEXT NOT NULL DEFAULT 'free' CHECK (plan IN ('local', 'free', 'plus')),
  action            TEXT NOT NULL,
  course_id         TEXT,
  node_id           TEXT,
  provider          TEXT NOT NULL DEFAULT 'none',
  model             TEXT NOT NULL DEFAULT '',
  input_tokens      INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
  output_tokens     INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
  cost_microusd     INTEGER NOT NULL DEFAULT 0 CHECK (cost_microusd >= 0),
  quota_units       INTEGER NOT NULL DEFAULT 0 CHECK (quota_units >= 0),
  cache_hit         INTEGER NOT NULL DEFAULT 0 CHECK (cache_hit IN (0, 1)),
  degraded          INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0, 1)),
  usage_date        TEXT NOT NULL DEFAULT CURRENT_DATE,
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_usage_events_user_created ON usage_events (user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_usage_events_date_plan ON usage_events (usage_date, plan);

-- 13. Cuota semanal por usuario con lazy reset cada lunes y reserva atomica (Fase 2)
CREATE TABLE IF NOT EXISTS weekly_quota (
  user_id           TEXT NOT NULL,
  week_start_date   TEXT NOT NULL,
  units_used        INTEGER NOT NULL DEFAULT 0 CHECK (units_used >= 0),
  units_limit       INTEGER NOT NULL DEFAULT 100 CHECK (units_limit >= 0),
  microusd_used     INTEGER NOT NULL DEFAULT 0 CHECK (microusd_used >= 0),
  microusd_cap      INTEGER NOT NULL DEFAULT 100000 CHECK (microusd_cap >= 0),
  updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (user_id, week_start_date)
);

CREATE INDEX IF NOT EXISTS idx_weekly_quota_week ON weekly_quota (week_start_date);

-- 14. Catalogo compartido de Course Packs curados/comunitarios (Fase 3)
CREATE TABLE IF NOT EXISTS catalog_courses (
  id                TEXT PRIMARY KEY,
  career_id         TEXT,
  course_code       TEXT NOT NULL,
  title             TEXT NOT NULL,
  language          TEXT NOT NULL DEFAULT 'es',
  engine_type       TEXT NOT NULL DEFAULT 'concept_tree',
  pack_version      TEXT NOT NULL DEFAULT '1.0.0',
  created_year      INTEGER,
  updated_year      INTEGER,
  pack_metadata_json TEXT,
  pack_hash         TEXT NOT NULL DEFAULT '',
  curated           INTEGER NOT NULL DEFAULT 1 CHECK (curated IN (0, 1)),
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_catalog_courses_code ON catalog_courses (course_code);

-- 15. Nodos compartidos de Course Packs del catalogo (separados del estado privado del estudiante) (Fase 3)
CREATE TABLE IF NOT EXISTS catalog_nodes (
  course_id         TEXT NOT NULL,
  id                TEXT NOT NULL,
  position          INTEGER NOT NULL DEFAULT 0,
  parent_ids_json   TEXT NOT NULL DEFAULT '[]',
  branch            TEXT NOT NULL DEFAULT 'theory' CHECK (branch IN ('theory', 'practice')),
  block_label       TEXT,
  title             TEXT NOT NULL,
  summary           TEXT,
  story_script      TEXT,
  eval_prompts_json TEXT NOT NULL DEFAULT '[]',
  storyboard_json   TEXT,
  story_hash        TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (course_id, id),
  FOREIGN KEY (course_id) REFERENCES catalog_courses(id) ON DELETE CASCADE
);

-- 16. Artefactos base compartidos de packs (storyboard y cinema_reel) (Fase 3)
CREATE TABLE IF NOT EXISTS catalog_artifacts (
  course_id         TEXT NOT NULL,
  node_id           TEXT NOT NULL,
  artifact_type     TEXT NOT NULL CHECK (artifact_type IN ('storyboard', 'cinema_reel')),
  variant           TEXT NOT NULL DEFAULT '',
  payload_json      TEXT NOT NULL,
  provider          TEXT NOT NULL DEFAULT 'local_fallback',
  model             TEXT NOT NULL DEFAULT '',
  hit_count         INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (course_id, node_id, artifact_type),
  FOREIGN KEY (course_id, node_id) REFERENCES catalog_nodes(course_id, id) ON DELETE CASCADE
);

-- 17. Cache global deduplicada por content_hash (solo JSON educativo, sin PDF ni user_id) (Fase 3)
CREATE TABLE IF NOT EXISTS ai_artifact_cache (
  cache_key         TEXT PRIMARY KEY,
  artifact_type     TEXT NOT NULL,
  payload_json      TEXT NOT NULL,
  model             TEXT NOT NULL DEFAULT '',
  hit_count         INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_ai_artifact_cache_type ON ai_artifact_cache (artifact_type);

-- 18. Cola persistente de trabajos de ingesta asincrona aislados por user_id (Fase 3)
CREATE TABLE IF NOT EXISTS ingest_jobs (
  id                TEXT PRIMARY KEY,
  user_id           TEXT NOT NULL DEFAULT 'local',
  course_id         TEXT,
  status            TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed', 'failed')),
  progress_pct      INTEGER NOT NULL DEFAULT 0 CHECK (progress_pct BETWEEN 0 AND 100),
  stage_label       TEXT NOT NULL DEFAULT '',
  result_json       TEXT,
  error_message     TEXT,
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_ingest_jobs_user_created ON ingest_jobs (user_id, created_at);

-- 19. Registro idempotente de eventos de facturacion y activacion Plus (Fase 5)
CREATE TABLE IF NOT EXISTS billing_events (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id           TEXT NOT NULL,
  provider          TEXT NOT NULL,
  external_id       TEXT NOT NULL UNIQUE,
  kind              TEXT NOT NULL,
  amount_clp        INTEGER NOT NULL DEFAULT 0 CHECK (amount_clp >= 0),
  days_granted      INTEGER NOT NULL DEFAULT 0 CHECK (days_granted >= 0),
  raw_status        TEXT NOT NULL DEFAULT '',
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_billing_events_user_created ON billing_events (user_id, created_at);
