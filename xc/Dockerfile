# XCAGI Backend Dockerfile
# Multi-stage build for optimized production image

# Keep the official Rust toolchain on the target architecture. Debian's cargo
# and rustc currently resolve to 1.85.1, below the locked SQLite crates' MSRV.
FROM rust:1.96.0-slim-trixie@sha256:c37af730be4fd8104cbf9aedbd6ab259e51ca2d5437817a0f8680edf66ac6c28 AS rust-toolchain

# Exact current python:3.11-slim index; use the same Debian/glibc base for all
# Python stages so build-time native wheels remain compatible with production.
FROM python:3.11-slim-trixie@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS rust-python-builder
COPY --from=rust-toolchain /usr/local/cargo /usr/local/cargo
COPY --from=rust-toolchain /usr/local/rustup /usr/local/rustup
ENV CARGO_HOME=/usr/local/cargo \
    RUSTUP_HOME=/usr/local/rustup \
    RUSTUP_TOOLCHAIN=1.96.0 \
    PATH=/usr/local/cargo/bin:$PATH
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && rustc --version | grep -E '^rustc 1\.96\.0 ' \
    && cargo --version | grep -E '^cargo 1\.96\.0 '

# ============================================
# Stage 1: Builder
# ============================================
FROM rust-python-builder AS builder

WORKDIR /build

# 生产镜像用 server-api 锁定依赖；XCAGI/requirements.txt 含 -e .. 仅适合本地 editable 安装
COPY requirements-server-api.txt requirements.txt
COPY packages /build/packages
COPY ops/deploy/requirements-memory-runtime.txt memory-requirements.txt

RUN --mount=type=cache,target=/root/.cache/pip \
    pip wheel --no-cache-dir --wheel-dir /build/wheels -r requirements.txt -r memory-requirements.txt

# ============================================
# Stage 2: Production
# ============================================
FROM python:3.11-slim-trixie@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS production

LABEL maintainer="XCAGI Team"
LABEL version="1.0.2.6"
LABEL description="XCAGI AI Employee - 基于 AI 的单据智能处理员工"

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

# Keep LangGraph imports on the audited source tree (same gate as Dockerfile.fhd-api).
ENV PYTHONPATH=/app/packages/xcagi_langgraph_core:/app/packages/xcagi_langgraph_checkpoint:/app/packages/xcagi_langgraph_checkpoint_backends/checkpoint-sqlite:/app/packages/xcagi_langgraph_checkpoint_backends/checkpoint-postgres:/app/packages/xcagi_langgraph_prebuilt:/app/packages/xcagi_langgraph_sdk

COPY --from=builder /build/wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels \
    && pip install --no-cache-dir --upgrade 'wheel>=0.46.2' 'jaraco.context>=6.1.0' 'setuptools>=78.0.0'

COPY --chown=appuser:appuser . .
RUN python scripts/dev/provision_memory_model.py \
    && chown -R appuser:appuser /app/resources/models

RUN mkdir -p /app/data /app/uploads /app/logs \
    && chown -R appuser:appuser /app/data /app/uploads /app/logs

USER appuser

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:5000/health/readiness || exit 1

CMD ["gunicorn", "--config", "gunicorn_config.py", "run:app"]

# ============================================
# Stage 3: Development
# ============================================
FROM rust-python-builder AS development

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    XCAGI_ENV=development \
    FASTAPI_HOST=0.0.0.0 \
    FASTAPI_PORT=5000

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-server-api.txt requirements.txt
COPY packages /app/packages
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 5000

CMD ["python", "run.py"]
