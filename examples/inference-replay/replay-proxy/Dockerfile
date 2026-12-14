# Build args so this can be rebuilt from a mirrored base; see
# deploy/docker/Dockerfile for the reasoning. Defaults are upstream.
ARG PYTHON_IMAGE=python
ARG PYTHON_VERSION=3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e
FROM ${PYTHON_IMAGE}:${PYTHON_VERSION}
WORKDIR /app
# The upgrade takes the fixes Debian has published since the base image was
# built.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
# pip installs the pinned requirements and then removes itself: nothing runs it
# after the build, and the packages it vendors are the image's Python findings
# in a scan.
#
# Then the license files of each package that is left go to
# /usr/share/licenses/python-packages, and the build fails on a package that
# carries none. python_notices.py is a copy of hack/licenses/python_notices.py,
# which this build context does not reach; tests/test_python_notices.py holds
# the two identical.
COPY requirements.txt .
COPY python_notices.py /tmp/python_notices.py
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall -y pip \
    && ! python3 -c 'import pip' 2>/dev/null \
    && python3 -B /tmp/python_notices.py save /usr/share/licenses/python-packages \
    && rm /tmp/python_notices.py
COPY replay_proxy.py .
EXPOSE 8080
CMD ["uvicorn", "replay_proxy:app", "--host", "0.0.0.0", "--port", "8080"]

