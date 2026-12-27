"""Entrypoint FastAPI de Brotal (v1.0)."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.cloud.quota import QuotaExceededError, ServiceBudgetPausedError
from app.config import CORS_ORIGINS, REPO_ROOT, get_app_version
from app.db.database import close_db_pool, init_db
from app.routers import (
    billing,
    chat,
    courses,
    jobs,
    profile,
    quota,
    registry,
    settings,
    study,
    system,
)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db()
    try:
        yield
    finally:
        close_db_pool()


app = FastAPI(title="Brotal API", version=get_app_version(), lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(QuotaExceededError)
async def handle_quota_exceeded(_request: Request, exc: QuotaExceededError) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": exc.to_dict()},
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )


@app.exception_handler(ServiceBudgetPausedError)
async def handle_service_budget_paused(_request: Request, exc: ServiceBudgetPausedError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": exc.to_dict()},
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok", "version": app.version}


app.include_router(system.router, prefix="/api")
app.include_router(system.capabilities_router, prefix="/api/v1")
app.include_router(quota.router, prefix="/api/v1")
app.include_router(billing.router, prefix="/api/v1")
app.include_router(jobs.router, prefix="/api/v1")
app.include_router(profile.router, prefix="/api/v1")
app.include_router(settings.router, prefix="/api/v1")
app.include_router(registry.router, prefix="/api/v1")
app.include_router(courses.router, prefix="/api/v1")
app.include_router(study.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")

FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"
if (FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="frontend-assets")


@app.get("/{full_path:path}", include_in_schema=False)
def serve_spa(full_path: str) -> FileResponse:
    if full_path.startswith("api/") or full_path in ("openapi.json", "docs", "redoc"):
        raise HTTPException(status_code=404, detail="Not Found")
    index_file = FRONTEND_DIST / "index.html"
    if not index_file.is_file():
        raise HTTPException(
            status_code=404,
            detail="Frontend build not found in frontend/dist. Run `npm run build` in frontend/ or `./brotal`.",
        )
    if full_path:
        candidate = (FRONTEND_DIST / full_path).resolve()
        if candidate.is_file() and str(candidate).startswith(str(FRONTEND_DIST.resolve())):
            return FileResponse(candidate)
    return FileResponse(
        index_file,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )
