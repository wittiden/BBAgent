FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY alembic ./alembic
COPY src ./src
COPY data ./data
ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8080

CMD ["sh", "-ec", "python -m knowledge.wait_for_db; alembic upgrade head; python -m knowledge.seed_data; if [ -n \"$OPENROUTER_API_KEY\" ] && [ \"${SEARCH_MODE:-lexical}\" != lexical ]; then python -m knowledge.backfill_embeddings || printf '%s\\n' embeddings_unavailable; fi; exec uvicorn knowledge.app:app --host 0.0.0.0 --port 8080"]
