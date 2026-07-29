# Multi-stage build: the `builder` stage has uv and resolves/installs
# dependencies into a venv; the runtime stage copies only that venv and the
# source tree, so the final image doesn't carry uv, build caches, or
# dev-dependencies (pytest, ruff).

FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.11.31 /uv /uvx /usr/local/bin/
WORKDIR /app

# Copy dependency manifests first so this layer is cached across source
# code changes that don't touch dependencies. alembic ships as a main
# dependency (not --group dev) because docker-entrypoint.sh runs it in this
# same runtime image.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev

# Bake the embedding model into the image at build time (docs/decisions.md
# ADR-004/ADR-020): the running gateway must never depend on a model-hub
# download at startup, or "fully offline demo" stops being true the moment
# the demo network is unavailable. Cached in the image layer, downloaded once
# per image build, not once per container start.
ENV HF_HOME=/opt/hf-cache
# Must match Settings.embedding_model_name's default (src/prism/config/settings.py) —
# baking a different model here silently defeats the "no model-hub network
# access at runtime" guarantee ADR-004/ADR-020 claim, since the app would
# fall back to downloading its actual configured model at startup instead.
RUN .venv/bin/python -c \
    "from sentence_transformers import SentenceTransformer; SentenceTransformer('paraphrase-MiniLM-L6-v2')"

FROM python:3.12-slim
RUN useradd --create-home --uid 1000 prism
WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder --chown=prism:prism /opt/hf-cache /opt/hf-cache
COPY --from=builder /app/src /app/src
COPY data ./data
COPY alembic ./alembic
COPY alembic.ini ./
COPY docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh

ENV PATH="/app/.venv/bin:${PATH}"
ENV HF_HOME=/opt/hf-cache
USER prism
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request as u; u.urlopen('http://localhost:8080/health', timeout=2)" || exit 1

ENTRYPOINT ["./docker-entrypoint.sh"]
