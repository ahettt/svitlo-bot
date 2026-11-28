# Build stage: install the locked runtime dependencies and the bot into /app/.venv.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.8 /uv /bin/uv
# Precompile bytecode; copy out of the cache mount (hard links can't cross it);
# use the image's Python, never a downloaded one (the venv must work in the runtime stage).
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Dependencies in their own layer, rebuilt only when the lockfile changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# Runtime stage: just the virtualenv, run by an unprivileged user.
FROM python:3.12-slim
LABEL org.opencontainers.image.title="svitlo-bot"
# A fixed uid: scripts/deploy.sh gives the bind-mounted data/ directory to it on the server.
RUN groupadd --system --gid 10001 svitlo \
    && useradd --system --uid 10001 --gid svitlo --no-create-home svitlo
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
# The SQLite DB lives in /app/data (DB_PATH defaults to data/svitlo.db), normally a volume.
RUN install -d -o svitlo -g svitlo /app/data
ENV PATH="/app/.venv/bin:$PATH" \
    TZ=Europe/Kyiv \
    PYTHONUNBUFFERED=1
USER svitlo
CMD ["python", "-m", "svitlo"]
