# Minimal Go mock GitHub Enterprise Server + token broker for local kind evals.
#
# Build from the repository root:
#   docker build --platform linux/amd64 -t <registry>/mock-github:<tag> .evals/mocks/github
#
# Bases come from images.json so `make images-check` and `scripts/check_dockerfile_sources.py`
# keep them pinned alongside the rest of the repository.
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG DEBIAN_IMAGE=debian
ARG DEBIAN_VERSION=trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS build
# Refuse to download a toolchain the pin above does not name (#1138).
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY go.mod ./
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-w -s" -o /out/mock-github .

# Runtime needs git (and its git-http-backend CGI helper) for smart-HTTP clone/push.
FROM ${DEBIAN_IMAGE}:${DEBIAN_VERSION}
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin mockgithub \
    && install -d -o 10001 -g 10001 /var/lib/mock-github
COPY --from=build /out/mock-github /usr/local/bin/mock-github
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/mock-github"]
