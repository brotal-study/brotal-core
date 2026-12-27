"""Verificacion ligera, no bloqueante y cacheada de actualizaciones en GitHub.

Contrato:
- Lee la version instalada desde el archivo centralizado VERSION en la raiz del repo.
- Consulta GitHub Releases (y como respaldo VERSION en main) con timeout corto y httpx async.
- Cachea el resultado en ~/.brotal/version_check.json por 24 horas (1 vez al dia).
- Silencioso sin internet o ante errores de red: nunca bloquea ni devuelve HTTP 500.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import weakref
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from app.config import GITHUB_REPO, REPO_ROOT, get_app_version, version_cache_path

SUCCESS_CACHE_TTL_SECONDS = 86_400  # 24 horas (1 vez al dia)
FAILURE_CACHE_TTL_SECONDS = 3_600   # 1 hora cuando no hay internet / GitHub no responde
HTTP_TIMEOUT_SECONDS = 2.5
HTTP_CONNECT_TIMEOUT_SECONDS = 1.5

DEFAULT_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"
GITHUB_RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_MAIN_VERSION_URL = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/VERSION"

_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)

_loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_fetch_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _loop_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _loop_locks[loop] = lock
    return lock


def normalize_version(raw: str | None) -> str | None:
    """Normaliza una etiqueta de version ('v1.6.1' -> '1.6.1'). Devuelve None si es invalida."""
    if not raw:
        return None
    first_line = raw.strip().splitlines()[0].strip() if raw.strip() else ""
    if not first_line:
        return None
    if not _SEMVER_RE.match(first_line):
        return None
    if first_line[0] in ("v", "V"):
        return first_line[1:]
    return first_line


def parse_version(
    raw: str | None,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    """Parsea SemVer en una tupla comparable (stable > prerelease)."""
    cleaned = normalize_version(raw)
    if not cleaned:
        return None
    match = _SEMVER_RE.match(cleaned)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    pre = match.group(4)
    if not pre:
        return (major, minor, patch, 1, ())
    parts: list[tuple[int, int | str]] = []
    for token in pre.split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token.lower()))
    return (major, minor, patch, 0, tuple(parts))


def is_newer_version(latest: str | None, current: str) -> bool:
    """Devuelve True solo si `latest` es estrictamente mayor que `current`."""
    latest_parsed = parse_version(latest)
    current_parsed = parse_version(current)
    if latest_parsed is None or current_parsed is None:
        return False
    return latest_parsed > current_parsed


def detect_install_method(repo_root: Path | None = None) -> Literal["git", "zip"]:
    root = repo_root or REPO_ROOT
    return "git" if (root / ".git").exists() else "zip"


def detect_platform() -> Literal["windows", "macos", "linux"]:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _read_cache(now: float) -> dict[str, Any] | None:
    path = version_cache_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        checked_at_ts = float(data.get("checked_at_ts", 0))
        ok = bool(data.get("ok", False))
        ttl = SUCCESS_CACHE_TTL_SECONDS if ok else FAILURE_CACHE_TTL_SECONDS
        if now - checked_at_ts < ttl:
            return data
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_cache(payload: dict[str, Any]) -> None:
    path = version_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        # Nunca romper el endpoint por un error de escritura en cache
        pass


async def _fetch_remote_release(
    current_version: str,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """Consulta GitHub Releases y, si no existe release publicada, cae a VERSION en main."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Brotal/{current_version}",
    }
    timeout = httpx.Timeout(HTTP_TIMEOUT_SECONDS, connect=HTTP_CONNECT_TIMEOUT_SECONDS)

    async def _run(client: httpx.AsyncClient) -> dict[str, Any] | None:
        # 1. Intentar ultima Release oficial en GitHub
        try:
            resp = await client.get(GITHUB_RELEASES_API_URL, headers=headers)
            if resp.status_code == 200:
                body = resp.json()
                if isinstance(body, dict):
                    latest = normalize_version(str(body.get("tag_name") or ""))
                    if latest:
                        return {
                            "latest_version": latest,
                            "release_url": str(body.get("html_url") or DEFAULT_RELEASES_URL),
                            "release_name": str(body.get("name") or f"v{latest}"),
                            "published_at": body.get("published_at"),
                            "source": "github_release",
                        }
            elif resp.status_code != 404:
                # 403 rate limit / 5xx: degradar silenciosamente sin bombardear con segundo request
                return None
        except (httpx.HTTPError, OSError, ValueError):
            return None

        # 2. Fallback: leer archivo VERSION en rama main (cuando aun no hay Release formal)
        try:
            raw_resp = await client.get(
                GITHUB_MAIN_VERSION_URL,
                headers={"User-Agent": f"Brotal/{current_version}"},
            )
            if raw_resp.status_code == 200:
                latest = normalize_version(raw_resp.text)
                if latest:
                    return {
                        "latest_version": latest,
                        "release_url": DEFAULT_RELEASES_URL,
                        "release_name": f"v{latest}",
                        "published_at": None,
                        "source": "github_main",
                    }
        except (httpx.HTTPError, OSError, ValueError):
            return None

        return None

    if http_client is not None:
        return await _run(http_client)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        return await _run(client)


