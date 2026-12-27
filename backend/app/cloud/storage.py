"""Abstraccion de almacenamiento multimedia (TTS .mp3 + .timings.json) para Local y Cloud/R2 (Fase 3).

Contrato:
- En APP_MODE=local: `LocalDiskMediaCache` usa `~/.brotal/tts_cache/` (100 % disco local, sin boto3 ni red).
- En APP_MODE=cloud:
  - Si `R2_ENDPOINT` esta configurado y `boto3` esta disponible: `R2MediaCache` usa Cloudflare R2
    via API S3-compatible compartiendo `tts/{sha256(voice + texto)}.mp3` y `.timings.json` entre
    todos los usuarios a costo $0.
  - Si `R2_ENDPOINT` no esta configurado (o falta `boto3`): `CloudTempMediaCache` usa un directorio
    temporal compartido como fallback seguro.
"""
from __future__ import annotations

import hashlib
import logging
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Protocol

from app.config import (
    get_cloud_tts_fallback_dir,
    get_r2_access_key_id,
    get_r2_bucket,
    get_r2_endpoint,
    get_r2_public_url,
    get_r2_region,
    get_r2_secret_access_key,
    is_cloud_mode,
    tts_cache_dir,
)

logger = logging.getLogger(__name__)

_R2_CLIENT_LOCK = threading.Lock()
_R2_CLIENTS: dict[tuple[str, str, str, str], Any] = {}


def compute_cloud_tts_hash(voice: str, text: str) -> str:
    """Calcula sha256(voice + texto) determinista para claves compartidas en Cloud/R2."""
    payload = f"{(voice or '').strip()}::{(text or '').strip()}".encode()
    return hashlib.sha256(payload).hexdigest()


def _safe_relative_path(base_dir: Path, key: str) -> Path:
    parts = [p for p in key.replace("\\", "/").split("/") if p and p not in (".", "..")]
    if not parts:
        raise ValueError(f"Clave de almacenamiento invalida: {key!r}")
    target = (base_dir.joinpath(*parts)).resolve()
    resolved_base = base_dir.resolve()
    if target != resolved_base and resolved_base not in target.parents:
        raise ValueError(f"Clave fuera de directorio permitido: {key!r}")
    return target


def _is_s3_not_found(exc: Exception) -> bool:
    if isinstance(exc, (KeyError, FileNotFoundError)):
        return True
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        err = response.get("Error") or {}
        code = str(err.get("Code") or "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return True
        meta = response.get("ResponseMetadata") or {}
        if int(meta.get("HTTPStatusCode") or 0) == 404:
            return True
    msg = str(exc).lower()
    return "nosuchkey" in msg or "404" in msg or "not found" in msg


class MediaCache(Protocol):
    """Interfaz inyectable de cache de medios (disco local en local, R2 o temp en cloud)."""

    backend_name: str
    is_shared_cloud: bool

    def get_bytes(self, key: str) -> bytes | None: ...

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None: ...

    def materialize_path(self, key: str, *, data: bytes | None = None) -> Path | None: ...

    def get_public_url(self, key: str) -> str | None: ...


class LocalDiskMediaCache:
    """Almacenamiento en disco local (`~/.brotal/tts_cache/` en APP_MODE=local)."""

    backend_name: str = "local_disk"
    is_shared_cloud: bool = False

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, key: str) -> Path:
        return _safe_relative_path(self.base_dir, key)

    def exists(self, key: str) -> bool:
        try:
            path = self.resolve_path(key)
        except ValueError:
            return False
        return path.is_file() and path.stat().st_size > 0

    def get_bytes(self, key: str) -> bytes | None:
        try:
            path = self.resolve_path(key)
        except ValueError:
            return None
        if not path.is_file() or path.stat().st_size <= 0:
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        del content_type
        path = self.resolve_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_bytes(data)
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def delete(self, key: str) -> None:
        try:
            path = self.resolve_path(key)
        except ValueError:
            return
        path.unlink(missing_ok=True)

    def materialize_path(self, key: str, *, data: bytes | None = None) -> Path | None:
        path = self.resolve_path(key)
        if data is not None:
            self.put_bytes(key, data)
            return path
        if path.is_file() and path.stat().st_size > 0:
            return path
        return None

    def get_public_url(self, key: str) -> str | None:
        del key
        return None


class CloudTempMediaCache(LocalDiskMediaCache):
    """Fallback seguro en directorio temporal compartido cuando APP_MODE=cloud no tiene R2_ENDPOINT."""

    backend_name: str = "cloud_temp_disk"
    is_shared_cloud: bool = True


