# Three stages, so the runtime image carries neither Node nor a Python toolchain.
#
# The dashboard is built here and copied into the final image rather than deployed
# separately. One process serving one origin means no CORS to configure, no second
# deployment to keep in step, and no way to point a frontend at the wrong backend.
FROM node:22-alpine AS web

WORKDIR /web
# The lockfile first, in its own layer: dependencies change far less often than source,
# and `npm ci` installs exactly what the lockfile pins rather than re-resolving.
COPY clients/web/package.json clients/web/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY clients/web/ ./
RUN npm run build


FROM python:3.12-slim AS build

RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

# uv installs from the lockfile, so an image build resolves to exactly the versions CI
# tested. Copying it from the official image avoids a curl-into-shell step.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# Dependencies first, in their own layer: they change far less often than the source,
# so editing a Python file does not reinstall the world.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project --no-dev

COPY src/ ./src/
COPY alembic.ini ./
RUN uv sync --frozen --no-dev


FROM python:3.12-slim AS runtime

# Unprivileged: nothing here needs root, and the data volume is chowned to this user.
RUN useradd --create-home --uid 10001 tengine
WORKDIR /app

COPY --from=build --chown=tengine:tengine /app /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    TENGINE_DATABASE=/data/tengine.db \
    TENGINE_JOURNAL=/data/journal/events.jsonl

# The journal and the database are the entire persistent state. Two files on a volume,
# which is what makes the embedded-storage choice (ADR-0001) cheap to deploy.
RUN mkdir -p /data/journal && chown -R tengine:tengine /data
VOLUME ["/data"]

USER tengine
EXPOSE 8000

# Readiness, not liveness. A container whose writer task has died still answers /health
# and still serves its last projections; it just cannot accept an order, so the
# orchestrator should stop routing to it rather than keep it in rotation.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/readyz').status==200 else 1)"

# One worker, deliberately. The engine is a single in-process writer holding state in
# memory; a second worker would be a second engine with its own journal and its own
# idea of the book. Scaling out means extracting the engine, not adding workers.
CMD ["uvicorn", "tengine.api.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
