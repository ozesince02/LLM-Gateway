# Multi-stage build: the `builder` stage has uv and resolves/installs
# dependencies into a venv; the runtime stage copies only that venv and the
# source tree, so the final image doesn't carry uv, build caches, or
# dev-dependencies (pytest, ruff).

FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.11.31 /uv /uvx /usr/local/bin/
WORKDIR /app

# Copy dependency manifests first so this layer is cached across source
# code changes that don't touch dependencies.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev

FROM python:3.12-slim
RUN useradd --create-home --uid 1000 prism
WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src
COPY data ./data

ENV PATH="/app/.venv/bin:${PATH}"
USER prism
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request as u; u.urlopen('http://localhost:8080/health', timeout=2)" || exit 1

CMD ["uvicorn", "prism.api.app:app", "--host", "0.0.0.0", "--port", "8080"]
