# syntax=docker/dockerfile:1.7
# Contenedor de produccion para Brotal Cloud API (FastAPI + uvicorn + extras [cloud]).
# Uso local de prueba:
#   docker build -t brotal-cloud-api .
#   docker run --rm -p 8000:8000 --env-file .env.cloud brotal-cloud-api

FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build/backend

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY backend/pyproject.toml ./pyproject.toml
COPY backend/app ./app

RUN pip install --upgrade pip \
    && pip install ".[cloud]"


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app/backend" \
    APP_MODE="cloud" \
    BROTAL_HOME="/tmp/brotal" \
    BROTAL_REPO_ROOT="/app" \
    PORT="8000" \
    WEB_CONCURRENCY="2"

RUN groupadd --gid 10001 brotal \
    && useradd --uid 10001 --gid brotal --create-home --shell /usr/sbin/nologin brotal \
    && mkdir -p /app/backend /tmp/brotal \
    && chown -R brotal:brotal /app /tmp/brotal

COPY --from=builder --chown=brotal:brotal /opt/venv /opt/venv
COPY --chown=brotal:brotal VERSION /app/VERSION
COPY --chown=brotal:brotal fixtures /app/fixtures
COPY --chown=brotal:brotal backend/app /app/backend/app
COPY --chown=brotal:brotal backend/scripts /app/backend/scripts

WORKDIR /app/backend
USER brotal

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request; port = os.environ.get('PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3).read()" || exit 1

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers ${WEB_CONCURRENCY:-2} --proxy-headers --forwarded-allow-ips='*'"]
