# syntax=docker/dockerfile:1.7
# ORCA AI — production container image (Cloud Run service + migration Cloud Run Job).
#
#   docker build -t orca-ai:dev .                              # default: OpenAI SDK only
#   docker build --build-arg AI_EXTRAS=vertex -t orca-ai:dev .  # Gemini on Vertex AI only
#   docker build --build-arg AI_EXTRAS= -t orca-ai:dev .        # no AI SDK (MOCK provider only)
#
# Install ONLY the AI provider SDK(s) approved for the target environment (least software,
# least attack surface). Valid values: "", openai, anthropic, vertex, all-providers,
# or a comma list such as "openai,vertex".
#
# Notes
# * The base image is pinned by tag. For reproducible release builds, pin by digest as well
#   (python:3.13-slim-trixie@sha256:...) — CI resolves and records the digest it built from.
# * No HEALTHCHECK: Cloud Run ignores Docker HEALTHCHECK and uses the startup/liveness probes
#   defined in Terraform (GET /healthz). docker-compose defines its own healthcheck.
# * Migrations never run at container start. The same image runs `alembic upgrade head` as a
#   separate Cloud Run Job (see infrastructure/terraform/modules/jobs and docs/DEPLOYMENT.md).

ARG PYTHON_IMAGE=python:3.13-slim-trixie

# --------------------------------------------------------------------------------------------
# Stage 1: build a self-contained virtualenv (wheels only; nothing from this stage's toolchain
# is copied into the runtime image except /opt/venv).
# --------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ONLY_BINARY=asyncpg,uvloop,httptools,pydantic-core,watchfiles,websockets

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

WORKDIR /src
# README glob: pyproject declares readme = "README.md"; the glob keeps COPY from failing on a
# tree where it is absent (hatchling then reports the missing file explicitly).
COPY pyproject.toml README.m[d] ./
COPY app ./app

ARG AI_EXTRAS=openai
RUN pip install --no-cache-dir --upgrade pip \
 && if [ -n "${AI_EXTRAS}" ]; then \
        pip install --no-cache-dir ".[${AI_EXTRAS}]"; \
    else \
        pip install --no-cache-dir .; \
    fi \
 && find /opt/venv -name '__pycache__' -type d -prune -exec rm -rf {} + \
 && (python -m pip uninstall -y pip >/dev/null 2>&1 || true)

# --------------------------------------------------------------------------------------------
# Stage 2: minimal runtime (no compilers, no pip, non-root).
# --------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

ARG AI_EXTRAS=openai
LABEL org.opencontainers.image.title="orca-ai" \
      org.opencontainers.image.description="ORCA AI meeting intelligence service" \
      org.opencontainers.image.vendor="ORCA Rehab (internal)" \
      orca.ai-extras="${AI_EXTRAS}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    PORT=8080 \
    ORCA_LOG_JSON=true

RUN groupadd --system --gid 10001 orca \
 && useradd --system --uid 10001 --gid orca --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin orca \
 && (python -m pip uninstall -y pip setuptools wheel >/dev/null 2>&1 || true)

WORKDIR /srv/orca
COPY --from=builder /opt/venv /opt/venv
# Alembic config + migrations for the migration Cloud Run Job (same image, different command).
# Globs keep the build working while these are still being authored.
COPY alembic.in[i] ./
COPY migration[s] ./migrations/

USER 10001:10001
EXPOSE 8080

# Exec form; `exec` replaces the shell so uvicorn is PID 1 and receives SIGTERM directly.
# Cloud Run sends SIGTERM and allows ~10 s before SIGKILL → graceful shutdown timeout 8 s.
# --proxy-headers: Cloud Run terminates TLS at the Google front end and sets X-Forwarded-*.
CMD ["/bin/sh", "-c", "exec uvicorn --factory app.main:create_app --host 0.0.0.0 --port \"${PORT:-8080}\" --proxy-headers --forwarded-allow-ips='*' --no-server-header --timeout-graceful-shutdown 8 --log-level warning"]
