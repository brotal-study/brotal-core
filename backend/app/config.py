"""Rutas locales (~/.brotal/) y lectura/escritura segura de keys (v1.0).

Contrato:
- BROTAL_HOME (env, default ~/.brotal) contiene brotal.db, .env y tts_cache/.
- Las keys (GROQ_API_KEY, GEMINI_API_KEY, OLLAMA_URL, OLLAMA_MODEL) se leen de variables de entorno
  y de ~/.brotal/.env (o .env en la raiz si existe).
- Nunca exponer valores de keys por API: solo si estan configuradas (bool) y modelos activos.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal


def _resolve_repo_root() -> Path:
    env_root = os.environ.get("BROTAL_REPO_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "VERSION").is_file() or (candidate / "fixtures").is_dir():
        return candidate
    cwd = Path.cwd()
    for probe in (cwd, cwd.parent):
        if (probe / "VERSION").is_file() or (probe / "fixtures").is_dir():
            return probe
    return candidate


DEFAULT_BROTAL_HOME = Path.home() / ".brotal"
REPO_ROOT = _resolve_repo_root()
GITHUB_REPO = "brotal-study/brotal-core"

DEFAULT_APP_MODE: Literal["local", "cloud"] = "local"
VALID_APP_MODES: tuple[str, ...] = ("local", "cloud")
DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
)

DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
FALLBACK_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "llama3.2"

DEFAULT_CLOUD_FREE_WEEKLY_UNITS = 100
DEFAULT_CLOUD_PLUS_WEEKLY_UNITS = 700
DEFAULT_CLOUD_FREE_WEEKLY_MICROUSD_CAP = 100_000
DEFAULT_CLOUD_PLUS_WEEKLY_MICROUSD_CAP = 1_500_000
DEFAULT_CLOUD_DAILY_BUDGET_USD = 1.50
DEFAULT_CLOUD_QUOTA_TIMEZONE = "America/Santiago"
DEFAULT_CLOUD_MAX_STT_BYTES = 2 * 1024 * 1024
DEFAULT_CLOUD_MAX_STT_SECONDS = 45
DEFAULT_CLOUD_DEGRADED_GROQ_MODEL = "llama-3.1-8b-instant"
DEFAULT_CLOUD_DEGRADED_GEMINI_MODEL = "gemini-2.5-flash-lite"

DEFAULT_CLOUD_FREE_MAX_UPLOAD_BYTES = 5 * 1024 * 1024
DEFAULT_CLOUD_PLUS_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
DEFAULT_CLOUD_FREE_MAX_PAGES = 30
DEFAULT_CLOUD_PLUS_MAX_PAGES = 150

DEFAULT_R2_BUCKET = "brotal-tts-cache"
DEFAULT_R2_REGION = "auto"

DEFAULT_PLUS_PASS_DAYS = 30
DEFAULT_PLUS_PASS_PRICE_CLP = 5990
DEFAULT_PLUS_PASS_TITLE = "Brotal Cloud Plus — Pase 30 días"
DEFAULT_MP_API_BASE_URL = "https://api.mercadopago.com"


def version_file_path() -> Path:
    return REPO_ROOT / "VERSION"


def get_app_version() -> str:
    """Lee la version centralizada desde el archivo VERSION en la raiz del repo."""
    path = version_file_path()
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"
    cleaned = raw.splitlines()[0].strip() if raw else ""
    if cleaned.lower().startswith("v"):
        cleaned = cleaned[1:].strip()
    return cleaned or "0.0.0"


def brotal_home() -> Path:
    raw = os.environ.get("BROTAL_HOME")
    base = Path(raw).expanduser() if raw else DEFAULT_BROTAL_HOME
    base.mkdir(parents=True, exist_ok=True)
    return base


def db_path() -> Path:
    return brotal_home() / "brotal.db"


def dotenv_path() -> Path:
    return brotal_home() / ".env"


def version_cache_path() -> Path:
    return brotal_home() / "version_check.json"


def tts_cache_dir() -> Path:
    cache = brotal_home() / "tts_cache"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def legacy_tts_cache_dir() -> Path:
    return brotal_home() / "cache" / "tts"


def fixtures_dir() -> Path:
    return REPO_ROOT / "fixtures"


def _read_dotenv_keys() -> dict[str, str]:
    values: dict[str, str] = {}
    for candidate in (REPO_ROOT / ".env", dotenv_path()):
        if not candidate.is_file():
            continue
        try:
            for line in candidate.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                values[k.strip()] = v.strip().strip("'\"")
        except OSError:
            continue
    return values


def get_secret(key: str, default: str = "") -> str:
    """Obtiene una variable desde os.environ o desde ~/.brotal/.env (sin exponerla en endpoints)."""
    env_val = os.environ.get(key)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    dotenv_vals = _read_dotenv_keys()
    val = dotenv_vals.get(key, "").strip()
    return val if val else default


def write_dotenv_keys(updates: dict[str, str | None]) -> Path:
    """Actualiza ~/.brotal/.env y fija permisos 0600."""
    target = dotenv_path()
    existing: dict[str, str] = {}
    if target.is_file():
        try:
            for line in target.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                existing[k.strip()] = v.strip().strip("'\"")
        except OSError:
            existing = {}

    for k, v in updates.items():
        if v is None:
            continue
        cleaned = v.strip()
        if cleaned:
            existing[k] = cleaned
        else:
            existing.pop(k, None)

    lines = ["# Brotal local secrets (chmod 0600) — never commit this file"]
    for k, v in sorted(existing.items()):
        safe_val = v.replace("\n", " ").replace("\r", "")
        lines.append(f'{k}="{safe_val}"')

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def _has_env_or_dotenv(key: str, dotenv_vals: dict[str, str]) -> bool:
    val = os.environ.get(key)
    if val is not None:
        return bool(val.strip())
    return bool(dotenv_vals.get(key, "").strip())


def configured_providers() -> dict[str, bool]:
    """Devuelve solo booleanos indicando si cada proveedor tiene key/URL configurada."""
    dotenv_vals = _read_dotenv_keys()
    return {
        "groq": _has_env_or_dotenv("GROQ_API_KEY", dotenv_vals),
        "gemini": _has_env_or_dotenv("GEMINI_API_KEY", dotenv_vals),
        "ollama": _has_env_or_dotenv("OLLAMA_URL", dotenv_vals),
    }


def provider_models() -> dict[str, str]:
    """Modelos configurados por proveedor."""
    return {
        "groq": get_secret("GROQ_MODEL", DEFAULT_GROQ_MODEL),
        "gemini": get_secret("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
        "ollama": get_secret("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL),
        "ollama_url": get_secret("OLLAMA_URL", DEFAULT_OLLAMA_URL),
    }


def get_app_mode() -> Literal["local", "cloud"]:
    """Devuelve el modo de ejecucion activo ('local' por defecto o 'cloud')."""
    raw = get_secret("APP_MODE", DEFAULT_APP_MODE).strip().lower()
    if not raw or raw == "local":
        return "local"
    if raw == "cloud":
        return "cloud"
    raise ValueError(f"APP_MODE invalido: {raw!r}. Valores permitidos: 'local', 'cloud'.")


def is_cloud_mode() -> bool:
    """Retorna True solo cuando APP_MODE=cloud."""
    return get_app_mode() == "cloud"


def get_cors_origins() -> list[str]:
    """Obtiene los origenes CORS permitidos desde CORS_ORIGINS (CSV) o usa los defaults locales."""
    raw = get_secret("CORS_ORIGINS", "")
    if not raw:
        return list(DEFAULT_CORS_ORIGINS)
    origins: list[str] = []
    for item in raw.split(","):
        cleaned = item.strip()
        if not cleaned:
            continue
        if cleaned != "*":
            cleaned = cleaned.rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)
    return origins or list(DEFAULT_CORS_ORIGINS)


def get_database_url() -> str:
    """Devuelve DATABASE_URL si esta configurada (vacia en modo local SQLite)."""
    return get_secret("DATABASE_URL", "")


def get_supabase_jwt_secret() -> str:
    """Devuelve SUPABASE_JWT_SECRET para validacion simetrica HS256 de JWT en modo cloud."""
    return get_secret("SUPABASE_JWT_SECRET", "")


def get_supabase_jwks_url() -> str:
    """Devuelve la URL JWKS de Supabase Auth (explicitamente o derivada de SUPABASE_URL)."""
    explicit = get_secret("SUPABASE_JWKS_URL", "")
    if explicit:
        return explicit
    supabase_url = get_secret("SUPABASE_URL", "").rstrip("/")
    if supabase_url:
        return f"{supabase_url}/auth/v1/.well-known/jwks.json"
    return ""


def get_supabase_jwt_audience() -> str:
    """Devuelve la audiencia esperada del JWT (opcional; vacio permite default Supabase)."""
    return get_secret("SUPABASE_JWT_AUD", "")


def get_cloud_free_weekly_units() -> int:
    """Devuelve el limite semanal de unidades para usuarios Free en modo cloud."""
    raw = get_secret("CLOUD_FREE_WEEKLY_UNITS", "")
    if not raw:
        return DEFAULT_CLOUD_FREE_WEEKLY_UNITS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CLOUD_FREE_WEEKLY_UNITS


def get_cloud_plus_weekly_units() -> int:
    """Devuelve el limite semanal de unidades para usuarios Plus en modo cloud."""
    raw = get_secret("CLOUD_PLUS_WEEKLY_UNITS", "")
    if not raw:
        return DEFAULT_CLOUD_PLUS_WEEKLY_UNITS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CLOUD_PLUS_WEEKLY_UNITS


def get_cloud_free_weekly_microusd_cap() -> int:
    """Devuelve el tope semanal estimado en microUSD para usuarios Free (0 desactiva tope)."""
    raw = get_secret("CLOUD_FREE_WEEKLY_MICROUSD_CAP", "")
    if not raw:
        return DEFAULT_CLOUD_FREE_WEEKLY_MICROUSD_CAP
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CLOUD_FREE_WEEKLY_MICROUSD_CAP


def get_cloud_plus_weekly_microusd_cap() -> int:
    """Devuelve el tope semanal estimado en microUSD para usuarios Plus (0 desactiva tope)."""
    raw = get_secret("CLOUD_PLUS_WEEKLY_MICROUSD_CAP", "")
    if not raw:
        return DEFAULT_CLOUD_PLUS_WEEKLY_MICROUSD_CAP
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CLOUD_PLUS_WEEKLY_MICROUSD_CAP


def get_cloud_daily_budget_usd() -> float:
    """Devuelve el presupuesto diario global (USD) para generaciones Free en modo cloud."""
    raw = get_secret("CLOUD_DAILY_BUDGET_USD", "")
    if not raw:
        return DEFAULT_CLOUD_DAILY_BUDGET_USD
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_CLOUD_DAILY_BUDGET_USD


def get_cloud_quota_timezone() -> str:
    """Devuelve la zona horaria IANA usada para el corte semanal lunes y presupuesto diario."""
    return get_secret("CLOUD_QUOTA_TIMEZONE", DEFAULT_CLOUD_QUOTA_TIMEZONE)


def get_cloud_max_stt_bytes() -> int:
    """Devuelve el limite maximo en bytes para audio STT en modo cloud (default 2 MB)."""
    raw = get_secret("CLOUD_MAX_STT_BYTES", "")
    if not raw:
        return DEFAULT_CLOUD_MAX_STT_BYTES
    try:
        return max(1024, int(raw))
    except ValueError:
        return DEFAULT_CLOUD_MAX_STT_BYTES


def get_cloud_max_stt_seconds() -> int:
    """Devuelve la duracion maxima en segundos para audio STT en modo cloud (default 45 s)."""
    raw = get_secret("CLOUD_MAX_STT_SECONDS", "")
    if not raw:
        return DEFAULT_CLOUD_MAX_STT_SECONDS
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_CLOUD_MAX_STT_SECONDS


def get_cloud_degraded_groq_model() -> str:
    """Devuelve el modelo Groq economico usado cuando el circuit breaker entra en modo degradado."""
    return get_secret("CLOUD_DEGRADED_GROQ_MODEL", DEFAULT_CLOUD_DEGRADED_GROQ_MODEL)


def get_cloud_degraded_gemini_model() -> str:
    """Devuelve el modelo Gemini economico usado cuando el circuit breaker entra en modo degradado."""
    return get_secret("CLOUD_DEGRADED_GEMINI_MODEL", DEFAULT_CLOUD_DEGRADED_GEMINI_MODEL)


def get_cloud_max_upload_bytes(plan: str = "free") -> int:
    """Devuelve el limite maximo en bytes para subidas BYOF en modo cloud segun plan efectivo."""
    is_plus = (plan or "").strip().lower() == "plus"
    env_key = "CLOUD_PLUS_MAX_UPLOAD_BYTES" if is_plus else "CLOUD_FREE_MAX_UPLOAD_BYTES"
    default_val = DEFAULT_CLOUD_PLUS_MAX_UPLOAD_BYTES if is_plus else DEFAULT_CLOUD_FREE_MAX_UPLOAD_BYTES
    raw = get_secret(env_key, "")
    if not raw:
        return default_val
    try:
        return max(1024, int(raw))
    except ValueError:
        return default_val


def get_cloud_max_pages(plan: str = "free") -> int:
    """Devuelve el limite maximo de paginas/diapositivas para subidas BYOF en cloud segun plan."""
    is_plus = (plan or "").strip().lower() == "plus"
    env_key = "CLOUD_PLUS_MAX_PAGES" if is_plus else "CLOUD_FREE_MAX_PAGES"
    default_val = DEFAULT_CLOUD_PLUS_MAX_PAGES if is_plus else DEFAULT_CLOUD_FREE_MAX_PAGES
    raw = get_secret(env_key, "")
    if not raw:
        return default_val
    try:
        return max(1, int(raw))
    except ValueError:
        return default_val


def get_r2_endpoint() -> str:
    """Devuelve R2_ENDPOINT (URL S3-compatible de Cloudflare R2) si esta configurado."""
    return get_secret("R2_ENDPOINT", "").rstrip("/")


def get_r2_bucket() -> str:
    """Devuelve el nombre del bucket Cloudflare R2 para cache compartida de TTS."""
    return get_secret("R2_BUCKET", "") or get_secret("R2_BUCKET_NAME", DEFAULT_R2_BUCKET)


def get_r2_access_key_id() -> str:
    """Devuelve R2_ACCESS_KEY_ID para autenticacion S3-compatible en Cloudflare R2."""
    return get_secret("R2_ACCESS_KEY_ID", "")


def get_r2_secret_access_key() -> str:
    """Devuelve R2_SECRET_ACCESS_KEY para autenticacion S3-compatible en Cloudflare R2."""
    return get_secret("R2_SECRET_ACCESS_KEY", "")


def get_r2_public_url() -> str:
    """Devuelve R2_PUBLIC_URL (opcional) para servir audios publicos cacheados."""
    return get_secret("R2_PUBLIC_URL", "").rstrip("/")


def get_r2_region() -> str:
    """Devuelve R2_REGION (default 'auto' recomendado por Cloudflare R2)."""
    return get_secret("R2_REGION", DEFAULT_R2_REGION) or DEFAULT_R2_REGION


def get_cloud_tts_fallback_dir() -> str:
    """Devuelve CLOUD_TTS_FALLBACK_DIR (opcional; vacio usa directorio temporal del sistema)."""
    return get_secret("CLOUD_TTS_FALLBACK_DIR", "")


def get_mp_access_token() -> str:
    """Devuelve MP_ACCESS_TOKEN para crear preferencias y consultar pagos en Mercado Pago."""
    return get_secret("MP_ACCESS_TOKEN", "")


def get_mp_webhook_secret() -> str:
    """Devuelve MP_WEBHOOK_SECRET para verificar la firma HMAC de webhooks de Mercado Pago."""
    return get_secret("MP_WEBHOOK_SECRET", "")


def get_mp_api_base_url() -> str:
    """Devuelve la URL base de la API de Mercado Pago (override util para tests/proxy)."""
    return get_secret("MP_API_BASE_URL", DEFAULT_MP_API_BASE_URL).rstrip("/") or DEFAULT_MP_API_BASE_URL


def get_mp_use_sandbox() -> bool:
    """Devuelve True si MP_USE_SANDBOX=1/true para redirigir al sandbox_init_point de Mercado Pago."""
    return get_secret("MP_USE_SANDBOX", "").strip().lower() in ("1", "true", "yes", "on")


def get_plus_pass_price_clp() -> int:
    """Devuelve el precio entero en CLP del Pase Plus 30 dias (default 5990 CLP)."""
    raw = get_secret("MP_PLUS_30D_PRICE_CLP", "")
    if not raw:
        return DEFAULT_PLUS_PASS_PRICE_CLP
    try:
        return max(100, int(raw))
    except ValueError:
        return DEFAULT_PLUS_PASS_PRICE_CLP


def get_plus_pass_days() -> int:
    """Devuelve la cantidad de dias acreditados por el Pase Plus 30 dias (default 30)."""
    raw = get_secret("MP_PLUS_30D_DAYS", "")
    if not raw:
        return DEFAULT_PLUS_PASS_DAYS
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_PLUS_PASS_DAYS


def get_plus_pass_title() -> str:
    """Devuelve el titulo del item en Checkout Pro de Mercado Pago."""
    return get_secret("MP_PLUS_30D_TITLE", DEFAULT_PLUS_PASS_TITLE) or DEFAULT_PLUS_PASS_TITLE


def get_cloud_frontend_url() -> str:
    """Devuelve CLOUD_FRONTEND_URL para back_urls de checkout (fallback primer CORS_ORIGINS valido)."""
    explicit = get_secret("CLOUD_FRONTEND_URL", "").rstrip("/")
    if explicit:
        return explicit
    for origin in get_cors_origins():
        if origin and origin != "*":
            return origin.rstrip("/")
    return ""


def get_cloud_api_public_url() -> str:
    """Devuelve CLOUD_API_PUBLIC_URL (opcional) para construir notification_url de webhooks."""
    return get_secret("CLOUD_API_PUBLIC_URL", "").rstrip("/")


APP_MODE: Literal["local", "cloud"] = get_app_mode()
CORS_ORIGINS: list[str] = get_cors_origins()
DATABASE_URL: str = get_database_url()