def _format_response(
    *,
    current_version: str,
    latest_version: str | None,
    release_url: str,
    release_name: str | None,
    published_at: str | None,
    checked_at: str | None,
    cached: bool,
) -> dict[str, Any]:
    return {
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": is_newer_version(latest_version, current_version),
        "release_url": release_url or DEFAULT_RELEASES_URL,
        "release_name": release_name,
        "published_at": published_at,
        "checked_at": checked_at,
        "cached": cached,
        "install_method": detect_install_method(),
        "platform": detect_platform(),
    }


async def check_for_updates(
    *,
    force_refresh: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Devuelve version actual y estado de actualizacion con cache de 24h y fallo silencioso."""
    current_version = get_app_version()

    if os.environ.get("BROTAL_DISABLE_UPDATE_CHECK") == "1":
        return _format_response(
            current_version=current_version,
            latest_version=None,
            release_url=DEFAULT_RELEASES_URL,
            release_name=None,
            published_at=None,
            checked_at=None,
            cached=False,
        )

    now = time.time()
    if not force_refresh:
        cached = _read_cache(now)
        if cached is not None:
            return _format_response(
                current_version=current_version,
                latest_version=normalize_version(cached.get("latest_version")),
                release_url=str(cached.get("release_url") or DEFAULT_RELEASES_URL),
                release_name=cached.get("release_name"),
                published_at=cached.get("published_at"),
                checked_at=cached.get("checked_at"),
                cached=True,
            )

    async with _get_fetch_lock():
        now = time.time()
        if not force_refresh:
            cached = _read_cache(now)
            if cached is not None:
                return _format_response(
                    current_version=current_version,
                    latest_version=normalize_version(cached.get("latest_version")),
                    release_url=str(cached.get("release_url") or DEFAULT_RELEASES_URL),
                    release_name=cached.get("release_name"),
                    published_at=cached.get("published_at"),
                    checked_at=cached.get("checked_at"),
                    cached=True,
                )

        remote = await _fetch_remote_release(current_version, http_client=http_client)
        checked_at_iso = datetime.now(UTC).isoformat()

        if remote is not None:
            cache_entry = {
                "checked_at_ts": now,
                "checked_at": checked_at_iso,
                "ok": True,
                "latest_version": remote["latest_version"],
                "release_url": remote["release_url"],
                "release_name": remote["release_name"],
                "published_at": remote["published_at"],
                "source": remote["source"],
            }
            _write_cache(cache_entry)
            return _format_response(
                current_version=current_version,
                latest_version=remote["latest_version"],
                release_url=remote["release_url"],
                release_name=remote["release_name"],
                published_at=remote["published_at"],
                checked_at=checked_at_iso,
                cached=False,
            )

        # Sin internet o error de GitHub: cachear silenciosamente y no lanzar errores
        _write_cache(
            {
                "checked_at_ts": now,
                "checked_at": checked_at_iso,
                "ok": False,
                "latest_version": None,
                "release_url": DEFAULT_RELEASES_URL,
                "release_name": None,
                "published_at": None,
            }
        )
        return _format_response(
            current_version=current_version,
            latest_version=None,
            release_url=DEFAULT_RELEASES_URL,
            release_name=None,
            published_at=None,
            checked_at=checked_at_iso,
            cached=False,
        )
