# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /bin/

ENV PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app

# Fixed non-root uid/gid. The uid for the GPG keyring is decided in M3.
RUN groupadd -g 10001 app && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY alembic.ini ./
COPY src ./src

# Test stage: same image plus dev dependencies. Tests are bind-mounted by compose (not copied).
FROM base AS test
RUN uv sync --locked --no-install-project
USER 10001:10001

# Runtime stage (last, so it is the default build target).
FROM base AS runtime
USER 10001:10001
EXPOSE 8000
# If the migration fails, sh exits non-zero and uvicorn never starts.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn secondbrain.main:app --host 0.0.0.0 --port 8000"]
