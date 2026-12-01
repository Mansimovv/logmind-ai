# syntax=docker/dockerfile:1.7
# One image, four roles (selected by the compose `command`): api, worker, bot, migrate.

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first, so source changes do not invalidate this layer.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev --extra claude-code
COPY pyproject.toml uv.lock alembic.ini README.md ./
COPY app ./app
COPY migrations ./migrations
# uv only rebuilds a cached local project when pyproject.toml changes, not when its sources do;
# force the rebuild so the image never ships a stale wheel of the app.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --extra claude-code --reinstall-package logmind

FROM python:3.12-slim-bookworm AS runtime
RUN groupadd --system --gid 10001 logmind \
    && useradd --system --uid 10001 --gid logmind --no-create-home --shell /usr/sbin/nologin logmind
WORKDIR /app
COPY --from=build --chown=root:root /app/.venv /app/.venv
COPY --from=build --chown=root:root /app/alembic.ini /app/alembic.ini
COPY --from=build --chown=root:root /app/migrations /app/migrations
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER logmind
EXPOSE 8000
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-server-header"]
