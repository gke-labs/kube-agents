ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS builder

ENV GOTOOLCHAIN=local

ARG TARGETOS
ARG TARGETARCH
# The commit the image is built from, which `--version` and the startup log name;
# docker-publish-ghcr.yml passes the SHA the image is tagged with. A release
# retags that image without rebuilding, so an image names its commit, not X.Y.Z.
ARG KUBE_AGENTS_VERSION=dev

# The binary is kube-proxy/cmd/kube-proxy: the generic k8s-api-proxy server plus the task
# credential gate, which verifies with a2a/taskcred. kube-proxy/go.mod replaces both
# modules with ../k8s-api-proxy and ../a2a, so the three sit side by side as in the
# repository. Of a2a only the two packages the gate imports are copied, so a change
# elsewhere on the bus does not rebuild this image.
WORKDIR /workspace/kube-proxy

# go-fetch-retry runs a module fetch again on a transient Go module service
# error (hack/go_fetch_retry.sh, #9932); verification is unchanged.
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry

# go-licenses at the version hack/licenses/go.mod pins, built ahead of the
# sources so its layer caches.
COPY hack/licenses/go.mod hack/licenses/go.sum /licenses/
RUN go-fetch-retry go -C /licenses build -o /usr/local/bin/go-licenses github.com/google/go-licenses/v2

COPY k8s-api-proxy/go.mod k8s-api-proxy/go.sum /workspace/k8s-api-proxy/
COPY a2a/go.mod a2a/go.sum /workspace/a2a/
COPY kube-proxy/go.mod kube-proxy/go.sum ./
RUN go-fetch-retry go mod download

COPY k8s-api-proxy/ /workspace/k8s-api-proxy/
COPY a2a/lib/ /workspace/a2a/lib/
COPY a2a/taskcred/ /workspace/a2a/taskcred/
COPY kube-proxy/ ./
# The output keeps the name k8s-api-proxy, so the path the image's ENTRYPOINT runs is the
# one it has always been. It is written under /out, not /workspace: /workspace/k8s-api-proxy
# is the module's source directory here, and go build -o into a directory puts the binary
# inside it, which would ship the directory as the entrypoint. The test fails the build if
# the output is ever not a regular file.
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} \
    go build -trimpath -ldflags="-s -w -X main.version=${KUBE_AGENTS_VERSION:-dev}" -o /out/k8s-api-proxy ./cmd/kube-proxy/ \
    && test -f /out/k8s-api-proxy

# The license of each Go module in the binary, with the other license and
# notice files beside it, Go's own, and this repository's LICENSE, for the
# image to ship (hack/licenses/notices.sh). The
# build fails if a dependency's license is not on hack/licenses/allowed-licenses.txt.
COPY hack/licenses/notices.sh hack/licenses/allowed-licenses.txt /licenses/
COPY LICENSE /licenses/LICENSE
RUN GOARCH=${TARGETARCH:-amd64} GO_LICENSES_BIN=/usr/local/bin/go-licenses LICENSE_FILE=/licenses/LICENSE \
    /licenses/notices.sh save . /out/licenses ./cmd/kube-proxy

FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}

WORKDIR /
COPY --from=builder /out/k8s-api-proxy /usr/local/bin/k8s-api-proxy
COPY --from=builder /out/licenses/ /usr/share/licenses/kube-agents/

USER 10000:10000

ENTRYPOINT ["/usr/local/bin/k8s-api-proxy"]
