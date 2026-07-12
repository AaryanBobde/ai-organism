# syntax=docker/dockerfile:1.7
# AI Organism — business-grade container.
# Multi-stage: builder compiles wheels, runtime is slim with non-root user.

FROM python:3.12-slim AS builder
WORKDIR /build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY pyproject.toml constraints.txt README.md ./
COPY ai_organism ./ai_organism
RUN pip install --upgrade pip build \
 && pip wheel --wheel-dir /wheels ".[dashboard]"

FROM python:3.12-slim AS runtime
ARG AI_ORGANISM_UID=10001
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AI_ORGANISM_ROOT=/data \
    PATH=/opt/venv/bin:$PATH

# git powers the habitat loop (repo.sync/commit/push against a real repo).
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --uid ${AI_ORGANISM_UID} --create-home --shell /usr/sbin/nologin ai-organism \
 && mkdir -p /data && chown -R ai-organism:ai-organism /data

COPY --from=builder /wheels /wheels
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --no-index --find-links=/wheels ai-organism[dashboard] \
 && rm -rf /wheels

USER ai-organism
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys;\
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=2).status==200 else 1)"

# Default: run the dashboard. Override CMD to run `ai-organism run`, `ai-organism backup`, etc.
CMD ["uvicorn", "ai_organism.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
