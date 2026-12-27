#!/usr/bin/env python3
"""Actualizador seguro de Brotal (soporta clones Git y descargas ZIP).

Caracteristicas de seguridad:
- Solo usa la biblioteca estandar de Python 3.11+ (0 dependencias externas).
- Nunca borra ni sobrescribe ~/.brotal/ (brotal.db, .env, tts_cache) ni archivos
  locales del usuario (.env, .env.*, .brotal/, *.db, *.sqlite*, apuntes personales,
  backend/.venv, frontend/node_modules).
- Crea un respaldo automatico de brotal.db (SQLite backup API) y .env antes de
  aplicar cambios, manteniendo los ultimos 3 respaldos en ~/.brotal/backups/.
- Detecta si Brotal esta corriendo antes de modificar archivos (evita archivos
  bloqueados en Windows).
- Soporta modo `--check-only` (timeout corto, cache 24h compartida con el backend,
  silencioso sin internet) para avisar al inicio de iniciar-brotal.bat/.sh.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_REPO = "brotal-study/brotal-core"
DEFAULT_BRANCH = "main"

SUCCESS_CACHE_TTL_SECONDS = 86_400  # 24 horas
FAILURE_CACHE_TTL_SECONDS = 3_600   # 1 hora
CHECK_TIMEOUT_SECONDS = 2.5
UPDATE_API_TIMEOUT_SECONDS = 15.0
DOWNLOAD_TIMEOUT_SECONDS = 60.0
EXIT_UPDATE_AVAILABLE = 10

_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)

_PROTECTED_TOP_DIRS = {
    ".git",
    ".brotal",
    ".venv",
    "venv",
    "node_modules",
    "tts_cache",
    "data",
    "apuntes",
    "notas",
    "notes",
    "backups",
}

_PROTECTED_DB_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3")
_PROTECTED_DOC_SUFFIXES = (".pdf", ".pptx", ".docx", ".xls", ".xlsx")
_EXECUTABLE_RELATIVE_PATHS = {
    "brotal",
    "iniciar-brotal.sh",
    "actualizar-brotal.sh",
    "scripts/update_brotal.py",
    "scripts/validate_fixtures.py",
}


def get_brotal_home() -> Path:
    raw = os.environ.get("BROTAL_HOME")
    base = Path(raw).expanduser() if raw else (Path.home() / ".brotal")
    base.mkdir(parents=True, exist_ok=True)
    return base


def normalize_version(raw: str | None) -> str | None:
    if not raw:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    first_line = stripped.splitlines()[0].strip()
    if not _SEMVER_RE.match(first_line):
        return None
    if first_line[0] in ("v", "V"):
        return first_line[1:]
    return first_line


def parse_version(
    raw: str | None,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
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
    latest_parsed = parse_version(latest)
    current_parsed = parse_version(current)
    if latest_parsed is None or current_parsed is None:
        return False
    return latest_parsed > current_parsed


def read_local_version(root_dir: Path) -> str:
    version_file = root_dir / "VERSION"
    try:
        raw = version_file.read_text(encoding="utf-8")
    except OSError:
        return "0.0.0"
    return normalize_version(raw) or "0.0.0"


def _version_cache_path() -> Path:
    return get_brotal_home() / "version_check.json"


def _read_version_cache(now: float) -> dict[str, Any] | None:
    path = _version_cache_path()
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


def _write_version_cache(payload: dict[str, Any]) -> None:
    path = _version_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def fetch_remote_release_info(
    repo: str,
    branch: str,
    current_version: str,
    timeout: float,
) -> dict[str, Any] | None:
    """Consulta ultima Release en GitHub; si no hay release (404), lee VERSION en branch."""
    releases_api = f"https://api.github.com/repos/{repo}/releases/latest"
    releases_page = f"https://github.com/{repo}/releases"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Brotal-Updater/{current_version}",
    }

    try:
        req = urllib.request.Request(releases_api, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if isinstance(body, dict):
                tag_name = str(body.get("tag_name") or "").strip()
                latest = normalize_version(tag_name)
                if latest:
                    return {
                        "latest_version": latest,
                        "tag_name": tag_name,
                        "release_url": str(body.get("html_url") or releases_page),
                        "release_name": str(body.get("name") or f"v{latest}"),
                        "published_at": body.get("published_at"),
                        "zip_url": f"https://github.com/{repo}/archive/refs/tags/{tag_name}.zip",
                        "source": "github_release",
                    }
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            return None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    # Fallback: archivo VERSION en la rama principal
    raw_version_url = f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION"
    try:
        req = urllib.request.Request(
            raw_version_url,
            headers={"User-Agent": f"Brotal-Updater/{current_version}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            latest = normalize_version(resp.read().decode("utf-8", errors="ignore"))
            if latest:
                return {
                    "latest_version": latest,
                    "tag_name": None,
                    "release_url": releases_page,
                    "release_name": f"v{latest}",
                    "published_at": None,
                    "zip_url": f"https://github.com/{repo}/archive/refs/heads/{branch}.zip",
                    "source": "github_main",
                }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    return None


def check_only(root_dir: Path, repo: str, branch: str, quiet: bool = False) -> int:
    """Verificacion rapida y cacheada para iniciar-brotal.bat/.sh.

    Devuelve EXIT_UPDATE_AVAILABLE (10) si hay version nueva, 0 en cualquier otro caso.
    Nunca falla ni detiene el arranque si no hay internet.
    """
    if os.environ.get("BROTAL_NO_UPDATE_CHECK") == "1" or os.environ.get("BROTAL_DISABLE_UPDATE_CHECK") == "1":
        return 0

    current_version = read_local_version(root_dir)
    now = time.time()
    cached = _read_version_cache(now)

    latest_version: str | None = None
    if cached is not None:
        latest_version = normalize_version(cached.get("latest_version"))
    else:
        remote = fetch_remote_release_info(repo, branch, current_version, timeout=CHECK_TIMEOUT_SECONDS)
        checked_at_iso = datetime.now(UTC).isoformat()
        if remote is not None:
            latest_version = remote["latest_version"]
            _write_version_cache(
                {
                    "checked_at_ts": now,
                    "checked_at": checked_at_iso,
                    "ok": True,
                    "latest_version": latest_version,
                    "release_url": remote["release_url"],
                    "release_name": remote["release_name"],
                    "published_at": remote["published_at"],
                    "source": remote["source"],
                }
            )
        else:
            _write_version_cache(
                {
                    "checked_at_ts": now,
                    "checked_at": checked_at_iso,
                    "ok": False,
                    "latest_version": None,
                    "release_url": f"https://github.com/{repo}/releases",
                    "release_name": None,
                    "published_at": None,
                }
            )

    if is_newer_version(latest_version, current_version):
        if not quiet:
            is_win = sys.platform.startswith("win")
            cmd_hint = "actualizar-brotal.bat" if is_win else "bash actualizar-brotal.sh"
            print()
            print("============================================================")
            print(f"  Nueva version de Brotal disponible: v{latest_version} (actual: v{current_version})")
            print("  Tus apuntes, progreso y claves de IA no se borran.")
            print(f"  Para actualizar en 1 paso: {cmd_hint}")
            print("============================================================")
        return EXIT_UPDATE_AVAILABLE

    return 0


def is_brotal_running() -> bool:
    """Detecta si el backend o frontend local de Brotal esta respondiendo."""
    urls = (
        "http://127.0.0.1:8000/health",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    )
    for url in urls:
        with (
            contextlib.suppress(urllib.error.URLError, TimeoutError, OSError),
            urllib.request.urlopen(url, timeout=0.8) as resp,
        ):
            if 200 <= getattr(resp, "status", 200) < 500:
                return True
    return False


def is_protected_relative_path(rel: Path) -> bool:
    """Devuelve True si una ruta relativa dentro del repo NUNCA debe sobrescribirse ni borrarse."""
    parts = [p for p in rel.parts if p not in ("", ".")]
    if not parts:
        return True

    first = parts[0].lower()
    if first in _PROTECTED_TOP_DIRS:
        return True

    if len(parts) >= 2 and first == "backend" and parts[1].lower() in (".venv", "venv"):
        return True
    if len(parts) >= 2 and first == "frontend" and parts[1].lower() == "node_modules":
        return True

    # Cualquier archivo .env o .env.* (excepto .env.example) en cualquier nivel
    name_lower = parts[-1].lower()
    if name_lower == ".env":
        return True
    if name_lower.startswith(".env.") and name_lower != ".env.example":
        return True

    # Directorios protegidos en cualquier profundidad
    for part in parts[:-1]:
        if part.lower() in (".git", ".brotal", "tts_cache", ".venv", "node_modules"):
            return True

    # Bases de datos SQLite en cualquier nivel
    if any(name_lower.endswith(sfx) for sfx in _PROTECTED_DB_SUFFIXES):
        return True

    # Documentos personales del usuario (fuera de docs/ y fixtures/)
    return first not in ("docs", "fixtures") and any(
        name_lower.endswith(sfx) for sfx in _PROTECTED_DOC_SUFFIXES
    )


def _backup_sqlite_file(src_db: Path, dst_db: Path) -> None:
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_db))
    dst_conn = sqlite3.connect(str(dst_db))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _prune_old_backups(backups_root: Path, keep: int = 3) -> None:
    if not backups_root.is_dir():
        return
    entries = sorted(
        (p for p in backups_root.iterdir() if p.is_dir() and p.name.startswith("pre-update-")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in entries[keep:]:
        shutil.rmtree(stale, ignore_errors=True)


def create_safety_backup(root_dir: Path, brotal_home: Path, current_version: str) -> Path:
    """Respalda brotal.db, .env y archivos sensibles locales antes de actualizar."""
    backups_root = brotal_home / "backups"
    backups_root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(backups_root, 0o700)
    except OSError:
        pass

    safe_ver = re.sub(r"[^0-9A-Za-z._-]", "_", current_version)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    backup_dir = backups_root / f"pre-update-v{safe_ver}-{stamp}"
    # Garantizar nombre unico si se ejecuta dos veces en el mismo segundo
    suffix = 1
    while backup_dir.exists():
        backup_dir = backups_root / f"pre-update-v{safe_ver}-{stamp}-{suffix}"
        suffix += 1
    backup_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(backup_dir, 0o700)
    except OSError:
        pass

    # 1. Respaldo consistente de ~/.brotal/brotal.db y ~/.brotal/.env
    home_db = brotal_home / "brotal.db"
    if home_db.is_file():
        try:
            _backup_sqlite_file(home_db, backup_dir / "brotal.db")
        except sqlite3.Error:
            shutil.copy2(home_db, backup_dir / "brotal.db")

    home_env = brotal_home / ".env"
    if home_env.is_file():
        dst_env = backup_dir / "home.env"
        shutil.copy2(home_env, dst_env)
        try:
            os.chmod(dst_env, 0o600)
        except OSError:
            pass

    # 2. Respaldo de archivos locales sensibles en la raiz del proyecto (.env, *.db, .brotal/)
    local_backup = backup_dir / "repo_local"
    for item in root_dir.iterdir():
        name_lower = item.name.lower()
        if item.is_file() and (
            name_lower == ".env"
            or (name_lower.startswith(".env.") and name_lower != ".env.example")
            or any(name_lower.endswith(sfx) for sfx in _PROTECTED_DB_SUFFIXES)
        ):
            local_backup.mkdir(parents=True, exist_ok=True)
            dst = local_backup / item.name
            shutil.copy2(item, dst)
            if name_lower.startswith(".env"):
                try:
                    os.chmod(dst, 0o600)
                except OSError:
                    pass
        elif item.is_dir() and name_lower == ".brotal":
            local_backup.mkdir(parents=True, exist_ok=True)
            shutil.copytree(item, local_backup / ".brotal", dirs_exist_ok=True)

    _prune_old_backups(backups_root, keep=3)
    return backup_dir


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_dep_hashes(root_dir: Path) -> dict[str, str | None]:
    return {
        "pyproject": _file_sha256(root_dir / "backend" / "pyproject.toml"),
        "package_json": _file_sha256(root_dir / "frontend" / "package.json"),
        "package_lock": _file_sha256(root_dir / "frontend" / "package-lock.json"),
    }


def _manifest_path(root_dir: Path, brotal_home: Path) -> Path:
    key = hashlib.sha256(str(root_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    manifests_dir = brotal_home / "install_manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    return manifests_dir / f"{key}.json"


def _run_cmd(cmd: list[str], cwd: Path, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def apply_git_update(root_dir: Path) -> tuple[bool, str, bool]:
    """Actualiza un clon Git usando `git pull --ff-only` sin perder cambios locales.

    Devuelve (ok, mensaje, changed).
    """
    git_bin = shutil.which("git")
    if not git_bin:
        return False, "No se encontro el comando 'git' en tu sistema.", False

    branch_res = _run_cmd([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=root_dir, timeout=15)
    if branch_res.returncode != 0:
        return False, f"No se pudo detectar la rama actual de Git: {branch_res.stderr.strip()}", False
    branch = branch_res.stdout.strip()
    if not branch or branch == "HEAD":
        return (
            False,
            "Tu repositorio esta en modo 'detached HEAD'. Cambia a una rama (ej. `git switch main`) antes de actualizar.",
            False,
        )

    status_res = _run_cmd(
        [git_bin, "status", "--porcelain", "--untracked-files=no"],
        cwd=root_dir,
        timeout=15,
    )
    if status_res.returncode != 0:
        return False, f"No se pudo verificar el estado de Git: {status_res.stderr.strip()}", False
    if status_res.stdout.strip():
        return (
            False,
            (
                "Tienes cambios locales sin guardar en archivos del programa. "
                "No se modifico nada para proteger tu trabajo (guarda o revierte tus cambios y vuelve a intentar)."
            ),
            False,
        )

    head_before = _run_cmd([git_bin, "rev-parse", "HEAD"], cwd=root_dir, timeout=15).stdout.strip()

    print(f"  Consultando cambios en Git (rama '{branch}')...")
    fetch_res = _run_cmd([git_bin, "fetch", "--tags", "origin"], cwd=root_dir, timeout=45)
    if fetch_res.returncode != 0:
        err = fetch_res.stderr.strip() or fetch_res.stdout.strip()
        return False, f"No se pudo conectar con GitHub (verifica tu internet): {err}", False

    pull_res = _run_cmd([git_bin, "pull", "--ff-only"], cwd=root_dir, timeout=60)
    if pull_res.returncode != 0:
        err = pull_res.stderr.strip() or pull_res.stdout.strip()
        return (
            False,
            (
                "No se pudo actualizar con fast-forward (`git pull --ff-only`). "
                "Tu rama local podria haber divergido del repositorio oficial. "
                f"No se modifico nada. Detalle: {err}"
            ),
            False,
        )

    head_after = _run_cmd([git_bin, "rev-parse", "HEAD"], cwd=root_dir, timeout=15).stdout.strip()
    changed = bool(head_before and head_after and head_before != head_after)
    if not changed:
        return True, "Ya tienes la version mas reciente en esta rama.", False
    return True, "Cambios descargados y aplicados correctamente via Git.", True


def extract_and_validate_zip(zip_path: Path, extract_dir: Path) -> Path:
    """Extrae un ZIP verificando contra Zip Slip, symlinks y estructura valida de Brotal."""
    extract_root = extract_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("El archivo ZIP descargado esta vacio.")

        for info in infos:
            member_path = Path(info.filename)
            if member_path.is_absolute() or info.filename.startswith(("/", "\\")):
                raise ValueError(f"Ruta absoluta no permitida en ZIP: {info.filename}")
            if ".." in member_path.parts:
                raise ValueError(f"Ruta insegura (Zip Slip) detectada en ZIP: {info.filename}")

            # Rechazar enlaces simbolicos empaquetados
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ValueError(f"Enlace simbolico no permitido en ZIP: {info.filename}")

            target = (extract_root / member_path).resolve()
            if target != extract_root and extract_root not in target.parents:
                raise ValueError(f"Destino fuera de directorio temporal: {info.filename}")

        for info in infos:
            if info.is_dir():
                (extract_root / info.filename).mkdir(parents=True, exist_ok=True)
            else:
                target = extract_root / info.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

    # GitHub envuelve los ZIP en una sola carpeta raiz (ej. brotal-core-main/)
    top_entries = [p for p in extract_root.iterdir() if p.name != "__MACOSX"]
    if len(top_entries) == 1 and top_entries[0].is_dir():
        source_root = top_entries[0]
    else:
        source_root = extract_root

    # Verificar marcadores minimos del proyecto para nunca sobrescribir con un ZIP invalido
    expected_markers = (
        source_root / "backend" / "app" / "main.py",
        source_root / "frontend" / "package.json",
    )
    if not all(marker.is_file() for marker in expected_markers):
        raise ValueError(
            "El ZIP descargado no parece contener una instalacion valida de Brotal "
            "(faltan backend/app/main.py o frontend/package.json)."
        )

    return source_root


def _copy_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.brotal_tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _restore_posix_exec_bits(root_dir: Path) -> None:
    if os.name == "nt":
        return
    for rel_str in _EXECUTABLE_RELATIVE_PATHS:
        candidate = root_dir / rel_str
        if candidate.is_file():
            try:
                cur_mode = candidate.stat().st_mode
                candidate.chmod(cur_mode | 0o111)
            except OSError:
                pass


def apply_zip_update(
    root_dir: Path,
    brotal_home: Path,
    repo: str,
    branch: str,
    current_version: str,
    *,
    zip_file: Path | None = None,
    zip_url: str | None = None,
    force: bool = False,
) -> tuple[bool, str, bool]:
    """Actualiza una instalacion descargada por ZIP preservando datos y claves del usuario.

    Devuelve (ok, mensaje, changed).
    """
    download_url = zip_url
    remote_version: str | None = None

    if zip_file is None and download_url is None:
        print("  Consultando la ultima version disponible en GitHub...")
        remote = fetch_remote_release_info(
            repo, branch, current_version, timeout=UPDATE_API_TIMEOUT_SECONDS
        )
        if remote is None:
            return (
                False,
                "No se pudo consultar GitHub. Verifica tu conexion a internet e intenta nuevamente.",
                False,
            )
        remote_version = remote["latest_version"]
        if not force and not is_newer_version(remote_version, current_version):
            return (
                True,
                f"Ya tienes la version mas reciente instalada (v{current_version}).",
                False,
            )
        download_url = remote["zip_url"]

    manifest_file = _manifest_path(root_dir, brotal_home)
    old_managed: set[str] = set()
    if manifest_file.is_file():
        try:
            raw_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            if isinstance(raw_manifest, dict) and isinstance(raw_manifest.get("files"), list):
                old_managed = {str(x) for x in raw_manifest["files"]}
        except (OSError, ValueError):
            old_managed = set()

    with tempfile.TemporaryDirectory(prefix="brotal-update-") as tmp_str:
        tmp_path = Path(tmp_str)
        archive_path = tmp_path / "release.zip"

        if zip_file is not None:
            if not zip_file.is_file():
                return False, f"No se encontro el archivo ZIP indicado: {zip_file}", False
            shutil.copy2(zip_file, archive_path)
        else:
            assert download_url is not None
            print(f"  Descargando actualizacion desde {download_url} ...")
            req = urllib.request.Request(
                download_url,
                headers={"User-Agent": f"Brotal-Updater/{current_version}"},
            )
            try:
                with (
                    urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp,
                    archive_path.open("wb") as out,
                ):
                    shutil.copyfileobj(resp, out)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                return False, f"Error al descargar el paquete de actualizacion: {exc}", False

        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        try:
            source_root = extract_and_validate_zip(archive_path, extract_dir)
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            return False, f"Paquete ZIP invalido o danado (no se modifico nada): {exc}", False

        # Comprobar version dentro del ZIP si vino de archivo/URL directa
        zip_version = read_local_version(source_root)
        if (
            not force
            and zip_version != "0.0.0"
            and not is_newer_version(zip_version, current_version)
            and (remote_version is None or not is_newer_version(remote_version, current_version))
        ):
            return (
                True,
                f"Ya tienes la version mas reciente instalada (v{current_version}).",
                False,
            )

        print("  Aplicando archivos nuevos (preservando tus datos, .env y entornos)...")
        new_managed: set[str] = set()
        copied_count = 0

        for src_file in sorted(source_root.rglob("*")):
            if not src_file.is_file():
                continue
            rel = src_file.relative_to(source_root)
            if is_protected_relative_path(rel):
                continue
            dst_file = root_dir / rel
            _copy_file_atomic(src_file, dst_file)
            new_managed.add(rel.as_posix())
            copied_count += 1

        _restore_posix_exec_bits(root_dir)

        # Limpiar solo archivos obsoletos que pertenecian al paquete anterior (nunca archivos del usuario)
        removed_stale = 0
        for stale_posix in sorted(old_managed - new_managed):
            stale_rel = Path(stale_posix)
            if is_protected_relative_path(stale_rel):
                continue
            stale_abs = root_dir / stale_rel
            if stale_abs.is_file():
                try:
                    stale_abs.unlink()
                    removed_stale += 1
                    # Borrar carpetas vacias que quedaron sin archivos
                    parent = stale_abs.parent
                    while parent != root_dir and parent.is_dir():
                        try:
                            parent.rmdir()
                            parent = parent.parent
                        except OSError:
                            break
                except OSError:
                    pass

        # Guardar manifiesto actualizado en ~/.brotal/install_manifests/
        try:
            manifest_file.write_text(
                json.dumps(
                    {
                        "updated_at": datetime.now(UTC).isoformat(),
                        "version": read_local_version(root_dir),
                        "files": sorted(new_managed),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    detail = f"{copied_count} archivos actualizados"
    if removed_stale:
        detail += f", {removed_stale} obsoletos limpiados"
    return True, detail, True


def _venv_python(root_dir: Path) -> Path | None:
    if os.name == "nt":
        candidate = root_dir / "backend" / ".venv" / "Scripts" / "python.exe"
    else:
        candidate = root_dir / "backend" / ".venv" / "bin" / "python"
    return candidate if candidate.is_file() else None


def sync_dependencies(
    root_dir: Path,
    before_hashes: dict[str, str | None],
    had_frontend_dist: bool,
) -> list[str]:
    """Re-sincroniza pip / npm / dist solo si cambiaron sus manifiestos o faltan dependencias."""
    warnings: list[str] = []
    after_hashes = _snapshot_dep_hashes(root_dir)

    venv_py = _venv_python(root_dir)
    if venv_py is not None:
        need_pip = before_hashes["pyproject"] != after_hashes["pyproject"]
        if not need_pip:
            probe = _run_cmd(
                [str(venv_py), "-c", "import fastapi, uvicorn, edge_tts, pypdf, pptx, docx, multipart"],
                cwd=root_dir,
                timeout=15,
            )
            need_pip = probe.returncode != 0
        if need_pip:
            print("  Actualizando dependencias de Python (backend/.venv)...")
            res = _run_cmd(
                [str(venv_py), "-m", "pip", "install", "-q", "-e", str(root_dir / "backend")],
                cwd=root_dir,
                timeout=240,
            )
            if res.returncode != 0:
                warnings.append(
                    "No se pudieron actualizar automaticamente las dependencias de Python. "
                    "Al iniciar Brotal se reintentara automaticamente."
                )

    npm_bin = shutil.which("npm.cmd" if os.name == "nt" else "npm") or shutil.which("npm")
    frontend_dir = root_dir / "frontend"
    if npm_bin and (frontend_dir / "node_modules").is_dir():
        need_npm = (
            before_hashes["package_json"] != after_hashes["package_json"]
            or before_hashes["package_lock"] != after_hashes["package_lock"]
        )
        if need_npm:
            print("  Actualizando dependencias visuales (frontend/node_modules)...")
            res = _run_cmd([npm_bin, "install"], cwd=frontend_dir, timeout=300)
            if res.returncode != 0:
                warnings.append(
                    "No se pudieron actualizar automaticamente las dependencias de Node.js."
                )

        if had_frontend_dist:
            print("  Recompilando interfaz de produccion (frontend/dist)...")
            res = _run_cmd([npm_bin, "run", "build"], cwd=frontend_dir, timeout=240)
            if res.returncode != 0:
                warnings.append(
                    "No se pudo recompilar frontend/dist automaticamente (puedes correr `npm run build` en frontend/)."
                )

    return warnings


def run_update(
    root_dir: Path,
    *,
    repo: str = DEFAULT_REPO,
    branch: str = DEFAULT_BRANCH,
    zip_file: Path | None = None,
    zip_url: str | None = None,
    force: bool = False,
    skip_running_check: bool = False,
    skip_deps: bool = False,
) -> int:
    root_dir = root_dir.resolve()
    brotal_home = get_brotal_home()
    old_version = read_local_version(root_dir)
    is_git = (root_dir / ".git").exists() and zip_file is None and zip_url is None

    print("============================================================")
    print(f"  Actualizador seguro de Brotal (version actual: v{old_version})")
    print("============================================================")
    print(f"  Modo detectado: {'Repositorio Git' if is_git else 'Instalacion ZIP'}")
    print(f"  Carpeta de datos protegida: {brotal_home}")
    print()

    if not skip_running_check and is_brotal_running():
        print("[AVISO] Brotal esta abierto en este momento (puerto 8000 o 5173 activo).")
        print("        Cierra primero la ventana de iniciar-brotal antes de actualizar")
        print("        para evitar archivos bloqueados y vuelve a ejecutar el actualizador.")
        return 2

    print("[1/3] Creando respaldo de seguridad de tus datos y claves...")
    backup_dir = create_safety_backup(root_dir, brotal_home, old_version)
    print(f"  OK: Respaldo guardado en {backup_dir}")
    print()

    before_hashes = _snapshot_dep_hashes(root_dir)
    had_frontend_dist = (root_dir / "frontend" / "dist" / "index.html").is_file()

    print("[2/3] Obteniendo e instalando la version mas reciente...")
    if is_git:
        ok, message, changed = apply_git_update(root_dir)
    else:
        ok, message, changed = apply_zip_update(
            root_dir,
            brotal_home,
            repo,
            branch,
            old_version,
            zip_file=zip_file,
            zip_url=zip_url,
            force=force,
        )

    if not ok:
        print(f"\n[ERROR] {message}")
        print(f"        Tus datos y claves no fueron modificados (respaldo en {backup_dir}).")
        return 1

    new_version = read_local_version(root_dir)
    print(f"  OK: {message}")
    print()

    warnings: list[str] = []
    if changed and not skip_deps:
        print("[3/3] Verificando dependencias de Python y Node.js...")
        warnings = sync_dependencies(root_dir, before_hashes, had_frontend_dist)
        print("  OK: Verificacion de dependencias finalizada.")
    else:
        print("[3/3] Sin cambios de dependencias pendientes.")

    # Actualizar cache local de version para que el banner en la UI refleje el estado actual
    _write_version_cache(
        {
            "checked_at_ts": time.time(),
            "checked_at": datetime.now(UTC).isoformat(),
            "ok": True,
            "latest_version": new_version,
            "release_url": f"https://github.com/{repo}/releases",
            "release_name": f"v{new_version}",
            "published_at": None,
            "source": "local_updater",
        }
    )

    print()
    print("============================================================")
    if new_version != old_version:
        print(f"  Brotal actualizado con exito: v{old_version} -> v{new_version}")
    elif changed:
        print(f"  Brotal actualizado con exito (v{new_version})")
    else:
        print(f"  Brotal ya estaba al dia (v{new_version})")
    print("  Tus datos, apuntes y claves de IA se mantuvieron intactos.")
    if warnings:
        print()
        for warn in warnings:
            print(f"  [Aviso] {warn}")
    is_win = sys.platform.startswith("win")
    next_cmd = "iniciar-brotal.bat" if is_win else "bash iniciar-brotal.sh"
    print(f"  Siguiente paso: abre {next_cmd} para seguir estudiando.")
    print("============================================================")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Actualizador seguro de Brotal (Git y ZIP).")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Ruta raiz de la instalacion de Brotal.",
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help="Repositorio GitHub (owner/name).")
    parser.add_argument("--branch", default=DEFAULT_BRANCH, help="Rama de respaldo para ZIP.")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Solo verifica si hay nueva version (cache 24h, silencioso sin internet).",
    )
    parser.add_argument("--quiet", action="store_true", help="Silencia salida en --check-only.")
    parser.add_argument("--force", action="store_true", help="Fuerza re-aplicacion ZIP aunque coincida VERSION.")
    parser.add_argument("--zip-file", type=Path, default=None, help="Ruta a ZIP local (pruebas/offline).")
    parser.add_argument("--zip-url", default=None, help="URL directa a ZIP (avanzado).")
    parser.add_argument(
        "--skip-running-check",
        action="store_true",
        help="Omite la verificacion de puertos activos 8000/5173.",
    )
    parser.add_argument(
        "--skip-deps",
        action="store_true",
        help="Omite la sincronizacion de pip/npm despues de actualizar.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.check_only:
        return check_only(args.root, args.repo, args.branch, quiet=args.quiet)
    return run_update(
        args.root,
        repo=args.repo,
        branch=args.branch,
        zip_file=args.zip_file,
        zip_url=args.zip_url,
        force=args.force,
        skip_running_check=args.skip_running_check,
        skip_deps=args.skip_deps,
    )


if __name__ == "__main__":
    raise SystemExit(main())
