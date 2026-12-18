# Base images are build args so this can be rebuilt where the public
# registries are unreachable; see deploy/docker/Dockerfile for why each takes
# a full reference rather than a shared prefix. Defaults are upstream, so an
# ordinary build is unchanged.
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

# Build stage
FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS builder

# The official golang image sets this already; it is repeated here so a
# substituted GOLANG_IMAGE (a mirror, an in-house base) cannot reintroduce Go's
# default GOTOOLCHAIN=auto. Under `auto`, a go.mod `go` directive newer than
# the builder does not fail the build: Go downloads the newer toolchain and
# builds with it, so the compiler behind the shipped binary is no longer the
# one GOLANG_VERSION names or images.json pins, and nothing reports the swap.
# Under `local` that mismatch is a build failure. hack/check-image-inventory.sh
# catches the same drift before a build runs. (#1138)
ENV GOTOOLCHAIN=local

ARG TARGETOS
ARG TARGETARCH
ARG TARGETPLATFORM
# When set, skip compilation and use the pre-built binary instead (used by GoReleaser)
ARG PREBUILT_BINARY
ARG VERSION=latest

WORKDIR /workspace

# go-fetch-retry runs a module fetch again on a transient Go module service
# error (hack/go_fetch_retry.sh, #9932); verification is unchanged. This build's
# context is k8s-operator/, hence its copy of the script.
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry

# go-licenses for the image's license notices, at the version hack/licenses/go.mod
# pins, and the licenses its dependencies may carry, hack/licenses/allowed-licenses.txt's
# (tests/test_license_notices.py holds both equal). Ahead of the module so its
# layer caches.
ARG GO_LICENSES_VERSION=v2.0.1
ARG GO_LICENSES_ALLOWED=Apache-2.0,BSD-2-Clause,BSD-3-Clause,ISC,MIT
RUN GOBIN=/usr/local/bin go-fetch-retry go install github.com/google/go-licenses/v2@${GO_LICENSES_VERSION}

# Copy dependency files first for caching
COPY go.mod go.sum ./
RUN if [ -z "$PREBUILT_BINARY" ]; then go-fetch-retry go mod download; fi

# Copy everything else (source code, and GoReleaser platform dirs if present)
COPY . .

# Use pre-built binary if available, otherwise build from source.
# GoReleaser (dockers_v2) places binaries under $TARGETPLATFORM/ (e.g., linux/amd64/manager).
RUN if [ -n "$PREBUILT_BINARY" ] && [ -f "${TARGETPLATFORM}/${PREBUILT_BINARY}" ]; then \
      cp "${TARGETPLATFORM}/${PREBUILT_BINARY}" manager; \
    else \
      CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} go build -a -ldflags "-s -w -X github.com/gke-labs/kube-agents/k8s-operator/internal/controller.DefaultPlatformAgentVersion=${VERSION}" -o manager cmd/main.go; \
    fi
# The staging copier (cmd/stage, #9327): static, standard library only. The
# operator's staging init containers run it from this image so the images they
# stage need no shell. Built from source in both paths: it is not a release
# artifact of its own.
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} go build -trimpath -ldflags "-s -w" -o stage ./cmd/stage
# The build fails on a dependency whose license is not allowed; then the license
# and NOTICE of each Go module in the manager and the stage copier, Go's own, and this repository's LICENSE (k8s-operator/LICENSE, a copy of the root one that
# tests/test_license_notices.py holds identical), as hack/licenses/notices.sh
# writes them for the images built from the repository root, without the
# other license and notice files that the script adds.
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} go-licenses check ./cmd ./cmd/stage \
      --allowed_licenses="$GO_LICENSES_ALLOWED" --ignore github.com/gke-labs/kube-agents/ \
 && CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} go-licenses save ./cmd ./cmd/stage \
      --ignore github.com/gke-labs/kube-agents/ --save_path /out/licenses/third_party \
 && mkdir -p /out/licenses/third_party/go \
 && cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" /out/licenses/third_party/go/ \
 && cp LICENSE /out/licenses/LICENSE \
 && printf '%s\n' \
      "Licenses for the software in this image built from https://github.com/gke-labs/kube-agents." \
      "" \
      "LICENSE: kube-agents, Apache License 2.0." \
      "third_party/: the license of each Go module compiled into manager and stage" \
      "(by module path), with its NOTICE file where it has one; third_party/go/ is the Go" \
      "standard library and runtime, linked into it." \
      "" \
      "Operating system packages, their licenses and their source: https://gke-labs.github.io/kube-agents/reference/third-party-software/" \
      > /out/licenses/README

# Runtime stage - use distroless for minimal attack surface
FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}

WORKDIR /

COPY --from=builder /workspace/manager .
COPY --from=builder /workspace/stage /stage
COPY --from=builder /out/licenses/ /usr/share/licenses/kube-agents/

USER 65532:65532

ENTRYPOINT ["/manager"]