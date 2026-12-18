# syntax=docker/dockerfile:1
# Pin the base by digest in production (Dependabot keeps it current):
#   FROM python:3.11-slim@sha256:<digest>
ARG PYTHON_IMAGE=python:3.11-slim

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY requirements.txt .
# Hash-checked install of runtime dependencies only (no test tools in the image)
RUN python -m venv /venv && /venv/bin/pip install --require-hashes -r requirements.txt \
 && /venv/bin/pip uninstall -y setuptools pip   # the app needs no installer or build tools at runtime

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/venv/bin:$PATH PORT=8000
# Security updates for OS packages, and no packaging tools in the runtime image (smaller attack surface;
# Trivy flags the setuptools/wheel versions bundled with the base image).
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y setuptools wheel pip \
 && useradd --create-home --uid 10001 appuser && mkdir -p /srv/data && chown appuser /srv/data
WORKDIR /srv
COPY --from=build /venv /venv
COPY --chown=appuser app ./app
COPY --chown=appuser salesforce_clone ./salesforce_clone
COPY --chown=appuser sample_data ./sample_data
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://localhost:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=4)"
# Schema migrations run as a separate job (python -m app.cli migrate), not at web start-up.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*' --no-server-header"]
