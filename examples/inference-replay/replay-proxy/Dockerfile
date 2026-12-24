# Build args so this can be rebuilt from a mirrored base; see
# deploy/kube-proxy/Dockerfile for the reasoning. Defaults are upstream.
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS builder

ENV GOTOOLCHAIN=local

ARG TARGETOS
ARG TARGETARCH

WORKDIR /src
COPY go.mod main.go ./
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} \
    go build -trimpath -ldflags="-s -w" -o /out/replay-proxy . \
    && test -f /out/replay-proxy \
    && install -d -m 0755 /out/data \
    && install -d -m 0755 /out/licenses/go \
    && cp "$(go env GOROOT)/LICENSE" /out/licenses/go/LICENSE

FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}

COPY --from=builder /out/replay-proxy /usr/local/bin/replay-proxy
COPY --from=builder --chown=65532:65532 /out/data /data
COPY --from=builder /out/licenses/ /usr/share/licenses/replay-proxy/

USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/replay-proxy"]
