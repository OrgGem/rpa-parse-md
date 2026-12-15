# syntax=docker/dockerfile:1.7

FROM ghcr.io/astral-sh/uv:0.12.17 AS uv_bin

# ---- Stage 1: Reproducible dependency & package builder ----
FROM python:3.14-slim-trixie AS builder

COPY --from=uv_bin /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Install third-party dependencies first for optimal Docker layer caching
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Install the project non-editably into /app/.venv
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable


# ---- Stage 2: Minimal hardened runtime ----
FROM python:3.14-slim-trixie AS runtime

LABEL org.opencontainers.image.title="rpa-parse-md" \
      org.opencontainers.image.description="Zero-LibreOffice safe document conversion & archive extraction service" \
      org.opencontainers.image.source="https://github.com/OrgGem/rpa-parse-md"

# Apply Debian security patches and remove unnecessary package managers (pip/setuptools/wheel)
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /usr/local/lib/python3.14/ensurepip \
    && pip uninstall -y pip setuptools wheel 2>/dev/null || true

# Dedicated unprivileged user (numeric UID/GID for Kubernetes runAsNonRoot)
RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder --chown=root:appuser /app/.venv /app/.venv

RUN mkdir -p /tmp/rpa-parse-md-jobs \
    && chown 10001:10001 /tmp/rpa-parse-md-jobs \
    && chmod 0700 /tmp/rpa-parse-md-jobs

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8090 \
    JOB_STORAGE_DIR=/tmp/rpa-parse-md-jobs

USER 10001:10001

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"]

CMD ["rpa-parse-md"]
