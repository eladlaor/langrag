# syntax=docker/dockerfile:1
# Weekly podcast sync, run as the Cloud Run Job `langrag-podcast-sync`:
#   python -m rag.feeds.sync_job --show <slug>
#
# Installs ONLY the `podcast-sync` uv group (the MCP server's slim closure plus a
# static ffmpeg for the Whisper fallback). Build context is the repo root:
#   docker build -f infra/podcast_sync/Dockerfile --platform linux/amd64 .
#
# The job writes transcripts under ./data/<slug>/podcasts/ relative to its
# working directory, the same layout the Mac pipeline uses, so stored chunk ids
# match the existing ones. On Cloud Run that directory is in-memory scratch.

ARG PYTHON_IMAGE=python:3.11-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.0

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy
WORKDIR /build
COPY pyproject.toml uv.lock ./
# --frozen: fail the build if uv.lock is out of sync with pyproject.toml.
RUN uv export --frozen --only-group podcast-sync --no-emit-project --no-hashes -o requirements.podcast-sync.txt \
    && uv venv --python /usr/local/bin/python3.11 /opt/venv \
    && VIRTUAL_ENV=/opt/venv uv pip install --no-cache --compile-bytecode -r requirements.podcast-sync.txt
COPY src/ /app/src/
RUN /opt/venv/bin/python -m compileall -q /app/src

FROM ${PYTHON_IMAGE}
ARG APP_UID=10001
RUN groupadd --system --gid ${APP_UID} podsync \
    && useradd --system --uid ${APP_UID} --gid podsync --no-create-home --shell /usr/sbin/nologin podsync \
    && mkdir /work && chown podsync:podsync /work
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder --chown=root:root /app/src /app/src
WORKDIR /work
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    LANGFUSE_ENABLED=false \
    RAG_TRANSCRIPTION_PROVIDER=local
USER podsync
ENTRYPOINT ["python", "-m", "rag.feeds.sync_job"]
