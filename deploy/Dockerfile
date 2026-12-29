# Image for the Python services. The compose file overrides `command:` to select which
# process runs (api / ingestor / worker / migrate); the default is the API.
FROM python:3.15-slim AS base
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# uv, version-pinned. Must be new enough to read uv.lock's format (lock `revision = 3`).
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv
# Install from uv.lock into a venv (/app/.venv, first on PATH) using the image's own CPython —
# never a downloaded one. Bytecode is compiled at build time because the k8s pods run with a
# read-only root FS and can't write __pycache__ later. No cache dir: nothing to reuse in a layer.
ENV UV_PYTHON=/usr/local/bin/python3 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app
# Third-party deps first, from the lockfile only (layer is reused until uv.lock changes).
# --frozen installs exactly what uv.lock pins — the versions CI tested and pip-audit scanned — and
# never re-resolves; `uv pip install .` would ignore the lock and take whatever PyPI serves today.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
# Then the project itself, as a regular (non-editable) wheel in site-packages. Console scripts
# (uvicorn / arq / alembic / actionsplane) land in /app/.venv/bin, which is on PATH.
RUN uv sync --frozen --no-dev --no-editable

# Drop privileges — this service holds GitHub credentials.
RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8000
CMD ["uvicorn", "actionsplane.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
