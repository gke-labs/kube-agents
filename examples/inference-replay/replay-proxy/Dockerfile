# Build args so this can be rebuilt from a mirrored base; see
# deploy/docker/Dockerfile for the reasoning. Defaults are upstream.
ARG UBUNTU_IMAGE=ubuntu
ARG UBUNTU_VERSION=resolute@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
FROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION}
WORKDIR /app
# Restrict Ubuntu apt sources to main and universe components and apply
# current security updates.
RUN sed -i 's|^Components: .*|Components: main universe|' /etc/apt/sources.list.d/ubuntu.sources \
    && ! grep -Eq '^Components:.*\b(restricted|multiverse)\b' /etc/apt/sources.list.d/ubuntu.sources \
    && DEBIAN_FRONTEND=noninteractive apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates python3 \
    && rm -rf /var/lib/apt/lists/*
# python3-pip is installed transiently for this RUN and purged once the pinned
# requirements are installed: nothing runs pip after the build, and the
# packages it vendors are the image's Python findings when it stays.
#
# Then the license files of each package that is left go to
# /usr/share/licenses/python-packages, and the build fails on a package that
# carries none. python_notices.py is a copy of hack/licenses/python_notices.py,
# which this build context does not reach; tests/test_python_notices.py holds
# the two identical.
COPY requirements.txt .
COPY python_notices.py /tmp/python_notices.py
RUN DEBIAN_FRONTEND=noninteractive apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3-pip \
    && python3 -m pip install --break-system-packages --no-cache-dir -r requirements.txt \
    && DEBIAN_FRONTEND=noninteractive apt-get purge -y --auto-remove python3-pip \
    && rm -rf /var/lib/apt/lists/* \
    && ! python3 -c 'import pip' 2>/dev/null \
    && python3 -B /tmp/python_notices.py save /usr/share/licenses/python-packages \
    && rm /tmp/python_notices.py
COPY replay_proxy.py .
EXPOSE 8080
CMD ["uvicorn", "replay_proxy:app", "--host", "0.0.0.0", "--port", "8080"]

