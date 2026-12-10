# Gateway image. Phase 2 runs it as the one-off `migrate` service (alembic upgrade head);
# the proxy service (Phase 10) reuses it with a different command.
# Build context: proxy/ (see deploy/compose.yaml).

FROM ghcr.io/astral-sh/uv:0.13.13 AS uv

FROM python:3.12.16-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first, so code changes do not invalidate this layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12.16-slim
RUN useradd --system --uid 10001 --no-create-home gateway
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER gateway
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--ws", "none"]
