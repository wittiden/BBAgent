FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY mx_projection.py ./
COPY contracts ./contracts
COPY coordinator_app ./coordinator_app

RUN mkdir -p /app/data
ENV PATH="/app/.venv/bin:$PATH"

CMD ["python", "-m", "coordinator_app.main"]
