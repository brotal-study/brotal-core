"""Tests del actualizador seguro scripts/update_brotal.py (modos Git y ZIP)."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATER_PATH = REPO_ROOT / "scripts" / "update_brotal.py"


def _load_updater():
    spec = importlib.util.spec_from_file_location("update_brotal", UPDATER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


updater = _load_updater()


def _make_fake_install(root: Path, version: str = "1.6.1") -> None:
    (root / "backend" / "app").mkdir(parents=True, exist_ok=True)
    (root / "frontend").mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "backend" / "app" / "main.py").write_text("# v1\n", encoding="utf-8")
    (root / "frontend" / "package.json").write_text('{"name":"brotal-frontend"}\n', encoding="utf-8")
    (root / "brotal").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")


def _make_release_zip(zip_path: Path, files: dict[str, str], top_folder: str = "brotal-core-1.7.0") -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(f"{top_folder}/{rel}", content)


def test_zip_update_preserves_user_data_env_venv_and_backs_up_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brotal_home = tmp_path / "home_brotal"
    brotal_home.mkdir()
    monkeypatch.setenv("BROTAL_HOME", str(brotal_home))

    # Datos del usuario en ~/.brotal/ (SQLite + .env)
    db_file = brotal_home / "brotal.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE progress (id INTEGER PRIMARY KEY, score INTEGER);")
    conn.execute("INSERT INTO progress (id, score) VALUES (1, 95);")
    conn.commit()
    conn.close()
    home_env = brotal_home / ".env"
    home_env.write_text('GEMINI_API_KEY="secret-keep-me"\n', encoding="utf-8")

    # Instalacion ZIP local + archivos del usuario dentro de la carpeta del repo
    install_dir = tmp_path / "brotal-app"
    _make_fake_install(install_dir, version="1.6.1")
    (install_dir / ".env").write_text('GROQ_API_KEY="local-secret"\n', encoding="utf-8")
    (install_dir / ".env.local").write_text("CUSTOM=1\n", encoding="utf-8")
    (install_dir / "mi_base.db").write_bytes(b"sqlite-custom")
    (install_dir / "apuntes").mkdir()
    (install_dir / "apuntes" / "certamen1.pdf").write_bytes(b"%PDF-1.4 user notes")
    (install_dir / "backend" / ".venv").mkdir(parents=True)
    (install_dir / "backend" / ".venv" / "marker.txt").write_text("venv-intact", encoding="utf-8")
    (install_dir / "frontend" / "node_modules").mkdir(parents=True)
    (install_dir / "frontend" / "node_modules" / "marker.txt").write_text("nm-intact", encoding="utf-8")

    # ZIP de la nueva release 1.7.0 (incluye incluso un .env malicioso/accidental que debe ser ignorado)
    zip_v17 = tmp_path / "release-1.7.0.zip"
    _make_release_zip(
        zip_v17,
        {
            "VERSION": "1.7.0\n",
            "backend/app/main.py": "# v1.7.0 updated\n",
            "backend/app/new_module.py": "VALUE = 42\n",
            "frontend/package.json": '{"name":"brotal-frontend","version":"1.7.0"}\n',
            "brotal": "#!/usr/bin/env bash\necho v1.7.0\n",
            "iniciar-brotal.sh": "#!/usr/bin/env bash\necho start\n",
            "actualizar-brotal.sh": "#!/usr/bin/env bash\necho update\n",
            ".env": "SHOULD_NOT_OVERWRITE=true\n",
            ".env.example": "GROQ_API_KEY=\n",
        },
    )

    code = updater.run_update(
        install_dir,
        zip_file=zip_v17,
        skip_running_check=True,
        skip_deps=True,
    )
    assert code == 0

    # Codigo actualizado a 1.7.0
    assert (install_dir / "VERSION").read_text(encoding="utf-8").strip() == "1.7.0"
    assert "# v1.7.0 updated" in (install_dir / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert (install_dir / "backend" / "app" / "new_module.py").is_file()
    assert (install_dir / ".env.example").is_file()

    # Archivos protegidos 100% intactos
    assert (install_dir / ".env").read_text(encoding="utf-8") == 'GROQ_API_KEY="local-secret"\n'
    assert (install_dir / ".env.local").read_text(encoding="utf-8") == "CUSTOM=1\n"
    assert (install_dir / "mi_base.db").read_bytes() == b"sqlite-custom"
    assert (install_dir / "apuntes" / "certamen1.pdf").read_bytes() == b"%PDF-1.4 user notes"
    assert (install_dir / "backend" / ".venv" / "marker.txt").read_text(encoding="utf-8") == "venv-intact"
    assert (install_dir / "frontend" / "node_modules" / "marker.txt").read_text(encoding="utf-8") == "nm-intact"

    # ~/.brotal/ intacto + respaldo creado
    assert home_env.read_text(encoding="utf-8") == 'GEMINI_API_KEY="secret-keep-me"\n'
    conn = sqlite3.connect(str(db_file))
    assert conn.execute("SELECT score FROM progress WHERE id = 1").fetchone()[0] == 95
    conn.close()

    backups = list((brotal_home / "backups").glob("pre-update-v1.6.1-*"))
    assert len(backups) == 1
    assert (backups[0] / "brotal.db").is_file()
    assert (backups[0] / "home.env").is_file()
    assert (backups[0] / "repo_local" / ".env").is_file()

    # Permisos ejecutables restaurados en POSIX
    if os.name != "nt":
        assert os.access(install_dir / "brotal", os.X_OK)
        assert os.access(install_dir / "actualizar-brotal.sh", os.X_OK)

    # Segunda actualizacion (1.8.0) elimina archivos obsoletos administrados pero conserva archivos de usuario
    zip_v18 = tmp_path / "release-1.8.0.zip"
    _make_release_zip(
        zip_v18,
        {
            "VERSION": "1.8.0\n",
            "backend/app/main.py": "# v1.8.0\n",
            "frontend/package.json": '{"name":"brotal-frontend","version":"1.8.0"}\n',
        },
        top_folder="brotal-core-1.8.0",
    )
    code2 = updater.run_update(
        install_dir,
        zip_file=zip_v18,
        skip_running_check=True,
        skip_deps=True,
    )
    assert code2 == 0
    assert not (install_dir / "backend" / "app" / "new_module.py").exists()
    assert (install_dir / "apuntes" / "certamen1.pdf").is_file()
    assert (install_dir / ".env").read_text(encoding="utf-8") == 'GROQ_API_KEY="local-secret"\n'


def test_zip_update_rejects_zip_slip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROTAL_HOME", str(tmp_path / "home_brotal"))
    install_dir = tmp_path / "brotal-app"
    _make_fake_install(install_dir, version="1.6.1")

    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escaped.txt", "pwned")
        zf.writestr("brotal-core/backend/app/main.py", "# bad\n")
        zf.writestr("brotal-core/frontend/package.json", "{}\n")

    code = updater.run_update(
        install_dir,
        zip_file=evil_zip,
        force=True,
        skip_running_check=True,
        skip_deps=True,
    )
    assert code == 1
    assert not (tmp_path / "escaped.txt").exists()
    assert (install_dir / "VERSION").read_text(encoding="utf-8").strip() == "1.6.1"


def test_git_update_fast_forward_and_dirty_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROTAL_HOME", str(tmp_path / "home_brotal"))

    remote_bare = tmp_path / "origin.git"
    seed_repo = tmp_path / "seed"
    user_clone = tmp_path / "user-brotal"

    def git(cwd: Path, *args: str) -> None:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", *args], cwd=str(cwd), env=env, check=True, capture_output=True)

    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote_bare)], check=True, capture_output=True)
    seed_repo.mkdir()
    git(seed_repo, "init", "-b", "main")
    _make_fake_install(seed_repo, version="1.6.1")
    git(seed_repo, "add", ".")
    git(seed_repo, "commit", "-m", "v1.6.1")
    git(seed_repo, "remote", "add", "origin", str(remote_bare))
    git(seed_repo, "push", "-u", "origin", "main")

    # Clonar copia del usuario y guardar un .env local no trackeado
    subprocess.run(["git", "clone", "-b", "main", str(remote_bare), str(user_clone)], check=True, capture_output=True)
    (user_clone / ".env").write_text('GEMINI_API_KEY="user-key"\n', encoding="utf-8")

    # Publicar v1.7.0 en el remoto
    (seed_repo / "VERSION").write_text("1.7.0\n", encoding="utf-8")
    (seed_repo / "backend" / "app" / "main.py").write_text("# v1.7.0 git\n", encoding="utf-8")
    git(seed_repo, "add", ".")
    git(seed_repo, "commit", "-m", "v1.7.0")
    git(seed_repo, "push", "origin", "main")

    # 1. Si hay archivo trackeado sucio, se niega a actualizar sin perder el cambio
    (user_clone / "backend" / "app" / "main.py").write_text("# local edit\n", encoding="utf-8")
    dirty_code = updater.run_update(user_clone, skip_running_check=True, skip_deps=True)
    assert dirty_code == 1
    assert (user_clone / "backend" / "app" / "main.py").read_text(encoding="utf-8") == "# local edit\n"

    # 2. Al revertir el archivo trackeado, actualiza con --ff-only preservando .env
    git(user_clone, "checkout", "--", "backend/app/main.py")
    ok_code = updater.run_update(user_clone, skip_running_check=True, skip_deps=True)
    assert ok_code == 0
    assert (user_clone / "VERSION").read_text(encoding="utf-8").strip() == "1.7.0"
    assert (user_clone / ".env").read_text(encoding="utf-8") == 'GEMINI_API_KEY="user-key"\n'

    # 3. Si la rama local diverge del remoto, --ff-only rechaza limpiamente sin destruir commits locales
    (user_clone / "backend" / "app" / "main.py").write_text("# local commit\n", encoding="utf-8")
    git(user_clone, "add", "backend/app/main.py")
    git(user_clone, "commit", "-m", "local diverged commit")

    (seed_repo / "VERSION").write_text("1.8.0\n", encoding="utf-8")
    git(seed_repo, "add", "VERSION")
    git(seed_repo, "commit", "-m", "v1.8.0")
    git(seed_repo, "push", "origin", "main")

    diverged_code = updater.run_update(user_clone, skip_running_check=True, skip_deps=True)
    assert diverged_code == 1
    assert (user_clone / "backend" / "app" / "main.py").read_text(encoding="utf-8") == "# local commit\n"


def test_check_only_exit_codes_with_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brotal_home = tmp_path / "home_brotal"
    brotal_home.mkdir()
    monkeypatch.setenv("BROTAL_HOME", str(brotal_home))
    monkeypatch.delenv("BROTAL_DISABLE_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("BROTAL_NO_UPDATE_CHECK", raising=False)

    install_dir = tmp_path / "brotal-app"
    _make_fake_install(install_dir, version="1.6.1")

    cache_file = brotal_home / "version_check.json"
    cache_file.write_text(
        json.dumps(
            {
                "checked_at_ts": time.time(),
                "checked_at": "2026-12-26T20:00:00+00:00",
                "ok": True,
                "latest_version": "1.7.0",
                "release_url": "https://github.com/brotal-study/brotal-core/releases/tag/v1.7.0",
                "release_name": "v1.7.0",
                "published_at": None,
            }
        ),
        encoding="utf-8",
    )

    assert updater.check_only(install_dir, updater.DEFAULT_REPO, updater.DEFAULT_BRANCH, quiet=True) == 10

    (install_dir / "VERSION").write_text("1.7.0\n", encoding="utf-8")
    assert updater.check_only(install_dir, updater.DEFAULT_REPO, updater.DEFAULT_BRANCH, quiet=True) == 0
