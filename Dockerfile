# syntax=docker/dockerfile:1.29
ARG PYTHON_BUILD_IMAGE=dhi.io/python:3.13-debian13-dev
ARG PYTHON_RUNTIME_IMAGE=dhi.io/python:3.13-debian13
# uv is pinned by digest: it runs with the build's network access and writes the
# environment that ships. The Python images stay on tags so that a rebuild picks
# up Docker's security rebuilds; `make scan` reports what a build contains.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM ${PYTHON_BUILD_IMAGE} AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# --locked fails the build when uv.lock does not match pyproject.toml, where
# --frozen would install from a stale lock without saying so.
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --locked --no-dev --no-install-project

FROM ${PYTHON_RUNTIME_IMAGE}

ARG APP_UID=65532
ARG APP_GID=65532

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:/opt/python/bin:$PATH" \
    AIFOUNDRY_CONFIG_PATH=/app/examples/foundry.json \
    HOME=/tmp

WORKDIR /app

COPY --chown=${APP_UID}:${APP_GID} --from=builder /app/.venv /app/.venv
COPY --chown=${APP_UID}:${APP_GID} app ./app
COPY --chown=${APP_UID}:${APP_GID} examples/foundry.json ./examples/foundry.json
COPY --chown=${APP_UID}:${APP_GID} examples/foundry.keyless.json ./examples/foundry.keyless.json

EXPOSE 8000

# Bytecode is compiled here, by the interpreter that will run it, because the
# read-only container can never write any: without it every start compiles
# about 330 modules from source. Hash-checked bytecode is reproducible, does
# not depend on file times surviving a copy, and is never used for a source
# file it does not match, such as one mounted over the image's.
# The standard library is root's; the modules the server loads are compiled
# (the runtime image has no shell, hence the exec form).
USER 0:0
RUN --mount=type=bind,source=scripts/compile_stdlib_in_use.py,target=/tmp/compile_stdlib_in_use.py \
    ["python", "/tmp/compile_stdlib_in_use.py"]

USER ${APP_UID}:${APP_GID}

RUN ["python", "-m", "compileall", "-q", "-j0", "--invalidation-mode", "checked-hash", "/app/app", "/app/.venv"]

# While starting, probe every 250 ms (Docker Engine 25+; an older engine ignores
# --start-interval and probes every 10 s) so `docker compose up --wait` returns
# as soon as the server answers, not 5 s later. This is the only healthcheck:
# the compose files leave theirs out, because Compose 2.24 to 5.0 refuses
# start_interval in a compose file on an engine older than 25, and Compose
# before 2.21 rejects the key (0.25s here: hadolint rejects "ms").
HEALTHCHECK --interval=10s --timeout=3s --start-period=30s --start-interval=0.25s --retries=10 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/foundry/health', timeout=2).close()"]

CMD ["/app/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
