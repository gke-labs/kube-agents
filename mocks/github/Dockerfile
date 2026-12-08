# The mock GitHub server image: an eval fixture, not a product image. See README.md.
#
# Build from this directory:
#   docker build --platform linux/amd64 -t <registry>/mock-github:<tag> mocks/github
#
# Bases come from images.json, the repository's image inventory, spelled as
# a2a/Dockerfile.worker spells them, so `make images-check` covers them.
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27-alpine
ARG DEBIAN_IMAGE=debian
ARG DEBIAN_VERSION=trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS builder
# Refuse to download a toolchain the pin above does not name (#1138).
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY go.mod ./
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -o /out/mock-github .

FROM ${DEBIAN_IMAGE}:${DEBIAN_VERSION}
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 65532 --home-dir /nonexistent --shell /usr/sbin/nologin mockgithub \
    && mkdir -p /data && chown mockgithub:mockgithub /data
COPY --from=builder /out/mock-github /usr/local/bin/mock-github
COPY seed /seed
ENV MOCK_GITHUB_SEED_DIR=/seed
EXPOSE 8080 8443
USER mockgithub
ENTRYPOINT ["/usr/local/bin/mock-github"]
