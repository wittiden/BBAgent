FROM node:22-alpine AS frontend

WORKDIR /app

COPY services/web/package.json services/web/package-lock.json ./
RUN npm ci

COPY services/web/index.html services/web/tsconfig.json services/web/vite.config.js ./
COPY services/web/src ./src
RUN npm run build

FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils \
    && rm -rf /var/lib/apt/lists/*

COPY services/web/pyproject.toml services/web/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY services/web/backend ./backend
COPY services/bank/app/mx_schemas ./mx_schemas
COPY --from=frontend /app/dist ./dist
ENV PATH="/app/.venv/bin:$PATH"

RUN useradd --create-home --shell /bin/sh appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8000"]
