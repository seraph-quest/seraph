# Reviewed Cordis runtime for goal research (#1008). The `cordis` build context
# is runtime/cordis (Compose additional_contexts). Only reviewed sources and the
# lockfile are copied; dependencies come from `npm ci` and the build writes the
# hash-pinned dist/build-manifest.json the backend verifies before starting it.
# Pinned by the multi-arch OCI index digest of node:24.13.1-bookworm-slim
# (resolved from Docker Hub on 2026-10-16; linux/amd64, arm64, ppc64le, s390x).
FROM node:24.13.1-bookworm-slim@sha256:a81a03dd965b4052269a57fac857004022b522a4bf06e7a739e25e18bce45af2 AS cordis-build
WORKDIR /runtime/cordis
COPY --from=cordis package.json package-lock.json profile.json tsconfig.json ./
COPY --from=cordis scripts ./scripts
COPY --from=cordis src ./src
COPY --from=cordis connectors ./connectors
RUN test "$(node --version)" = "v24.13.1" && test "$(npm --version)" = "11.8.0" \
    && npm ci --ignore-scripts --no-audit --no-fund && npm run build

# Build stage: compile any Python sdists without shipping gcc/g++ in the runtime image.
# uv is pinned to the verified local toolchain version (0.10.9; replace with an
# OCI digest pin once resolved against ghcr.io).
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS python-build
COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /uvx /bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc g++ \
    && rm -rf /var/lib/apt/lists/*

ADD . /app
WORKDIR /app
# The environment belongs to the runtime user (dev's `uv sync --inexact` updates it),
# changed in the same layer so the image does not carry it twice.
RUN uv sync --frozen && chown -R 10001:10001 /app/.venv

# Use a Python image with uv pre-installed (no compilers in the final runtime stage).
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /uvx /bin/

RUN apt update
# bubblewrap is the agent command sandbox (#1135, ADR-038). The backend probes it
# before the first command and blocks commands with a typed reason when it cannot run.
# iproute2 provides `ip` for agent network isolation (#1130 slice 2).
# Debian bookworm ships `passt` only in bookworm-backports (not main), so do not
# install it unconditionally here; hosts without pasta degrade with pasta_missing.
RUN apt install -y --no-install-recommends git curl bubblewrap iproute2

# Playwright/Chromium system dependencies
RUN apt install -y --no-install-recommends \
    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 \
    libcups2 libdrm2 libdbus-1-3 libxkbcommon0 libatspi2.0-0 \
    libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
    libgbm1 libpango-1.0-0 libcairo2 libasound2 \
    && rm -rf /var/lib/apt/lists/*

# Non-root runtime user with a fixed uid/gid (#1135). Compose's one-shot
# `backend-<env>-ownership` service gives every writable mount to 10001:10001
# before the backend starts, so an install written by the earlier root image
# keeps working; container_ownership.py is that step.
RUN groupadd --system --gid 10001 seraph \
    && useradd --system --uid 10001 --gid 10001 --home-dir /home/seraph --create-home \
       --shell /usr/sbin/nologin seraph

# Copy the project into the image
ADD . /app
RUN mkdir -p /app/data /app/logs /app/workspace-lifecycle \
    && chown 10001:10001 /app/data /app/logs /app/workspace-lifecycle

# Copy the pre-synced environment from the build stage (owned by 10001:10001).
WORKDIR /app
COPY --from=python-build --chown=10001:10001 /app/.venv /app/.venv

# Install Playwright Chromium browser where the non-root runtime user can read it.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN uv run playwright install chromium

# The backend resolves the Cordis package at /runtime/cordis (parents of
# src/runtime_plugins/composition.py) and starts it with CORDIS_NODE_PATH.
COPY --from=cordis-build /usr/local/bin/node /usr/local/bin/node
COPY --from=cordis-build /runtime/cordis /runtime/cordis
ENV CORDIS_NODE_PATH=/usr/local/bin/node

USER 10001:10001
# The container preflight checks the mounts' ownership and probes the sandbox here.
ENV SERAPH_CONTAINER_IMAGE=backend

# The managed entry (#1210). It refuses to be PID 1: run the container with an init (`init: true`, `--init`).
CMD [".venv/bin/python", "-I", "-B", "managed_entry.py", "--host", "0.0.0.0", "--port", "8003"]
