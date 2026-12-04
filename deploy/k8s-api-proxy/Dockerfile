ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27-alpine
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot

FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS builder

ENV GOTOOLCHAIN=local

ARG TARGETOS
ARG TARGETARCH
# The commit the image is built from, which `--version` and the startup log name;
# docker-publish-ghcr.yml passes the SHA the image is tagged with. A release
# retags that image without rebuilding, so an image names its commit, not X.Y.Z.
ARG KUBE_AGENTS_VERSION=dev

# The binary is k8s-api-proxy/cmd/k8s-api-proxy, the stock server with nothing of
# kube-agents linked in: the image for running the proxy outside a kube-agents install.
# deploy/kube-proxy/Dockerfile builds the image an install runs, which adds the task
# credential gate. The module replaces nothing, so it is the only directory copied.
WORKDIR /workspace

COPY k8s-api-proxy/go.mod k8s-api-proxy/go.sum ./
RUN go mod download

COPY k8s-api-proxy/ ./
# Written under /out, not /workspace, so the output path can never be a directory the
# COPY above created: go build -o into a directory puts the binary inside it, which
# would ship the directory as the entrypoint. The test fails the build if the output
# is ever not a regular file.
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} \
    go build -a -ldflags="-s -w -X main.version=${KUBE_AGENTS_VERSION:-dev}" -o /out/k8s-api-proxy ./cmd/k8s-api-proxy/ \
    && test -f /out/k8s-api-proxy

FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}

WORKDIR /
COPY --from=builder /out/k8s-api-proxy /usr/local/bin/k8s-api-proxy

USER 10000:10000

ENTRYPOINT ["/usr/local/bin/k8s-api-proxy"]
