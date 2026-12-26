"""Autenticacion multiusuario para Brotal Cloud (Supabase Auth JWT) con bypass en modo local.

Contrato:
- En APP_MODE=local: `get_current_user` devuelve siempre
  `CurrentUser(id="local", role="student", plan="local")` sin exigir token ni tocar la DB.
- En APP_MODE=cloud: valida el Bearer JWT de Supabase Auth localmente (JWKS via PyJWT o
  `SUPABASE_JWT_SECRET` HS256) sin llamadas externas por request, y auto-aprovisiona el
  registro en `users` y `user_profile` de forma idempotente.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from typing import Annotated, Any, Literal

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.config import (
    get_supabase_jwks_url,
    get_supabase_jwt_audience,
    get_supabase_jwt_secret,
    is_cloud_mode,
)
from app.db.adapter import DbConnection
from app.db.database import _connect, ensure_user_profile

UserRole = Literal["student", "teacher", "admin"]
UserPlan = Literal["local", "free", "plus"]

_ALLOWED_ASYMMETRIC_ALGS = frozenset({"RS256", "ES256", "ES384", "EdDSA"})
_JWKS_LOCK = threading.Lock()
_JWKS_CLIENTS: dict[str, Any] = {}

_bearer_scheme = HTTPBearer(auto_error=False)


class AuthError(Exception):
    """Error de autenticacion (token faltante, expirado, firma invalida o claims invalidos)."""


class AuthConfigError(Exception):
    """Error de configuracion del servidor cloud (faltan secretos/JWKS o libreria)."""


class CurrentUser(BaseModel):
    id: str
    email: str | None = None
    display_name: str = "Estudiante"
    role: UserRole = "student"
    plan: UserPlan = "local"
    plan_expires_at: str | None = None


LOCAL_USER = CurrentUser(id="local", role="student", plan="local")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + padding)
    except Exception as exc:
        raise AuthError("Invalid base64url segment in JWT") from exc


def _decode_json_segment(segment: str, label: str) -> dict[str, Any]:
    raw = _b64url_decode(segment)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise AuthError(f"Invalid JWT {label} JSON") from exc
    if not isinstance(parsed, dict):
        raise AuthError(f"JWT {label} must be a JSON object")
    return parsed


def _validate_time_and_audience_claims(
    payload: dict[str, Any],
    *,
    expected_aud: str,
    leeway_seconds: int = 30,
) -> None:
    now = time.time()

    exp = payload.get("exp")
    if exp is None:
        raise AuthError("JWT missing 'exp' claim")
    try:
        exp_val = float(exp)
    except (TypeError, ValueError) as exc:
        raise AuthError("Invalid 'exp' claim in JWT") from exc
    if now > exp_val + leeway_seconds:
        raise AuthError("JWT has expired")

    nbf = payload.get("nbf")
    if nbf is not None:
        try:
            nbf_val = float(nbf)
        except (TypeError, ValueError) as exc:
            raise AuthError("Invalid 'nbf' claim in JWT") from exc
        if now + leeway_seconds < nbf_val:
            raise AuthError("JWT is not yet valid")

    if expected_aud:
        aud = payload.get("aud")
        if isinstance(aud, str):
            aud_ok = aud == expected_aud
        elif isinstance(aud, list):
            aud_ok = expected_aud in aud
        else:
            aud_ok = False
        if not aud_ok:
            raise AuthError("Invalid JWT audience")


def _verify_hs256_stdlib(token: str, secret: str, *, expected_aud: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise AuthError("Malformed JWT")
    header_b64, payload_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    actual_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, actual_sig):
        raise AuthError("Invalid JWT signature")

    payload = _decode_json_segment(payload_b64, "payload")
    _validate_time_and_audience_claims(payload, expected_aud=expected_aud)
    return payload


def _get_jwks_client(jwks_url: str) -> Any:
    try:
        import jwt
    except ImportError as exc:
        raise AuthConfigError(
            "PyJWT[crypto] is required for JWKS verification. Install with: pip install -e '.[cloud]'"
        ) from exc

    with _JWKS_LOCK:
        client = _JWKS_CLIENTS.get(jwks_url)
        if client is None:
            client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=300)
            _JWKS_CLIENTS[jwks_url] = client
        return client


def clear_jwks_cache() -> None:
    """Limpia la cache en memoria de clientes JWKS (util en tests)."""
    with _JWKS_LOCK:
        _JWKS_CLIENTS.clear()


def verify_supabase_jwt(token: str) -> dict[str, Any]:
    """Verifica firma, expiracion y claims de un JWT de Supabase Auth (HS256 o JWKS)."""
    cleaned = token.strip()
    parts = cleaned.split(".")
    if len(parts) != 3 or any(not p for p in parts):
        raise AuthError("Malformed JWT")

    header = _decode_json_segment(parts[0], "header")
    alg = str(header.get("alg") or "").strip()
    if not alg or alg.lower() == "none":
        raise AuthError("Unsupported or missing JWT algorithm")

    jwt_secret = get_supabase_jwt_secret()
    jwks_url = get_supabase_jwks_url()
    expected_aud = get_supabase_jwt_audience()

    if not jwt_secret and not jwks_url:
        raise AuthConfigError(
            "Cloud authentication is not configured (set SUPABASE_JWT_SECRET or SUPABASE_JWKS_URL)."
        )

    if alg == "HS256":
        if not jwt_secret:
            raise AuthError("HS256 token rejected: SUPABASE_JWT_SECRET is not configured")
        try:
            import jwt as pyjwt
        except ImportError:
            payload = _verify_hs256_stdlib(cleaned, jwt_secret, expected_aud=expected_aud)
        else:
            decode_kwargs: dict[str, Any] = {
                "algorithms": ["HS256"],
                "leeway": 30,
                "options": {
                    "require": ["exp", "sub"],
                    "verify_aud": bool(expected_aud),
                },
            }
            if expected_aud:
                decode_kwargs["audience"] = expected_aud
            try:
                payload = pyjwt.decode(cleaned, jwt_secret, **decode_kwargs)
            except pyjwt.PyJWTError as exc:
                raise AuthError(f"Invalid JWT: {exc}") from exc
    elif alg in _ALLOWED_ASYMMETRIC_ALGS:
        if not jwks_url:
            raise AuthError(f"{alg} token rejected: SUPABASE_JWKS_URL is not configured")
        try:
            import jwt as pyjwt
        except ImportError as exc:
            raise AuthConfigError(
                "PyJWT[crypto] is required for JWKS verification. Install with: pip install -e '.[cloud]'"
            ) from exc

        jwk_client = _get_jwks_client(jwks_url)
        try:
            signing_key = jwk_client.get_signing_key_from_jwt(cleaned)
            decode_kwargs = {
                "algorithms": [alg],
                "leeway": 30,
                "options": {
                    "require": ["exp", "sub"],
                    "verify_aud": bool(expected_aud),
                },
            }
            if expected_aud:
                decode_kwargs["audience"] = expected_aud
            payload = pyjwt.decode(cleaned, signing_key.key, **decode_kwargs)
        except pyjwt.PyJWTError as exc:
            raise AuthError(f"Invalid JWT: {exc}") from exc
        except Exception as exc:
            raise AuthError(f"Failed to verify JWT against JWKS: {exc}") from exc
    else:
        raise AuthError(f"Unsupported JWT algorithm: {alg}")

    sub = str(payload.get("sub") or "").strip()
    if not sub or sub == "local":
        raise AuthError("Invalid 'sub' claim in JWT")
    return payload


def _extract_display_name(payload: dict[str, Any], email: str | None) -> str:
    user_meta = payload.get("user_metadata")
    if isinstance(user_meta, dict):
        for key in ("full_name", "name", "display_name"):
            raw = user_meta.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()[:80]
    if email and "@" in email:
        prefix = email.split("@", 1)[0].strip()
        if prefix:
            return prefix[:80]
    return "Estudiante"


def provision_user(
    conn: DbConnection,
    *,
    user_id: str,
    email: str | None = None,
    display_name: str = "Estudiante",
) -> CurrentUser:
    """Auto-aprovisiona idempotentemente `users` y `user_profile` para un usuario autenticado."""
    cleaned_name = (display_name or "Estudiante").strip()[:80] or "Estudiante"
    conn.execute(
        """
        INSERT INTO users (id, email, display_name, role, plan)
        VALUES (?, ?, ?, 'student', 'free')
        ON CONFLICT(id) DO UPDATE SET
            email = COALESCE(excluded.email, users.email);
        """,
        (user_id, email, cleaned_name),
    )
    ensure_user_profile(conn, user_id, display_name=cleaned_name)
    row = conn.execute(
        """
        SELECT id, email, display_name, role, plan, plan_expires_at
        FROM users
        WHERE id = ?;
        """,
        (user_id,),
    ).fetchone()
    conn.commit()
    assert row is not None
    return CurrentUser(
        id=str(row["id"]),
        email=str(row["email"]) if row["email"] is not None else None,
        display_name=str(row["display_name"] or cleaned_name),
        role=row["role"],
        plan=row["plan"],
        plan_expires_at=str(row["plan_expires_at"]) if row["plan_expires_at"] is not None else None,
    )


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)] = None,
) -> CurrentUser:
    """Dependencia FastAPI de usuario actual (bypass local / JWT Supabase en cloud)."""
    if not is_cloud_mode():
        return LOCAL_USER

    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = verify_supabase_jwt(credentials.credentials)
    except AuthConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    user_id = str(payload["sub"]).strip()
    raw_email = payload.get("email")
    email = str(raw_email).strip() if isinstance(raw_email, str) and raw_email.strip() else None
    display_name = _extract_display_name(payload, email)

    conn = _connect()
    try:
        return provision_user(conn, user_id=user_id, email=email, display_name=display_name)
    finally:
        conn.close()


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]
