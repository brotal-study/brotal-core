"""Tests de versionado centralizado y GET /api/system/version."""
from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_app_version, version_cache_path
from app.services import version_check


def test_centralized_version_and_health(client: TestClient) -> None:
    expected = get_app_version()
    assert expected != "0.0.0"
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["version"] == expected


def test_semver_comparison() -> None:
    assert version_check.is_newer_version("1.7.0", "1.6.1") is True
    assert version_check.is_newer_version("v1.6.2", "1.6.1") is True
    assert version_check.is_newer_version("2.0.0", "1.99.9") is True
    assert version_check.is_newer_version("1.7.0", "1.7.0-alpha.1") is True
    assert version_check.is_newer_version("1.7.0-alpha.2", "1.7.0-alpha.1") is True
    assert version_check.is_newer_version("1.7.0-beta.1", "1.7.0-alpha.9") is True

    assert version_check.is_newer_version("1.6.1", "1.6.1") is False
    assert version_check.is_newer_version("1.6.0", "1.6.1") is False
    assert version_check.is_newer_version("1.6.1-alpha.1", "1.6.1") is False
    assert version_check.is_newer_version("not-a-version", "1.6.1") is False
    assert version_check.is_newer_version(None, "1.6.1") is False


def test_system_version_detects_newer_github_release_and_caches_24h(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROTAL_DISABLE_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(version_check, "get_app_version", lambda: "1.6.1")

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url == httpx.URL(version_check.GITHUB_RELEASES_API_URL)
        return httpx.Response(
            200,
            json={
                "tag_name": "v1.7.0",
                "name": "Brotal v1.7.0",
                "html_url": "https://github.com/brotal-study/brotal-core/releases/tag/v1.7.0",
                "published_at": "2026-12-26T18:00:00Z",
            },
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def patched_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(version_check.httpx, "AsyncClient", patched_async_client)

    # Primera llamada consulta GitHub y guarda cache en ~/.brotal/version_check.json
    r1 = client.get("/api/system/version")
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["current_version"] == "1.6.1"
    assert body1["latest_version"] == "1.7.0"
    assert body1["update_available"] is True
    assert body1["cached"] is False
    assert body1["release_url"].endswith("/releases/tag/v1.7.0")
    assert body1["install_method"] in ("git", "zip")
    assert body1["platform"] in ("windows", "macos", "linux")
    assert calls == 1
    assert version_cache_path().is_file()

    # Segunda llamada dentro de 24h usa el cache sin volver a consultar GitHub
    r2 = client.get("/api/system/version")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["cached"] is True
    assert body2["update_available"] is True
    assert calls == 1

    # Si el usuario ya actualizo a 1.7.0, incluso con cache activo update_available pasa a False
    monkeypatch.setattr(version_check, "get_app_version", lambda: "1.7.0")
    r3 = client.get("/api/system/version")
    assert r3.status_code == 200
    assert r3.json()["update_available"] is False
    assert calls == 1


def test_system_version_falls_back_to_main_version_when_no_release(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROTAL_DISABLE_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(version_check, "get_app_version", lambda: "1.6.1")

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if str(request.url) == version_check.GITHUB_RELEASES_API_URL:
            return httpx.Response(404, json={"message": "Not Found"})
        if str(request.url) == version_check.GITHUB_MAIN_VERSION_URL:
            return httpx.Response(200, text="1.6.2\n")
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        version_check.httpx,
        "AsyncClient",
        lambda *a, **kw: real_async_client(*a, **{**kw, "transport": transport}),
    )

    resp = client.get("/api/system/version")
    assert resp.status_code == 200
    body = resp.json()
    assert body["latest_version"] == "1.6.2"
    assert body["update_available"] is True
    assert len(seen_urls) == 2


def test_system_version_is_silent_when_offline_or_timeout(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROTAL_DISABLE_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(version_check, "get_app_version", lambda: "1.6.1")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("network unreachable", request=request)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        version_check.httpx,
        "AsyncClient",
        lambda *a, **kw: real_async_client(*a, **{**kw, "transport": transport}),
    )

    resp = client.get("/api/system/version")
    assert resp.status_code == 200
    body = resp.json()
    assert body["current_version"] == "1.6.1"
    assert body["latest_version"] is None
    assert body["update_available"] is False


def test_system_version_refreshes_expired_cache(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROTAL_DISABLE_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(version_check, "get_app_version", lambda: "1.6.1")

    # Escribir cache vencido (hace 25 horas)
    cache_file: Path = version_cache_path()
    cache_file.write_text(
        json.dumps(
            {
                "checked_at_ts": time.time() - (25 * 3600),
                "checked_at": "2026-12-25T00:00:00+00:00",
                "ok": True,
                "latest_version": "1.6.1",
                "release_url": version_check.DEFAULT_RELEASES_URL,
                "release_name": "v1.6.1",
                "published_at": None,
            }
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"tag_name": "v1.8.0", "name": "v1.8.0"})

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        version_check.httpx,
        "AsyncClient",
        lambda *a, **kw: real_async_client(*a, **{**kw, "transport": transport}),
    )

    resp = client.get("/api/system/version")
    assert resp.status_code == 200
    body = resp.json()
    assert body["cached"] is False
    assert body["latest_version"] == "1.8.0"
    assert body["update_available"] is True
