# syntax=docker/dockerfile:1

# ---- build stage: install the package and its dependencies into a venv ----
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build

WORKDIR /app

# README.md is required at build time: pyproject.toml declares it as the package
# readme and hatchling embeds it into the wheel metadata.
COPY README.md pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev --extra graph

COPY src ./src
# --no-editable: the wheel is installed into the venv, so the runtime stage can
# ship the venv alone without the source tree.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --extra graph

# ---- runtime stage ----
FROM python:3.12-slim-bookworm AS runtime

# git: graph_build clones repositories; graphifyy: the [graph] extra.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Run as a non-root user.
RUN groupadd --system gh-mcp && useradd --system --gid gh-mcp gh-mcp

COPY --from=build --chown=gh-mcp:gh-mcp /app/.venv /app/.venv
COPY --chown=gh-mcp:gh-mcp LICENSE README.md /app/

# Designated mount point for anything the server persists (today: nothing;
# mount a volume here before adding a cache or state directory).
RUN mkdir -p /app/data && chown gh-mcp:gh-mcp /app/data

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    GH_MCP_DATA_DIR=/app/data

USER gh-mcp
WORKDIR /app
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import socket; socket.create_connection(('127.0.0.1', 8080), timeout=3)"

# GITHUB_PAT/GITHUB_TOKEN and GH_MCP_BEARER_TOKEN are provided at run time:
#   docker run -e GITHUB_PAT=... -e GH_MCP_BEARER_TOKEN=... -p 8080:8080 gh-mcp
ENTRYPOINT ["gh-mcp-http", "--host", "0.0.0.0", "--port", "8080"]