def _create_boto3_s3_client(
    *,
    endpoint_url: str,
    access_key_id: str,
    secret_access_key: str,
    region_name: str,
) -> Any:
    import boto3  # type: ignore[import-untyped]

    kwargs: dict[str, Any] = {
        "endpoint_url": endpoint_url,
        "region_name": region_name or "auto",
    }
    if access_key_id:
        kwargs["aws_access_key_id"] = access_key_id
    if secret_access_key:
        kwargs["aws_secret_access_key"] = secret_access_key
    try:
        from botocore.config import Config  # type: ignore[import-untyped]

        kwargs["config"] = Config(signature_version="s3v4")
    except ImportError:
        pass
    return boto3.client("s3", **kwargs)


def _get_or_create_r2_client(
    *,
    endpoint_url: str,
    access_key_id: str,
    secret_access_key: str,
    region_name: str,
) -> Any:
    cache_key = (endpoint_url, access_key_id, secret_access_key, region_name)
    with _R2_CLIENT_LOCK:
        client = _R2_CLIENTS.get(cache_key)
        if client is None:
            client = _create_boto3_s3_client(
                endpoint_url=endpoint_url,
                access_key_id=access_key_id,
                secret_access_key=secret_access_key,
                region_name=region_name,
            )
            _R2_CLIENTS[cache_key] = client
        return client


def clear_r2_client_cache() -> None:
    """Limpia clientes R2 cacheados en memoria (util en tests)."""
    with _R2_CLIENT_LOCK:
        _R2_CLIENTS.clear()


class R2MediaCache:
    """Cache global compartida en Cloudflare R2 via S3-compatible (`boto3`)."""

    backend_name: str = "r2"
    is_shared_cloud: bool = True

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str = "",
        secret_access_key: str = "",
        region_name: str = "auto",
        public_url: str = "",
        s3_client: Any = None,
        staging_dir: Path | None = None,
    ) -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.bucket = bucket
        self.public_url = public_url.rstrip("/")
        self._client = (
            s3_client
            if s3_client is not None
            else _get_or_create_r2_client(
                endpoint_url=self.endpoint_url,
                access_key_id=access_key_id,
                secret_access_key=secret_access_key,
                region_name=region_name,
            )
        )
        self._staging_dir = staging_dir or (Path(tempfile.gettempdir()) / "brotal-r2-tts-stage")
        self._staging_dir.mkdir(parents=True, exist_ok=True)

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception as exc:  # noqa: BLE001 - botocore.exceptions.ClientError es opcional
            if _is_s3_not_found(exc):
                return False
            logger.warning("R2 head_object fallo para %s: %s", key, exc)
            return False

    def get_bytes(self, key: str) -> bytes | None:
        try:
            resp = self._client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001 - botocore.exceptions.ClientError es opcional
            if _is_s3_not_found(exc):
                return None
            logger.warning("R2 get_object fallo para %s: %s", key, exc)
            return None

        body = resp.get("Body") if isinstance(resp, dict) else getattr(resp, "Body", None)
        if body is None:
            return None
        if isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        else:
            raw = bytes(body.read())
        return raw if raw else None

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        self._client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            CacheControl="public, max-age=31536000, immutable",
        )

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001 - botocore.exceptions.ClientError es opcional
            if not _is_s3_not_found(exc):
                logger.warning("R2 delete_object fallo para %s: %s", key, exc)

    def materialize_path(self, key: str, *, data: bytes | None = None) -> Path | None:
        raw = data if data is not None else self.get_bytes(key)
        if not raw:
            return None
        target = _safe_relative_path(self._staging_dir, key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_bytes(raw)
            tmp_path.replace(target)
        finally:
            tmp_path.unlink(missing_ok=True)
        return target

    def get_public_url(self, key: str) -> str | None:
        if not self.public_url:
            return None
        return f"{self.public_url}/{key.lstrip('/')}"


def _resolve_cloud_temp_dir() -> Path:
    configured = get_cloud_tts_fallback_dir()
    if configured:
        return Path(configured).expanduser()
    return Path(tempfile.gettempdir()) / "brotal-cloud-tts-cache"


def get_media_cache() -> MediaCache:
    """Devuelve LocalDiskMediaCache en local; en cloud usa R2MediaCache (si R2_ENDPOINT) o fallback temporal."""
    if not is_cloud_mode():
        return LocalDiskMediaCache(tts_cache_dir())

    endpoint = get_r2_endpoint()
    if endpoint:
        try:
            return R2MediaCache(
                endpoint_url=endpoint,
                bucket=get_r2_bucket(),
                access_key_id=get_r2_access_key_id(),
                secret_access_key=get_r2_secret_access_key(),
                region_name=get_r2_region(),
                public_url=get_r2_public_url(),
            )
        except ImportError:
            logger.warning(
                "R2_ENDPOINT esta configurado pero boto3 no esta instalado; "
                "usando fallback seguro en directorio temporal. Instala con: pip install -e '.[cloud]'"
            )
        except Exception:
            logger.warning(
                "No se pudo inicializar R2MediaCache; usando fallback seguro en directorio temporal.",
                exc_info=True,
            )

    return CloudTempMediaCache(_resolve_cloud_temp_dir())
