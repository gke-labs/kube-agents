# Build from repository root:
#   docker build -f mocks/llm/Dockerfile -t mock-llm:local .
#
# The base comes from images.json, matching hack/replay-proxy/Dockerfile so
# `make images-check` covers it.
ARG PYTHON_IMAGE=python
ARG PYTHON_VERSION=3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e
FROM ${PYTHON_IMAGE}:${PYTHON_VERSION}

WORKDIR /app
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
# Stdlib only: remove pip to keep the image surface minimal.
RUN pip uninstall -y pip \
    && ! python3 -c 'import pip' 2>/dev/null

COPY mocks/llm/__init__.py mocks/llm/server.py /app/mocks/llm/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app

USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["python3", "-m", "mocks.llm.server"]
