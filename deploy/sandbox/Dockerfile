# The agent shell sandbox: the container the agent's terminal, file and
# code-execution tools actually run in, reached over SSH from the agent pod.
# See docs/designs/agent-shell-sandboxing.md for why the shell moved out of the
# agent container at all.
#
# Two things this image is deliberately not:
#
#   - It is not the agent image. Nothing here can reach /opt/data, the session
#     database, or a service account token, and that separation is the entire
#     point of #737. It holds only while this image stays free of anything that
#     would give code running here a path back — which is why the credential
#     CLIs below are wrappers and the guard at the end of that stage fails the
#     build if a real one ever appears.
#   - It is not a general-purpose developer image. It carries a shell, Python,
#     an SSH server, and the credential-proxy wrappers. Everything else is a
#     deliberate addition, reviewed on the same terms.
#
# Base args mirror deploy/docker/Dockerfile so this can be rebuilt behind a
# firewall from a mirrored base. The pins live in images.json and
# hack/check-image-inventory.sh fails CI if the two drift apart.
#
# Ubuntu 26.04 LTS pinned by digest in images.json (restricted to main and
# universe apt components), installing python3 from apt because execute_code
# runs `python3 script.py` in the sandbox (tools/code_execution_tool.py probes
# for it with `command -v python3` and refuses the environment without it).
#
# The golang pair is the builder of the Go CLI builder stages below, the same
# pin the other Go builder stages of the repository take. Nothing of those
# stages ships but the compiled binaries and the license text of their sources.
# The tool-notices stage, on the same pair, is not shipped either: the image
# takes from it the license and notice files of the Go modules those binaries
# link, and the zip file of the Go module of OpenTofu, which is the source of
# the tofu binary, with the go.mod and go.sum that tofu-builder compiled it
# with.
ARG UBUNTU_IMAGE=ubuntu
ARG UBUNTU_VERSION=resolute@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
# `base` is the start of the image: the Ubuntu 26.04 base and the apt layer. The
# image itself continues from it at the last FROM of this file; the Go CLI
# builder stages sit between the two, and the image takes the binaries and
# licenses from them.
FROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION} AS base

# No bytecode caches from any process the container's own environment reaches,
# which is every `kubectl exec`, and those run as root (#3047). The image trees
# under /opt/defaults are root-owned so the model can't change them, but root
# can still write there, so a root-run script that imports from
# /opt/defaults/scripts would leave a __pycache__ in the reference tree. That
# tree is what `sandbox_tree_matches_image` compares the read-only copies
# against, so the stray cache reads as an edit. The model's own sessions come in
# through sshd and don't inherit this; they could never write a cache into those
# trees anyway, so nothing they run loses one.
ENV PYTHONDONTWRITEBYTECODE=1

# openssh-server is baked rather than installed by the startup command. The
# prototype this image replaces ran `apt-get install openssh-server` in the
# Sandbox pod's args on every cold start: slow, and a hard dependency on
# reaching a Debian mirror from a namespace whose whole purpose is to have no
# egress worth having.
#
# No rsync, deliberately. Hermes' ssh backend moves files with tar over the
# SSH connection (tools/environments/ssh.py: `tar cf - -C /` on the way back,
# `tar xf -` on the way in) and never shells out to rsync, so shipping it would
# only widen the image.
#
# The rest of the list is deploy/docker/Dockerfile's own apt layer, minus what
# the sandbox must not have. Those packages are in the agent image because the
# agent's shell tools call them, and the shell is what moved here: a skill that
# pipes kubectl through jq works in the agent container today and has to keep
# working. bsdextrautils is an addition rather than a copy — `column`
# appears 24 times across the shipped skills and is in neither image, because
# trixie split it out of util-linux.
#
# No dnsutils, as in the agent image: no skill, procedure or script that ships
# here runs dig, nslookup or host, and the package brought bind9's libraries
# with it, liblmdb0 and libxml2 (libxml2-16 on Ubuntu 26.04) among them, which
# no other package here needs.
# `getent ahosts <name>` resolves a name with the pod's search list. It asks
# the resolver the shell's other programs use, so it cannot query a named
# server or a record type other than an address. An install whose own skills
# need the three programs adds `dnsutils` to the list below and removes both
# dnsutils loops (the three programs and the dnsutils-only packages) from the
# last RUN of this file; smoke-test.sh's check that they are absent then fails,
# as it should for that image.
#
# Left behind on purpose: apt-transport-https and gnupg are in the agent
# image from when the credential-proxy stage added Google's apt repository on it, and
# a sandbox that can add an apt repository is a sandbox that can install a real
# gcloud. ca-certificates is installed explicitly below because the minimal
# Ubuntu base omits it. /usr/local/bin/python3 is symlinked to Ubuntu's
# /usr/bin/python3 so callers pinned to the former python:slim path (such as
# bench/kube_agents_bench/oom_repro/cli.py) continue to work.
#
# `apt-get upgrade` because `install` leaves a package the Ubuntu base already
# holds at the base's version, even when Ubuntu has published a security
# update for it. It runs on the same `apt-get update` as the install, so both
# take the newest version the restricted `main` and `universe` Ubuntu sources
# (resolute, resolute-updates and resolute-security) offer when the layer is
# built. A build that reuses this
# layer from a cache (deploy/sandbox/cloudbuild.yaml passes --cache-from) gets
# the versions of the day the layer was first built, until the base pin or
# these lines change; the release build and the pull request build use no
# cache.
# The Ubuntu base image carries /usr/bin/pebble, a Go binary that no package
# owns and that nothing in this image starts. The first commands remove it and
# its state directory, so a scan of the image's file system reports none of
# its findings. The base layer keeps the bytes, so the image is no smaller.
# The build fails if a later base has a package that owns the file, which
# needs a purge and not a file removal, or if a `pebble` is still on PATH.
RUN ! dpkg -S /usr/bin/pebble >/dev/null 2>&1 && \
    rm -f /usr/bin/pebble && \
    rm -rf /var/lib/pebble && \
    ! command -v pebble && \
    sed -i 's|^Components: .*|Components: main universe|' /etc/apt/sources.list.d/ubuntu.sources && \
    ! grep -Eq '^Components:.*\b(restricted|multiverse)\b' /etc/apt/sources.list.d/ubuntu.sources && \
    DEBIAN_FRONTEND=noninteractive apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      bsdextrautils \
      ca-certificates \
      curl \
      iputils-ping \
      jq \
      nano \
      openssh-server \
      patch \
      python3 \
      vim \
      wget && \
    ln -sf /usr/bin/python3 /usr/local/bin/python3 && \
    rm -rf /var/lib/apt/lists/*

# yq is compiled here from its source and not downloaded as a release binary. A
# release binary carries the Go standard library of the day upstream built it,
# and a scanner reports that library's CVEs for /usr/local/bin/yq until
# upstream builds a new release: 4.54.3 was built with Go 1.27.3, and no yq
# release had a later Go when this stage was written. Compiled here, the binary
# has the Go of the builder image that the rest of the repository builds with.
#
# The source is the Go module of the release (github.com/mikefarah/yq/v4 at
# v<YQ_VERSION>), which the stage downloads from the Go module proxy
# (proxy.golang.org) and checks against YQ_MODULE_SUM before it compiles it.
# That sum is the `h1:` hash Go computes over each file of the zip file of the
# module (the line of the module in a go.sum, and what `go mod download -json`
# prints as `Sum`), so a tag that moves or a file that changes fails the build.
# The proxy gives the go.mod of the module a second time, as a file of its own
# that the sum does not cover; the stage compares that file with the go.mod in
# the zip file. The steps above the RUN say which check covers which input.
# A version bump moves that one hash; there is none per architecture, because
# one source builds both. scripts/tool_pin_report.py computes the hash for a
# bump. A module and not the archive of the tag, because `go install <module>@<version>`
# is the one build that writes the version of yq into the Go build information
# of the binary: a build in a source tree with no git history names its module
# `(devel)`, and a scanner then has no version to compare an advisory for yq
# with.
#
# tests/test_sandbox_yq_from_source.py holds the shape of the stage and of the
# two COPY lines that ship the binary and its license text.
#
# $BUILDPLATFORM keeps the Go toolchain native on the build host; it
# cross-compiles to TARGETARCH, as the builder stages of deploy/docker/Dockerfile
# do.
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS yq-builder
# The official golang image sets this already; repeated so a substituted
# GOLANG_IMAGE cannot reintroduce GOTOOLCHAIN=auto, under which the build
# would download a toolchain the pin does not name (#1138).
ENV GOTOOLCHAIN=local
# The stage does not read the Go checksum database (sum.golang.org), so the
# checks do not depend on a second host that answers. They are: YQ_MODULE_SUM
# for the zip file of yq, a byte comparison with the go.mod of that zip file
# for the go.mod file the proxy gives beside it, and yq's go.sum for the zip
# file and the go.mod file of each module yq links.
ENV GOSUMDB=off
ARG TARGETOS
ARG TARGETARCH
ARG YQ_VERSION=4.55.1
ARG YQ_MODULE_SUM=h1:RJaETtB9f6nzWkGlRrBDnkjzp5hG8WxAqi/zhtVeCCg=
# The lowest Go that may build yq: the first 1.27 patch with the corrections
# for CVE-2026-97050 (encoding/json) and the mime and net/http findings of the
# same release; 1.27.4 was the floor for CVE-2026-97040. GOLANG_VERSION names
# this patch by default, with the digest of its image, but a build can pass
# another tag, and a mirrored copy of a tag that names a minor stays at the
# patch it was copied at. The build fails on a binary from an older Go; the
# answer is a fresh mirror copy or a GOLANG_VERSION that names a patch at or
# above this.
# Raise it when a later Go patch corrects a CVE that a scanner reports for yq.
ARG YQ_MIN_GO_VERSION=1.27.5
# The steps of the RUN, in order:
#
# 1. `go mod download` gets the module of yq, and the build stops unless the
#    sum Go computed from the download is YQ_MODULE_SUM. Its answer goes into
#    the build log too: the sum, the commit of the tag, or the fault of a
#    download that failed. The sum covers the files of the zip file, which Go
#    unpacks into the module directory: the source, go.mod, go.sum, LICENSE.
# 2. `cmp` compares the go.mod file that the download put in the module cache
#    (cache/download/<module>/@v/v<version>.mod) with the go.mod of the
#    module directory, and the build stops unless they are the same bytes.
#    `go install <module>@<version>` reads the requirements and the `go` line
#    of yq from that cache file and not from the zip file, and with no
#    checksum database nothing else compares it. The cache has the module path
#    as it is, because the path has no upper-case letter (Go writes one as `!`
#    and the lower-case letter).
# 3. `go list -deps` in the checked module, with -mod=readonly, downloads the
#    modules yq links for the target platform. Go refuses a zip file or a
#    go.mod file of such a module that yq's go.sum does not list with its
#    hash, and yq's go.sum is one of the files YQ_MODULE_SUM covers. The
#    modules come from the Go module proxy, as they do for the other Go
#    builder stages.
# 4. `go install <module>@<version>` compiles yq. It reads no go.sum, so its
#    GOPROXY is the module cache of this stage, which holds only what steps 1
#    to 3 checked: a file that is not there fails the build, and nothing comes
#    from the network. The `.info` file of yq in the cache is not checked: it
#    holds the version and the time of the tag, and no source or requirement.
# 5. The checks of the binary: its Go build information names the module of yq
#    with YQ_VERSION and YQ_MODULE_SUM, and its Go is at or above the floor.
#
# CGO_ENABLED=0 and `-s -w` are the flags of upstream's release build
# (.goreleaser.yaml at the tag). -trimpath is not upstream's: it keeps the
# paths of this stage out of the binary, so the same source and Go give the
# same bytes. The version `yq --version` prints is a constant of the source
# (cmd/version.go), so no -X flag stamps it. The modules the binary links and
# their versions are those of the release binary. `go install` writes a
# cross-compiled binary under a directory with the name of the platform, so
# the RUN looks in the two places. /out/LICENSE is the license text of the
# checked module, which the image ships. The RUN prints the Go version and the
# module list of the binary (`go version -m`) into the build log.
RUN YQ_MODULE=github.com/mikefarah/yq/v4 && \
    export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}" && \
    MODULE_SUM="$(go mod download -json "${YQ_MODULE}@v${YQ_VERSION}" | tee /dev/stderr | sed -n 's/^[[:space:]]*"Sum": "\([^"]*\)".*$/\1/p')" && \
    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${YQ_MODULE_SUM}" ]; then \
        echo "the module ${YQ_MODULE}@v${YQ_VERSION} has the sum '${MODULE_SUM}', not YQ_MODULE_SUM (${YQ_MODULE_SUM})" >&2; \
        exit 1; \
    fi && \
    MODULE_CACHE="$(go env GOMODCACHE)" && \
    if ! cmp -s "${MODULE_CACHE}/cache/download/${YQ_MODULE}/@v/v${YQ_VERSION}.mod" "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}/go.mod"; then \
        echo "the go.mod file the module proxy gave for ${YQ_MODULE}@v${YQ_VERSION} is not the go.mod of the checked module" >&2; \
        exit 1; \
    fi && \
    (cd "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}" && GOFLAGS=-mod=readonly go list -deps . >/dev/null) && \
    GOPROXY="file://${MODULE_CACHE}/cache/download" go install -trimpath -ldflags="-s -w" "${YQ_MODULE}@v${YQ_VERSION}" && \
    INSTALLED="$(go env GOPATH)/bin/yq" && \
    if [ ! -f "${INSTALLED}" ]; then INSTALLED="$(go env GOPATH)/bin/${GOOS}_${GOARCH}/yq"; fi && \
    mkdir -p /out && \
    cp "${INSTALLED}" /out/yq && \
    cp "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}/LICENSE" /out/LICENSE && \
    go version -m /out/yq && \
    BUILT_MODULE="$(go version -m /out/yq | awk '$1 == "mod" { print $2 "@" $3 " " $4 }')" && \
    if [ "${BUILT_MODULE}" != "${YQ_MODULE}@v${YQ_VERSION} ${YQ_MODULE_SUM}" ]; then \
        echo "the Go build information of yq names its module '${BUILT_MODULE}', not ${YQ_MODULE}@v${YQ_VERSION} ${YQ_MODULE_SUM}" >&2; \
        exit 1; \
    fi && \
    BUILT_GO="$(go version /out/yq | sed -n 's/^.*: go\([0-9][0-9.]*\)$/\1/p')" && \
    if [ -z "${BUILT_GO}" ] || [ "$(printf '%s\n%s\n' "${YQ_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)" != "${YQ_MIN_GO_VERSION}" ]; then \
        echo "yq was built with Go '${BUILT_GO}', below the floor ${YQ_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \
        exit 1; \
    fi

# helm, leeway, and tofu are compiled from their pinned Go modules with
# patched dependency pins (`go get`) so their binaries carry the builder's
# Go standard library and zero fixable Go module CVEs. Upstream's prebuilt
# release archives ship older Go stdlib and unpatched indirect dependencies
# (CVE-2026-78663 and the go.opentelemetry.io/otel advisories in tofu,
# golang.org/x/net and oras-go/v2 advisories in helm and leeway). Each stage
# checks the upstream module's `go.mod` and zip
# against its pinned `h1:` sum with `GOSUMDB=off`, then builds `<module>/cmd/<tool>`
# from a temporary wrapper module (preserving any `replace` directives from the
# checked `go.mod`) with floor-guarded `go get` bumps verified via
# `sum.golang.org`. Building via the wrapper module records `<module>@v<version>`
# and its `h1:` sum in `go version -m` (`BuildInfo`) instead of `(devel)`, and
# each stage verifies `BUILT_MODULE` and `BUILT_GO`.
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS helm-builder
# go-fetch-retry runs a module fetch again on a transient Go module service
# error (hack/go_fetch_retry.sh, #9932); verification is unchanged. yq-builder
# goes without it, because that stage takes no file but its pins
# (tests/test_sandbox_yq_from_source.py). It reads no checksum database, but its
# two module proxy fetches stay exposed to the same transient error.
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry
ENV GOTOOLCHAIN=local
ARG HELM_VERSION=3.22.2
ARG HELM_MODULE_SUM=h1:xLBTac1nqYXxAhQMZvKjwXnHkNUI1VTYgPrntDPsbic=
ARG HELM_MIN_GO_VERSION=1.27.5
ARG TARGETOS
ARG TARGETARCH
RUN HELM_MODULE=helm.sh/helm/v3 && \
    export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}" && \
    MODULE_SUM="$(GOSUMDB=off go-fetch-retry go mod download -json "${HELM_MODULE}@v${HELM_VERSION}" | tee /dev/stderr | sed -n 's/^[[:space:]]*"Sum": "\([^"]*\)".*$/\1/p')" && \
    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${HELM_MODULE_SUM}" ]; then \
        echo "the module ${HELM_MODULE}@v${HELM_VERSION} has the sum '${MODULE_SUM}', not HELM_MODULE_SUM (${HELM_MODULE_SUM})" >&2; \
        exit 1; \
    fi && \
    MODULE_CACHE="$(go env GOMODCACHE)" && \
    if ! cmp -s "${MODULE_CACHE}/cache/download/${HELM_MODULE}/@v/v${HELM_VERSION}.mod" "${MODULE_CACHE}/${HELM_MODULE}@v${HELM_VERSION}/go.mod"; then \
        echo "the go.mod file the module proxy gave for ${HELM_MODULE}@v${HELM_VERSION} is not the go.mod of the checked module" >&2; \
        exit 1; \
    fi && \
    mkdir -p /tmp/helm-build /out && \
    (cd /tmp/helm-build && \
        go mod init build && \
        awk '/^replace \(/,/^\)/ { print; next } /^replace / { print }' "${MODULE_CACHE}/${HELM_MODULE}@v${HELM_VERSION}/go.mod" >> go.mod && \
        go-fetch-retry go get "${HELM_MODULE}/cmd/helm@v${HELM_VERSION}" && \
        for req in golang.org/x/net@v0.65.0 oras.land/oras-go/v2@v2.7.1 github.com/go-openapi/swag/yamlutils@v0.30.1; do \
            pkg="${req%@*}"; floor="${req#*@}"; \
            cur="$(go list -m -f '{{.Version}}' "${pkg}" 2>/dev/null || true)"; \
            if [ -z "${cur}" ] || [ "${cur#${floor}-}" != "${cur}" ] || [ "$(printf '%s\n%s\n' "${floor#v}" "${cur#v}" | sort -V | head -n1)" != "${floor#v}" ]; then \
                go-fetch-retry go get "${req}" || exit 1; \
            fi; \
        done && \
        go build -trimpath -ldflags="-s -w -X helm.sh/helm/v3/internal/version.version=v${HELM_VERSION} -X helm.sh/helm/v3/internal/version.metadata=" -o /out/helm "${HELM_MODULE}/cmd/helm") && \
    cp "${MODULE_CACHE}/${HELM_MODULE}@v${HELM_VERSION}/LICENSE" /out/LICENSE && \
    rm -rf /tmp/helm-build && \
    go version -m /out/helm && \
    BUILT_MODULE="$(go version -m /out/helm | awk '$1 == "mod" { print $2 "@" $3 " " $4 }')" && \
    if [ "${BUILT_MODULE}" != "${HELM_MODULE}@v${HELM_VERSION} ${HELM_MODULE_SUM}" ]; then \
        echo "the Go build information of helm names its module '${BUILT_MODULE}', not ${HELM_MODULE}@v${HELM_VERSION} ${HELM_MODULE_SUM}" >&2; \
        exit 1; \
    fi && \
    BUILT_GO="$(go version /out/helm | sed -n 's/^.*: go\([0-9][0-9.]*\)$/\1/p')" && \
    if [ -z "${BUILT_GO}" ] || [ "$(printf '%s\n%s\n' "${HELM_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)" != "${HELM_MIN_GO_VERSION}" ]; then \
        echo "helm was built with Go '${BUILT_GO}', below the floor ${HELM_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \
        exit 1; \
    fi

FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS leeway-builder
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry
ENV GOTOOLCHAIN=local
ARG LEEWAY_VERSION=0.1.9
ARG LEEWAY_MODULE_SUM=h1:HDIqqACkRWwiJ5R6yV7bshu5L30Sdjl8zheEnSaaYvM=
ARG LEEWAY_MIN_GO_VERSION=1.27.5
ARG TARGETOS
ARG TARGETARCH
RUN LEEWAY_MODULE=github.com/go-steer/leeway && \
    export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}" && \
    MODULE_SUM="$(GOSUMDB=off go-fetch-retry go mod download -json "${LEEWAY_MODULE}@v${LEEWAY_VERSION}" | tee /dev/stderr | sed -n 's/^[[:space:]]*"Sum": "\([^"]*\)".*$/\1/p')" && \
    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${LEEWAY_MODULE_SUM}" ]; then \
        echo "the module ${LEEWAY_MODULE}@v${LEEWAY_VERSION} has the sum '${MODULE_SUM}', not LEEWAY_MODULE_SUM (${LEEWAY_MODULE_SUM})" >&2; \
        exit 1; \
    fi && \
    MODULE_CACHE="$(go env GOMODCACHE)" && \
    if ! cmp -s "${MODULE_CACHE}/cache/download/${LEEWAY_MODULE}/@v/v${LEEWAY_VERSION}.mod" "${MODULE_CACHE}/${LEEWAY_MODULE}@v${LEEWAY_VERSION}/go.mod"; then \
        echo "the go.mod file the module proxy gave for ${LEEWAY_MODULE}@v${LEEWAY_VERSION} is not the go.mod of the checked module" >&2; \
        exit 1; \
    fi && \
    mkdir -p /tmp/leeway-build /out && \
    (cd /tmp/leeway-build && \
        go mod init build && \
        awk '/^replace \(/,/^\)/ { print; next } /^replace / { print }' "${MODULE_CACHE}/${LEEWAY_MODULE}@v${LEEWAY_VERSION}/go.mod" >> go.mod && \
        go-fetch-retry go get "${LEEWAY_MODULE}/cmd/leeway@v${LEEWAY_VERSION}" && \
        for req in golang.org/x/net@v0.65.0 github.com/go-openapi/swag/yamlutils@v0.30.1; do \
            pkg="${req%@*}"; floor="${req#*@}"; \
            cur="$(go list -m -f '{{.Version}}' "${pkg}" 2>/dev/null || true)"; \
            if [ -z "${cur}" ] || [ "${cur#${floor}-}" != "${cur}" ] || [ "$(printf '%s\n%s\n' "${floor#v}" "${cur#v}" | sort -V | head -n1)" != "${floor#v}" ]; then \
                go-fetch-retry go get "${req}" || exit 1; \
            fi; \
        done && \
        go build -trimpath -ldflags="-s -w -X github.com/go-steer/leeway/internal/version.Version=v${LEEWAY_VERSION}" -o /out/leeway "${LEEWAY_MODULE}/cmd/leeway") && \
    cp "${MODULE_CACHE}/${LEEWAY_MODULE}@v${LEEWAY_VERSION}/LICENSE" /out/LICENSE && \
    rm -rf /tmp/leeway-build && \
    go version -m /out/leeway && \
    BUILT_MODULE="$(go version -m /out/leeway | awk '$1 == "mod" { print $2 "@" $3 " " $4 }')" && \
    if [ "${BUILT_MODULE}" != "${LEEWAY_MODULE}@v${LEEWAY_VERSION} ${LEEWAY_MODULE_SUM}" ]; then \
        echo "the Go build information of leeway names its module '${BUILT_MODULE}', not ${LEEWAY_MODULE}@v${LEEWAY_VERSION} ${LEEWAY_MODULE_SUM}" >&2; \
        exit 1; \
    fi && \
    BUILT_GO="$(go version /out/leeway | sed -n 's/^.*: go\([0-9][0-9.]*\)$/\1/p')" && \
    if [ -z "${BUILT_GO}" ] || [ "$(printf '%s\n%s\n' "${LEEWAY_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)" != "${LEEWAY_MIN_GO_VERSION}" ]; then \
        echo "leeway was built with Go '${BUILT_GO}', below the floor ${LEEWAY_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \
        exit 1; \
    fi

# The go.opentelemetry.io/otel floors stay at v1.47.0, which has the security
# corrections. OpenTofu 1.13 makes its telemetry resource with semconv v1.43.0.
# From v1.48.0, otel/sdk makes its own resource with semconv v1.45.0, and tofu
# then fails at start with "conflicting Schema URL" when OTEL_TRACES_EXPORTER
# is set. Raise the floors above v1.47.0 only with an OpenTofu that uses the
# semconv version of that otel/sdk.
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS tofu-builder
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry
ENV GOTOOLCHAIN=local
ARG OPENTOFU_VERSION=1.13.11
ARG OPENTOFU_MODULE_SUM=h1:cdmWmKtuiw/C2ym09ujSKwicxLlPvcjbaILpBjui2+0=
ARG OPENTOFU_MIN_GO_VERSION=1.27.5
ARG TARGETOS
ARG TARGETARCH
RUN OPENTOFU_MODULE=github.com/opentofu/opentofu && \
    export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}" && \
    MODULE_SUM="$(GOSUMDB=off go-fetch-retry go mod download -json "${OPENTOFU_MODULE}@v${OPENTOFU_VERSION}" | tee /dev/stderr | sed -n 's/^[[:space:]]*"Sum": "\([^"]*\)".*$/\1/p')" && \
    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${OPENTOFU_MODULE_SUM}" ]; then \
        echo "the module ${OPENTOFU_MODULE}@v${OPENTOFU_VERSION} has the sum '${MODULE_SUM}', not OPENTOFU_MODULE_SUM (${OPENTOFU_MODULE_SUM})" >&2; \
        exit 1; \
    fi && \
    MODULE_CACHE="$(go env GOMODCACHE)" && \
    if ! cmp -s "${MODULE_CACHE}/cache/download/${OPENTOFU_MODULE}/@v/v${OPENTOFU_VERSION}.mod" "${MODULE_CACHE}/${OPENTOFU_MODULE}@v${OPENTOFU_VERSION}/go.mod"; then \
        echo "the go.mod file the module proxy gave for ${OPENTOFU_MODULE}@v${OPENTOFU_VERSION} is not the go.mod of the checked module" >&2; \
        exit 1; \
    fi && \
    mkdir -p /tmp/tofu-build /out && \
    (cd /tmp/tofu-build && \
        go mod init build && \
        awk '/^replace \(/,/^\)/ { print; next } /^replace / { print }' "${MODULE_CACHE}/${OPENTOFU_MODULE}@v${OPENTOFU_VERSION}/go.mod" >> go.mod && \
        go-fetch-retry go get "${OPENTOFU_MODULE}/cmd/tofu@v${OPENTOFU_VERSION}" && \
        for req in golang.org/x/net@v0.65.0 golang.org/x/mod@v0.43.0 github.com/go-jose/go-jose/v4@v4.1.9 github.com/klauspost/compress@v1.20.5 google.golang.org/grpc@v1.85.0 oras.land/oras-go/v2@v2.7.1 go.opentelemetry.io/otel@v1.47.0 go.opentelemetry.io/otel/sdk@v1.47.0 go.opentelemetry.io/otel/sdk/log@v1.47.0 go.opentelemetry.io/otel/trace@v1.47.0; do \
            pkg="${req%@*}"; floor="${req#*@}"; \
            cur="$(go list -m -f '{{.Version}}' "${pkg}" 2>/dev/null || true)"; \
            if [ -z "${cur}" ] || [ "${cur#${floor}-}" != "${cur}" ] || [ "$(printf '%s\n%s\n' "${floor#v}" "${cur#v}" | sort -V | head -n1)" != "${floor#v}" ]; then \
                go-fetch-retry go get "${req}" || exit 1; \
            fi; \
        done && \
        go build -trimpath -ldflags="-s -w -X github.com/opentofu/opentofu/version.dev=no" -o /out/tofu "${OPENTOFU_MODULE}/cmd/tofu" && \
        tar -czf /out/build-module.tar.gz go.mod go.sum) && \
    cp "${MODULE_CACHE}/${OPENTOFU_MODULE}@v${OPENTOFU_VERSION}/LICENSE" /out/LICENSE && \
    rm -rf /tmp/tofu-build && \
    go version -m /out/tofu && \
    BUILT_MODULE="$(go version -m /out/tofu | awk '$1 == "mod" { print $2 "@" $3 " " $4 }')" && \
    if [ "${BUILT_MODULE}" != "${OPENTOFU_MODULE}@v${OPENTOFU_VERSION} ${OPENTOFU_MODULE_SUM}" ]; then \
        echo "the Go build information of tofu names its module '${BUILT_MODULE}', not ${OPENTOFU_MODULE}@v${OPENTOFU_VERSION} ${OPENTOFU_MODULE_SUM}" >&2; \
        exit 1; \
    fi && \
    BUILT_GO="$(go version /out/tofu | sed -n 's/^.*: go\([0-9][0-9.]*\)$/\1/p')" && \
    if [ -z "${BUILT_GO}" ] || [ "$(printf '%s\n%s\n' "${OPENTOFU_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)" != "${OPENTOFU_MIN_GO_VERSION}" ]; then \
        echo "tofu was built with Go '${BUILT_GO}', below the floor ${OPENTOFU_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \
        exit 1; \
    fi

# The license notices of the Go modules that yq, helm, leeway and tofu link.
# None of the four projects publishes them with a release, so this stage
# collects them, and it is not shipped. For each program,
# hack/licenses/binary_notices.sh reads the module list out of the binary that
# the program's builder stage compiled (`go version -m`: each module, its
# version and its `h1:` sum), and saves the license and notice files of each
# of those modules with the go-licenses that hack/licenses/go.mod pins. So the
# notices are of the modules that ship, at the versions that ship, also after
# the `go get` of a builder stage raised one, and a pin that moves takes its
# notices with it. The build fails on a module whose license is not on
# hack/licenses/allowed-licenses-tools.txt, and on a module with no license
# file.
#
# The source of the modules comes from the module cache of the builder stage,
# which the RUN mounts and gives to Go as its only proxy: the files the
# compile read. Go checks each against the sum the binary has for it. For
# those RUNs the stage sets an HTTP proxy that nothing listens on (the
# discard port of the loopback address). Without that, go-licenses sends a
# request for each library to the host that the module path names, to find
# the address of its license file, which the script does not use; with the
# proxy each request fails, it logs `Error discovering license URL` for each
# and goes on. A proxy and not `RUN --network=none`: the Docker of Cloud
# Build, which builds this image for the presubmit, refuses that flag. The
# ENV comes after the build of go-licenses, which downloads that tool's
# modules. GOTOOLCHAIN=local as in the builder
# stages: the Go here is the Go of the binaries, whose license the notices
# carry, and the stage downloads no other. One RUN for each program, so a new
# pin of one does not collect the others again.
#
# For tofu the stage also saves the source: OpenTofu has the Mozilla Public
# License 2.0, whose section 3.2 has a condition on the Source Code Form for a
# distribution in Executable Form. `--source` puts the zip file of the module
# that tofu-builder compiled, checked against the sum the binary has, in
# source/ of the tool's directory: about 8 MB, one file, not unpacked.
# `--build-module` puts beside it the archive that tofu-builder made of the
# go.mod and go.sum of the module it compiled tofu in, after the compile and
# before it removed that module. That go.mod has what the zip file does not:
# the version the build set for each module, with the floors of the loop
# there, and the replacements. The script stops unless that go.mod requires
# each module of the binary at the version the binary has. The two are in an
# archive, as the zip file is one file: a scanner that reads the filesystem
# of the image takes a go.mod for a list of what is installed.
#
# One file keeps the files of the source from a scanner that reads the
# filesystem of the image. It does not keep them from a scanner that opens
# archives. The zip file of OpenTofu 1.13.11 has 5137 files, and among them:
# go.mod and go.sum, with the versions of OpenTofu's own requirements, which
# for some modules are below the versions the binary has;
# website/package-lock.json; 2745 test files (654 `_test.go`, 2091 under a
# testdata directory), with 3 `.exe` files and 10 zip files of providers that
# are fixtures; and 6 files with a PEM private key, all of tests (3 `.key`
# files under internal/backend/remote-state/http/testdata/certs, and 3
# `_test.go` files). A scanner that opens the archive can report each of
# these. The counts are of that version and move with OPENTOFU_VERSION.
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS tool-notices
ENV GOTOOLCHAIN=local
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry
COPY hack/licenses/go.mod hack/licenses/go.sum /licenses/
RUN go-fetch-retry go -C /licenses build -o /usr/local/bin/go-licenses github.com/google/go-licenses/v2
COPY hack/licenses/notices.sh hack/licenses/binary_notices.sh hack/licenses/allowed-licenses-tools.txt hack/licenses/go-notice-exceptions.txt /licenses/
ENV GO_LICENSES_BIN=/usr/local/bin/go-licenses GOPROXY=file:///mnt/modules GOSUMDB=off
ENV HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 NO_PROXY=
RUN --mount=type=bind,from=yq-builder,source=/out,target=/mnt/out \
    --mount=type=bind,from=yq-builder,source=/go/pkg/mod/cache/download,target=/mnt/modules \
    /licenses/binary_notices.sh /mnt/out/yq /out/licenses/yq
RUN --mount=type=bind,from=helm-builder,source=/out,target=/mnt/out \
    --mount=type=bind,from=helm-builder,source=/go/pkg/mod/cache/download,target=/mnt/modules \
    /licenses/binary_notices.sh /mnt/out/helm /out/licenses/helm
RUN --mount=type=bind,from=leeway-builder,source=/out,target=/mnt/out \
    --mount=type=bind,from=leeway-builder,source=/go/pkg/mod/cache/download,target=/mnt/modules \
    /licenses/binary_notices.sh /mnt/out/leeway /out/licenses/leeway
RUN --mount=type=bind,from=tofu-builder,source=/out,target=/mnt/out \
    --mount=type=bind,from=tofu-builder,source=/go/pkg/mod/cache/download,target=/mnt/modules \
    /licenses/binary_notices.sh --source --build-module /mnt/out/build-module.tar.gz /mnt/out/tofu /out/licenses/tofu
# Each file readable by every user and each directory open to every user, as
# the image ships them under /usr/share/licenses, which the image stage opens.
RUN chmod -R u=rwX,go=rX /out/licenses

# The image continues here, on the apt layer above.
FROM base

# The credential-free utility CLIs: yq and helm (which the agent image carried
# before #737 moved them here) plus leeway, below. This is their
# only home — deploy/docker's step 2 says so and its guard enforces it — so a
# version bump has one place to happen.
# k9s did not come across: it is a full-screen terminal UI, and every command
# here arrives over a non-interactive `ssh host -- cmd` with no tty, so it
# could not run even if a skill asked for it. Nothing in agents/ does.
# kubectl 1.34 is the floor: the kube-proxy kubeconfigs (entrypoint.sh
# write_kube_proxy_kubeconfig) name the cluster in the server URL's path,
# `${KUBE_PROXY_URL}/clusters/<ctx>`, and `kubectl get --raw` before 1.34
# replaced that path with the raw path (client-go's `Request.RequestURI` set
# `pathPrefix = locator.Path`; since v0.34.0 it goes through `AbsPath`). On 1.32
# every --raw read reached the proxy with no cluster in it (#4739), which the
# proxy now refuses. The pin is 1.38 for its security corrections: 1.38.0 is
# compiled with Go 1.27.5, and no release of the 1.36 or 1.37 line is compiled
# with a Go that has those corrections. kubectl is supported within one minor
# of the server, so 1.38 is outside the supported version skew of a cluster on
# 1.35 or 1.36 (the defaults of GKE's STABLE and REGULAR channels) and inside
# it for 1.37 (RAPID's default). Move the pin to a minor within one of the
# fleet when a release of that minor has the corrections. A version change
# re-profiles kubectl-costs.json (.agents/skills/update-kubectl-cost-table),
# and test_kubectl_admit.py holds the table's recorded kubectl equal to this
# pin. 1.38.0 is ahead of the table: its figures are still the 1.35.10
# measurements, because neither tier's reference cluster existed to measure on
# when the pin moved. That test admits this one pair (PIN_AHEAD_OF_TABLE) until
# the table is measured again (#8113), so the admission charges 1.35.10's
# figures meanwhile. check_kubectl_base_path.py below fails the build for a
# kubectl that drops the path, smoke-test.sh section 5 proves it against the
# running image, and tests/test_sandbox_kubectl_pin.py holds the pin at or above
# the floor.
ARG KUBECTL_VERSION=1.38.0
ARG KUBECTL_SHA256_AMD64=1926169e7cc6b4db41157ea544fb523ef2bf610602d2685839e5628fea9c6cdd
ARG KUBECTL_SHA256_ARM64=221b7e17e75568a6b65f8c73e8c2db5392784c0083328b83e9c80e603817eee0
# helm and yq have no download here: they are the binaries the helm-builder and
# yq-builder stages compiled, copied in below at the paths, owner (root), and
# mode (0755) the release binaries had. Their pins are in those builder stages.
#
# helm stays on the 3.x line. No skill renders or installs with it; the
# governance SOPs read a chart's defaults with `helm show values`, which Helm 4
# keeps, but a major bump changes more than this image's CVE count and is its
# own change. 3.22 is the last Helm 3 minor.
COPY --from=yq-builder --chmod=0755 /out/yq /usr/local/bin/yq
COPY --from=yq-builder --chmod=0644 /out/LICENSE /usr/share/licenses/yq/LICENSE
COPY --from=helm-builder --chmod=0755 /out/helm /usr/local/bin/helm
COPY --from=helm-builder --chmod=0644 /out/LICENSE /usr/share/licenses/helm/LICENSE
# The license files of the three, under /usr/share/licenses/<tool>. helm's and
# yq's are the LICENSE of each checked module the binaries are compiled from
# (the helm-builder and yq-builder stages). kubectl's are the LICENSES tree
# of kubernetes.tar.gz, the small archive of the same release on dl.k8s.io:
# Kubernetes' own license and the license of each module it vendors, which is
# more modules than kubectl links. The archive is checked against a digest
# here (the `.sha256` file beside it), which does not differ by architecture.
# KUBERNETES_TAR_SHA256 moves with every kubectl version. helm, yq, leeway and
# tofu publish no license files for the Go modules they link: the tool-notices
# stage collects them, and a COPY below, after tofu, brings them.
ARG KUBERNETES_TAR_SHA256=b6ce0b9ed3e26ef809c057b5397e43370cf163d0d2f042d5e0790042d3a98b76
COPY deploy/sandbox/check_kubectl_base_path.py /tmp/check_kubectl_base_path.py
# The wrapper below asks this first, and starts Python only when the context is not registered yet.
# It then unsets the session pod's admission settings (session-kubectl.sh), so a sandbox session
# keeps the sandbox's state directory, guard and refusals.
# Last, it names kubectl's preferences file in KUBERC (deploy/sandbox/kubectl-kuberc.yaml,
# installed with the cost table below): kubectl 1.36 prints no Events for a describe that
# matches more than one object, and that file's one entry defaults `describe` to
# --show-events=true. The wrapper sets the variable on every call (and unsets KUBECTL_KUBERC,
# which switches preferences off in a kubectl before 1.38 when false), so a value the session
# exported, or a ~/.kube/kuberc the session wrote, is not what kubectl reads; the file is
# root-owned, so a session cannot change it. It does not refuse --kuberc on the command
# line, which kubectl takes ahead of the variable, as before this file existed: a session
# here can already put any flag on its own command line, and the cluster credential is held
# at kube-proxy, not in this image. The brokered path is separate and unchanged: the
# credential proxy refuses --kuberc and runs kubectl with preferences off.
COPY --chmod=0755 deploy/sandbox/kubectl_context_registered.sh /usr/local/libexec/kubectl-context-registered
RUN ARCH=$(dpkg --print-architecture) && \
    case "${ARCH}" in \
      amd64) KUBECTL_SHA256="${KUBECTL_SHA256_AMD64}" ;; \
      arm64) KUBECTL_SHA256="${KUBECTL_SHA256_ARM64}" ;; \
      *) echo "no kubectl checksum pinned for ${ARCH}" >&2; exit 1 ;; \
    esac && \
    install -d -m 0755 /usr/share/licenses/kubectl && \
    curl -sSLf --retry 8 --retry-all-errors -o /tmp/kubernetes.tar.gz "https://dl.k8s.io/v${KUBECTL_VERSION}/kubernetes.tar.gz" && \
    echo "${KUBERNETES_TAR_SHA256}  /tmp/kubernetes.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/kubernetes.tar.gz --no-same-owner --strip-components=2 -C /usr/share/licenses/kubectl kubernetes/LICENSES && \
    rm -f /tmp/kubernetes.tar.gz /usr/share/licenses/kubectl/OWNERS && \
    install -d -m 0755 /usr/local/libexec && \
    curl -sSLf --retry 5 --retry-all-errors -o /usr/local/libexec/kubectl "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/${ARCH}/kubectl" && \
    echo "${KUBECTL_SHA256}  /usr/local/libexec/kubectl" | sha256sum -c - && \
    chmod 0755 /usr/local/libexec/kubectl && \
    python3 -I /tmp/check_kubectl_base_path.py /usr/local/libexec/kubectl && \
    rm /tmp/check_kubectl_base_path.py && \
    printf '%s\n' \
      '#!/bin/sh' \
      'if [ -n "${KUBE_PROXY_URL:-}" ]; then' \
      '  case " $* " in' \
      '  *" --context"*)' \
      '    /usr/local/libexec/kubectl-context-registered "$@" 2>/dev/null || PYTHONDONTWRITEBYTECODE=1 python3 -I /opt/defaults/scripts/credential_proxy_client.py --ensure-kubectl-context "$@" 2>/dev/null || true' \
      '    ;;' \
      '  esac' \
      'fi' \
      'unset KUBECTL_ADMIT_RUN_DIR KUBECTL_ADMIT_GUARD_PATH KUBECTL_ADMIT_ON_BUSY' \
      'export KUBERC=/usr/local/share/kube-agents/kubectl-kuberc.yaml' \
      'unset KUBECTL_KUBERC' \
      'exec python3 -I /usr/local/libexec/kubectl-admit "$@"' \
      >/usr/local/bin/kubectl && \
    chmod 0755 /usr/local/bin/kubectl && \
    chmod -R u=rwX,go=rX /usr/share/licenses/yq /usr/share/licenses/kubectl /usr/share/licenses/helm && \
    test -s /usr/share/licenses/yq/LICENSE && test -s /usr/share/licenses/helm/LICENSE && \
    test -s /usr/share/licenses/kubectl/LICENSE && test -d /usr/share/licenses/kubectl/vendor && \
    yq --version && \
    helm version --short

# leeway, for GKE capacity, spot, and zonal topology-skew diagnostics. It holds
# no credentials of its own; inside the sandbox session `CREDENTIAL_PROXY_URL`
# is set, and since v0.1.8 that alone means native `client-go`.
# `BrokerFromEnv` (`pkg/clusters/broker.go`) sets `ShellMode: true` when
# `LEEWAY_CREDENTIAL_PROXY_MODE=kubectl`, or, with `kubectl` on `PATH`, when it
# finds a kube-agents sandbox marker; this image carries several
# (`KUBE_PROXY_URL` in the session, `/opt/credential-proxy/bin` on `PATH`,
# `/opt/credential-proxy/libexec/credential-proxy-exec`,
# `/usr/local/libexec/kubectl-admit`), so renaming one does not flip it, and
# deploy/sandbox/smoke-test.sh fails if none is left. In ShellMode
# `leeway report` (`v0.1.3+`) leaves `Cluster.Config = nil` and
# `fetchViaKubectl` (`pkg/report/collector.go`) shells out to the sandbox's
# stock `kubectl` on `PATH` (`/usr/local/bin/kubectl`, which reaches
# `<name>-kube-proxy` over HTTPS with the sandbox's credential-free kubeconfig)
# rather than dialing the Kubernetes API server directly through `client-go`.
# Built from its checked Go module in `leeway-builder`; a version bump moves
# LEEWAY_VERSION / LEEWAY_MODULE_SUM there and the `leeway version` check in
# deploy/sandbox/smoke-test.sh with it. The module's LICENSE goes to
# /usr/share/licenses/leeway.
COPY --from=leeway-builder --chmod=0755 /out/leeway /usr/local/bin/leeway
COPY --from=leeway-builder --chmod=0644 /out/LICENSE /usr/share/licenses/leeway/LICENSE
RUN test -s /usr/share/licenses/leeway/LICENSE && \
    leeway version

# OpenTofu, for one command: `tofu fmt -check -diff`, the gcp-terraform skill's
# syntax check on the HCL it writes before a pull request. It is the only check
# that needs no provider plugins, state or credentials: `init`, `validate`,
# `plan`, `apply` and `import` all need plugins from a registry this pod cannot
# reach where its NetworkPolicy is enforced (DNS and the credential proxy out,
# nothing else) and a cloud credential it never holds, so they fail here, and
# the skill never runs them (agents/platform/scripts/test_command_policy.py). Like
# helm, tofu is not one of the tools the command policy governs, because there
# is nothing here for it to reach. OpenTofu rather than Terraform for its MPL
# licence. Built from its checked Go module in `tofu-builder`;
# hack/install-opentofu.sh, CI's installer, pins the same OPENTOFU_VERSION,
# and tests/test_install_opentofu.py fails if they drift apart. The module's
# LICENSE goes to /usr/share/licenses/tofu.
COPY --from=tofu-builder --chmod=0755 /out/tofu /usr/local/bin/tofu
COPY --from=tofu-builder --chmod=0644 /out/LICENSE /usr/share/licenses/tofu/LICENSE
RUN test -s /usr/share/licenses/tofu/LICENSE && \
    tofu version

# The license notices of the Go modules that yq, helm, leeway and tofu link,
# from the tool-notices stage: for each tool a README and third_party/, beside
# the LICENSE that is there. One COPY for the four, into directories that
# exist, and after the chmod of the yq and helm directories above, so no
# later layer holds the files a second time. The RUN proves, for each tool,
# the README, the license of Go, and the license of the tool's own module
# among those of the modules it links; and for tofu the one zip file of its
# source, which the README names with its version, and the archive of the
# go.mod and go.sum of its build.
#
# The RUN also opens /usr/share/licenses and the directory of each of the
# four. A COPY above with `--chmod=0644` made each of them, and BuildKit gives
# a directory that a COPY makes the mode of the option, in which only root
# enters it: the agent, uid 1000, could read no license file of the image. The
# chmod names the five directories and is not recursive, so it holds no file
# of an earlier layer a second time. The directories below them come from the
# tool-notices stage with the modes they have there. These checks run as root
# and pass on any mode: the `su agent` RUN below, after the login exists,
# reads the files as the agent.
COPY --from=tool-notices /out/licenses/ /usr/share/licenses/
RUN test -s /usr/share/licenses/yq/README && test -s /usr/share/licenses/yq/third_party/go/LICENSE && \
    test -s /usr/share/licenses/yq/third_party/github.com/mikefarah/yq/v4/LICENSE && \
    test -s /usr/share/licenses/helm/README && test -s /usr/share/licenses/helm/third_party/go/LICENSE && \
    test -s /usr/share/licenses/helm/third_party/helm.sh/helm/v3/LICENSE && \
    test -s /usr/share/licenses/leeway/README && test -s /usr/share/licenses/leeway/third_party/go/LICENSE && \
    test -s /usr/share/licenses/leeway/third_party/github.com/go-steer/leeway/LICENSE && \
    test -s /usr/share/licenses/tofu/README && test -s /usr/share/licenses/tofu/third_party/go/LICENSE && \
    test -s /usr/share/licenses/tofu/third_party/github.com/opentofu/opentofu/LICENSE && \
    set -- /usr/share/licenses/tofu/source/opentofu-v*.zip && test "$#" -eq 1 && test -s "$1" && \
    test -s /usr/share/licenses/tofu/source/build-module.tar.gz && \
    chmod 0755 /usr/share/licenses /usr/share/licenses/yq /usr/share/licenses/helm /usr/share/licenses/leeway /usr/share/licenses/tofu

# In the agent container `python3` resolves through PATH into the Hermes venv,
# so a shell command there gets these for free; here python3 is the bare base
# image. Skill scripts that parse YAML (`gke-kueue-troubleshooting/scripts/`)
# depend on `pyyaml` here, while the heavier helper scripts
# (`credential_proxy.py`, `platform_mcp_server.py`, `session_kv_server.py`,
# `profile_cron_tick.py`, `cluster_agent_profile.py`) run in the agent pod.
# Two packages rather than the venv's ~150: skill scripts and scripts written
# on the fly parse YAML or make an HTTP call, and reach for the standard library
# for everything else.
#
# Not the google-cloud or kubernetes clients, which are the bulk of what is left
# there. Both authenticate before they are useful and the sandbox holds no
# credential for either to find, so they would import and then fail; a skill
# needing one goes through the wrapped CLIs, or through the broker's read-only
# Cloud API relay (`credential_proxy_client.ApiSession`, over `requests`)
# for the REST reads no CLI exposes, which is the whole arrangement.
#
# Every distribution is pinned, the two named above and the four `requests`
# depends on, and `--no-deps` with `pip check` fails the build when a bump of
# one needs another that the list does not carry. The pins are the lines of
# deploy/sandbox/python/requirements.txt, where Dependabot proposes a bump
# (.github/dependabot.yml). The build reads the file through a mount of its
# directory on /srv, a directory the base image has, so no layer holds it.
# That directory holds the one file, so no other file of deploy/sandbox builds
# this step again.
#
# python3-pip is installed transiently for this RUN and purged right after
# `pip check`. Nothing installs a package here at run time: no skill or script
# calls pip, dist-packages is root's and the agent's user site is unwritable,
# and where the NetworkPolicy is enforced the pod reaches no package index.
# Purging python3-pip removes pip and its vendored copies of urllib3, msgpack
# and setuptools, which scanners report and no upgrade of the packages above
# reaches. Ubuntu's apt python3 does not bundle ensurepip. `hash -r`
# before the guard: the shell remembers where it found `pip` a line earlier,
# and `command -v` answers from that memory.
#
# Last, the license files of the six distributions go to
# /usr/share/licenses/python-packages (hack/licenses/python_notices.py), and
# the build fails on a distribution that carries none. It runs after pip is
# gone, so the directory lists what ships. The script comes from a mount on
# /mnt, a directory the base image has, so no layer holds it.
RUN --mount=type=bind,source=hack/licenses,target=/mnt \
    --mount=type=bind,source=deploy/sandbox/python,target=/srv \
    DEBIAN_FRONTEND=noninteractive apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3-pip && \
    python3 -m pip install --break-system-packages --no-cache-dir --no-deps -r /srv/requirements.txt && \
    python3 -m pip check && \
    DEBIAN_FRONTEND=noninteractive apt-get purge -y --auto-remove python3-pip && \
    rm -rf /var/lib/apt/lists/* && \
    hash -r && \
    if python3 -m pip --version >/dev/null 2>&1 || command -v pip >/dev/null 2>&1 || command -v pip3 >/dev/null 2>&1; then \
        echo "pip is still in the sandbox image" >&2; \
        exit 1; \
    fi && \
    python3 -c 'import yaml, requests' && \
    python3 -B /mnt/python_notices.py save /usr/share/licenses/python-packages

# Precompile the standard library and installed packages to bytecode at build
# time (#4027). PYTHONDONTWRITEBYTECODE=1 (needed so root runs do not write
# caches into /opt/defaults) prevents Python from caching bytecode at runtime.
# On Ubuntu, sysconfig's stdlib (/usr/lib/python3.<minor>/) and purelib
# (/usr/local/lib/python3.<minor>/dist-packages/) are disjoint, so both are
# compiled here. That avoids re-compiling from source on every invocation of
# python3 or credential-proxy-exec and never touches /opt/defaults, so
# PYTHONDONTWRITEBYTECODE=1 can safely stay.
#
# No `-o`: the runtime sets neither PYTHONOPTIMIZE nor -O, so it looks for the
# plain `.cpython-NNN.pyc` that a bare compileall writes, not an `.opt-N` one.
# An `-o` or `-oN` would write `.opt-N.pyc` files that nothing loads, quietly
# putting the runtime back to compiling from source.
RUN STDLIB="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["stdlib"])')" && \
    PURELIB="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" && \
    [ -d "$STDLIB" ] && [ -d "$PURELIB" ] && \
    { python3 -m compileall -q -j 0 "$STDLIB" "$PURELIB" || true; } && \
    [ "$(find "$STDLIB" -name '*.pyc' ! -name '*.opt-*.pyc' ! -path "$PURELIB/*" | head -500 | wc -l)" -ge 500 ] && \
    [ "$(find "$PURELIB" -name '*.pyc' ! -name '*.opt-*.pyc' | head -50 | wc -l)" -ge 50 ]

# A real git with no credential and no way to reach a host.
#
# The sandbox holds no forge token, so anything that talks to a remote runs in
# the broker. The version-control skill is built the other way round: a
# repository arrives as a bundle and is unpacked here with no remote, so `git
# log`, `git show`, `git blame` and `ls-files --stage` against that clone are
# questions about objects this container already holds. Answering them here
# rather than in the broker is what keeps a repository's own history -- and the
# `.git/config` that came with it -- out of the container holding the token.
# See docs/designs/version-control-support.md.
#
# The binary lives at /opt/vcs/libexec/git. vcs_client.py reaches it by that
# absolute path -- see LOCAL_GIT there, and the KUBE_AGENTS_LOCAL_GIT it reads --
# and git's own re-exec reaches it through /usr/lib/git-core, its compiled-in
# exec path. The name `git` on PATH is /opt/vcs/bin/git, a wrapper that runs it
# with hooks disarmed (deploy/sandbox/vcs-git.sh says what it covers and what it
# does not). There is no credential shim named `git` or `gh` beside it: a shim
# owning the name is how the agent leaves the abstraction, and the measurement
# says so -- with the version-control skill loaded and a shim still on `git`,
# agents still reached for the shim over the verbs.
# docs/designs/version-control-support.md carries the reasoning.
#
# What makes putting this git on a PATH safe is that it cannot present a
# request to a forge. Git reaches a network three ways and each
# gets its own answer; docs/designs/version-control-support.md §3 is the
# argument, this is the mechanism.
#
# The HTTP family goes by remote helper: `git fetch`, `git clone` and `git push`
# against an https URL all run git-remote-https, a separate executable in
# /usr/lib/git-core -- git-remote-http is the binary and ftp, ftps and https are
# symlinks to it -- so deleting it removes the capability. ext and fd are not
# like that: their entries in that directory are symlinks to `git` itself
# because both are builtins, dispatched from git's own table without consulting
# the filesystem. What stops `ext::` is git's protocol allowlist, where
# `protocol.ext.allow` has defaulted to `never` since 2.12, and the probe below
# asserts that refusal by its own message rather than pretending an `rm`
# produced it. `fd::` needs a descriptor the parent already opened, so it
# reaches whatever the caller could reach anyway and opens nothing new.
#
# `ssh://` is dialled from git's own code by exec'ing an ssh *client*, and
# openssh-server brings one in as a dependency. Review caught an earlier version
# of this layer claiming "cannot dial out" with that client still present. It
# is deleted here -- ssh, scp, sftp and the agent tools; ssh-keygen stays for
# the entrypoint and sftp-server stays for sshd -- and the guard asserts the
# absence the same way it asserts git's placement, because an unrelated package
# pulling openssh-client back in would restore the route silently. The control
# is a deletion and not GIT_ALLOW_PROTOCOL or protocol.*.allow on purpose: inside
# the sandbox the agent owns its environment and its config files, so a setting
# is a default it can turn off, and only the absence of a file survives that.
#
# `git://` opens port 9418 from inside git and cannot be disarmed by removing a
# file. It is left, by the design's own decision: the anonymous daemon protocol
# is read-only, spends no credential, and no forge in scope serves writes over
# it, so it buys an agent nothing a plain outbound socket would not -- which is
# a question about egress from the sandbox, answered by the network policy, and
# not about this binary.
#
# The four server-side helpers in /usr/bin go too, but only for tidiness. They
# are what a *remote* runs, and `git upload-pack` is a builtin of the front-end
# binary, so deleting /usr/bin/git-upload-pack does not remove the capability
# and never did. An earlier version of this layer claimed it did and guarded the
# claim with `git <helper> --help`, which git rewrites to `git help <helper>`
# and execs man; this image has no man, so all four probes exited 128 and the
# guard passed no matter what the image contained.
#
# So the guard is a live probe per transport, and it matches the message rather
# than the exit status. Every one of these URLs fails whatever the image does --
# example.invalid does not resolve -- so an assertion that only checks for
# failure passes on an image with the helpers still installed. The message is
# what separates "there is no transport" from "there is a transport and no
# network". The file:// probe at the end is the other half of that: it fails if
# the git here has been broken outright rather than disarmed, which is the way a
# guard like this otherwise starts passing for the wrong reason.
#
# The two shapes below are both "no helper". Which one git prints depends on
# whether /usr/lib/git-core/git exists -- it does here, so git's external
# dispatch finds it and reports an unknown subcommand; without it the message is
# the classic "Unable to find remote helper". Accept either, so this layer does
# not fail on an unrelated change to the exec-path symlink.
RUN apt-get update && \
    apt-get install -y --no-install-recommends git && \
    rm -rf /var/lib/apt/lists/* && \
    mkdir -p /opt/vcs/libexec && \
    mv /usr/bin/git /opt/vcs/libexec/git && \
    ln -sf /opt/vcs/libexec/git /usr/lib/git-core/git && \
    rm -f /usr/bin/ssh /usr/bin/scp /usr/bin/sftp /usr/bin/ssh-add /usr/bin/ssh-agent && \
    rm -f /usr/bin/git-receive-pack /usr/bin/git-shell \
          /usr/bin/git-upload-archive /usr/bin/git-upload-pack && \
    rm -f /usr/lib/git-core/git-remote-http /usr/lib/git-core/git-remote-https \
          /usr/lib/git-core/git-remote-ftp /usr/lib/git-core/git-remote-ftps && \
    /opt/vcs/libexec/git --version && \
    for helper in http https ftp ftps; do \
        if [ -e "/usr/lib/git-core/git-remote-${helper}" ]; then \
            echo "sandbox git still has a remote transport: ${helper}" >&2; \
            exit 1; \
        fi; \
        if ! /opt/vcs/libexec/git ls-remote "${helper}://example.invalid/x.git" 2>&1 \
             | grep -qE "'remote-${helper}' is not a git command|Unable to find remote helper"; then \
            echo "sandbox git still resolves a ${helper} transport" >&2; \
            /opt/vcs/libexec/git ls-remote "${helper}://example.invalid/x.git" >&2 2>&1 || true; \
            exit 1; \
        fi; \
    done && \
    for client in ssh scp sftp; do \
        if command -v "${client}" >/dev/null 2>&1; then \
            echo "sandbox still has an ssh client: ${client}" >&2; \
            exit 1; \
        fi; \
    done && \
    if ! /opt/vcs/libexec/git ls-remote ssh://example.invalid/x 2>&1 \
         | grep -qiE "cannot run ssh|ssh: No such file|unable to fork|ssh: not found"; then \
        echo "sandbox git still dials ssh://" >&2; \
        /opt/vcs/libexec/git ls-remote ssh://example.invalid/x >&2 2>&1 || true; \
        exit 1; \
    fi && \
    if ! /opt/vcs/libexec/git ls-remote 'ext::sh -c whoami' 2>&1 \
         | grep -q "transport 'ext' not allowed"; then \
        echo "sandbox git does not refuse the ext transport" >&2; \
        exit 1; \
    fi && \
    /opt/vcs/libexec/git init -q /tmp/vcs-guard && \
    /opt/vcs/libexec/git ls-remote file:///tmp/vcs-guard >/dev/null && \
    /opt/vcs/libexec/git -C /tmp/vcs-guard -c user.name=g -c user.email=g@x commit -q --allow-empty -m g && \
    /opt/vcs/libexec/git -C /tmp/vcs-guard bundle create /tmp/vcs-guard.bundle HEAD master 2>/dev/null \
      || /opt/vcs/libexec/git -C /tmp/vcs-guard bundle create /tmp/vcs-guard.bundle HEAD main && \
    /opt/vcs/libexec/git clone -q /tmp/vcs-guard.bundle /tmp/vcs-guard-clone && \
    rm -rf /tmp/vcs-guard /tmp/vcs-guard.bundle /tmp/vcs-guard-clone

# Root-owned and empty: the wrapper points `core.hooksPath` here, and a
# directory the agent could write to would be a hooks directory it controls.
COPY --chmod=0755 deploy/sandbox/vcs-git.sh /opt/vcs/bin/git
COPY --chmod=0644 deploy/sandbox/vcs-path.sh /etc/profile.d/vcs-path.sh
RUN mkdir -p /opt/vcs/share/no-hooks && \
    chmod 0555 /opt/vcs/share/no-hooks && \
    /opt/vcs/bin/git --version

# The login the agent connects as. `usermod -p '*'` matters: useradd leaves a
# '!' in /etc/shadow, which sshd reads as a locked account and refuses even for
# public-key auth. '*' means "no password login is possible", which is what is
# actually wanted.
#
# /run/sshd is sshd's privilege-separation directory and must exist before it
# will start.
#
# /opt/data is the model's durable directory, created here so the image is
# runnable without a volume; when the StatefulSet mounts its PVC over the top,
# the entrypoint re-establishes ownership. It carries the same path as the agent
# pod's Hermes home on purpose — the SOPs, skills and model-written scripts that
# name /opt/data resolve on both sides of the SSH connection instead of failing
# on a directory that exists in only one pod. The two are separate volumes and
# nothing is copied between them; the marker file the entrypoint writes is how a
# script or a person tells which side they are on.
#
# /var/lib/sandbox-sshd holds the host keys and is root-owned, deliberately on a
# different volume from the one above. The model owns /opt/data's mount point, so
# it can rename any entry there — a private key on that volume is one the model
# can read today or displace tomorrow, whatever the mode on the file itself.
#
# /home/agent/.hermes is root-owned and unwritable, which is half of what closes
# the sandbox's one write channel back into the agent pod. Hermes' ssh backend
# keeps a file sync over this directory: it pushes at connect and, in
# FileSyncManager.sync_back, tars the whole tree back and copies anything new or
# changed onto the agent pod's Hermes home. Skills are in that tree, so a file
# the model writes here lands in the gateway's skills/ — instructions the next
# session loads into context, on a volume that outlives this pod. It costs
# nothing to stop: nothing in this image reads the pushed copy. The sandbox's
# authoritative skills come from /opt/defaults/skills (see the note further
# down), and what Hermes pushes here is the wrong profile's tree anyway.
#
# The mode binds the directory; it does not bind the NAME. Removing a directory
# takes write on the parent rather than on the directory, so while /home/agent
# was owned by uid 1000, `rmdir ~/.hermes && mkdir ~/.hermes` returned a writable
# one to the model and the sync resumed on the next command. The home is
# root-owned now (below), which stops that rmdir, and a mount is the second
# layer, the one that also holds against root. The operator mounts an
# empty read-only volume over this path (shellSandboxHermesHomePath in
# k8s-operator/internal/controller/shell_sandbox_manifests.go), which makes the
# rmdir EBUSY. A build of this image run outside that StatefulSet keeps the mode
# and loses the guarantee. The image trees under /opt/data use the same pattern
# for the same reason: root-owned files, and a read-only mount over each tree so
# the model cannot swap the directory (deploy/sandbox/entrypoint.sh, step 1a).
#
# The far end degrades quietly, which is why this works from one side.
# _ensure_remote_dirs runs `mkdir -p` and ignores the exit status; the push then
# fails inside FileSyncManager.sync, which catches it, rolls its state back and
# logs a warning; and sync_back returns early on `not self._pushed_hashes and
# not self._synced_files` without opening a connection at all. The cost is that
# warning, once per sync cycle.
#
# /home/agent is root-owned and holds no dotfiles: --no-create-home skips
# /etc/skel, and uid 1000 can create nothing in it. Every session in this pod
# runs as `agent` and shares the home for as long as the container lives, and
# several programs load code from it unasked. bash reads ~/.bashrc for the
# `bash -c` that sshd starts ForceCommand with, before session-command.sh runs.
# A login shell reads ~/.bash_profile, ~/.bash_login or ~/.profile, and
# Ubuntu's stock .profile puts ~/bin first on PATH. python3 imports
# usercustomize and runs .pth files from the user site-packages under ~/.local.
# With an agent-owned home, one session could plant any of these, and every
# later session ran it. An environment variable can switch off some of these,
# but not the first, and no list of them is complete. A home the model cannot
# write covers all of them.
#
# .ssh is root-owned for the same reason, and so is the authorized_keys the
# entrypoint installs there: an agent-owned file let the model authorise a key
# of its own. sshd's StrictModes accepts root ownership at every level.
# Nothing that runs here needs to write the home. Hermes works in
# TERMINAL_CWD=/opt/data and /tmp, the credential-proxy client writes under
# $HERMES_HOME, and vcs_client.py points HOME at a scratch directory of its own.
# Remove Ubuntu's default UID/GID 1000 user first (`USERGROUPS_ENAB yes` removes
# its empty group too) so `agent` takes UID 1000.
RUN userdel -r ubuntu && \
    useradd --no-create-home --home-dir /home/agent --shell /bin/bash --uid 1000 agent && \
    usermod -p '*' agent && \
    install -d -m 0755 -o root -g root /home/agent && \
    install -d -m 0755 -o root -g root /home/agent/.ssh && \
    install -d -m 0555 -o root -g root /home/agent/.hermes && \
    install -d -m 0755 /run/sshd && \
    install -d -m 0755 -o agent -g agent /opt/data && \
    install -d -m 0700 -o root -g root /var/lib/sandbox-sshd

# The second principal, for trusted code in the agent pod reaching in to run a
# cluster command. It exists because `agent` cannot be used for that. A caller
# logged in as `agent` is the same uid as every process the model starts, and
# works in directories the model owns (/opt/data, /tmp), so the model can choose
# what that caller sees, and the forged output comes back as a trusted tool
# result. The first such route was ~/.bashrc, which bash sources for a
# non-interactive `ssh host cmd`. The home is root-owned now (above), but the
# account split does not depend on every such route being found.
#
# Both principals are authorised by the same key. A second keypair would buy
# nothing: the private half lives only in the agent pod, which the model has no
# way to execute in once the shell, the file tools and execute_code are all
# over here.
#
# --no-user-group and an explicit gid keep this account out of the `agent`
# group. No skeleton files: /etc/skel/.bashrc in this home would be one more
# thing to reason about, and a non-interactive ssh command needs none of them.
# The home is 0700 and owned by hermes, so uid 1000 cannot read or write any
# part of it, .ssh included.
#
# .kubeconfigs is where the platform MCP server's `get-credentials` writes and
# its kubectl reads (platform_mcp_server._thread_kubeconfig_path). It has to be
# somewhere uid 1000 cannot write: a kubeconfig names an `exec` credential
# plugin — a binary and its argv — and kubectl runs it, so a kubeconfig the
# model can author is arbitrary code execution as the one account here it is not
# meant to reach. /opt/data and /tmp are both shared with `agent`. Created in
# the image rather than at first use, which keeps the runtime path to one round
# trip and the mode out of the hands of whatever creates it.
RUN groupadd --gid 1001 hermes && \
    useradd --no-create-home --no-user-group --gid 1001 --uid 1001 \
        --home-dir /home/hermes --shell /bin/bash hermes && \
    usermod -p '*' hermes && \
    install -d -m 0700 -o hermes -g hermes /home/hermes && \
    install -d -m 0700 -o hermes -g hermes /home/hermes/.ssh && \
    install -d -m 0700 -o hermes -g hermes /home/hermes/.kube && \
    install -d -m 0700 -o hermes -g hermes /home/hermes/.kubeconfigs

# The credential-aware CLIs: symlinks to one client that forwards argv to the
# credential proxy over HTTP and prints back what the proxy's own copy of the
# binary produced. The agent never holds the credential.
#
# This is the only image that has them. The agent image carried the same four
# until #737 took them out along with every native CLI, so a credential-proxy
# call can now originate only here; the guard at the end of that image's
# `platform` stage fails the build if any of it reappears there.
#
# credential-proxy-path.sh stays under deploy/shared/, where it was when both
# images used it. It puts /opt/credential-proxy/bin ahead of the native
# binaries on the PATH of login shells. Hermes' ssh backend snapshots
# its environment once with `bash -l -c` and replays that snapshot for every
# later command (tools/environments/base.py), so a file in /etc/profile.d is
# read exactly the way it is for the local backend.
#
# The wrappers need CREDENTIAL_PROXY_URL to point at a reachable proxy. That is
# this pod's loopback when the proxy is a container of the sandbox StatefulSet,
# which the operator does when Workload Identity Federation is configured
# (docs/designs/agent-shell-sandboxing.md). Without it the variable is unset and
# these wrappers resolve, run, and report "credential proxy unavailable" — which
# is the honest answer, and a much better one than a kubectl that is silently
# absent.
#
# credential-proxy-exec is a launcher that imports the client as a module, so
# Python loads the client from bytecode compiled here and does not compile its
# source at every brokered call. `unchecked-hash` bytecode is loaded without a
# look at the source, and PYTHONDONTWRITEBYTECODE=1 does not stop compileall
# from writing it. No `-o`, as for the standard library above. An edit of the
# module in a running container has no effect until it is compiled again.
# /opt/defaults/scripts keeps its own copy, with no bytecode beside it.
COPY --chmod=0755 deploy/shared/credential-proxy-exec.py /opt/credential-proxy/libexec/credential-proxy-exec
COPY --chmod=0644 agents/platform/scripts/credential_proxy_client.py /opt/credential-proxy/libexec/credential_proxy_client.py
RUN python3 -m compileall -q --invalidation-mode unchecked-hash /opt/credential-proxy/libexec/credential_proxy_client.py && \
    ln -s /opt/credential-proxy/libexec/credential-proxy-exec /usr/local/bin/credential-proxy-exec && \
    python3 -v /usr/local/bin/credential-proxy-exec --help 2>&1 | \
        grep "code object from '/opt/credential-proxy/libexec/__pycache__/credential_proxy_client\.cpython-[0-9]*\.pyc'" >/dev/null
COPY --chmod=0755 deploy/shared/credential-proxy-path.sh /etc/profile.d/credential-proxy-path.sh
COPY --chmod=0644 deploy/sandbox/sshd_config /etc/ssh/sshd_config
COPY --chmod=0755 deploy/sandbox/entrypoint.sh /usr/local/bin/sandbox-entrypoint
# The ForceCommand the sshd_config names for the `agent` account. Root-owned and
# 0755: the model can run it and cannot rewrite it, which is the point, since
# sshd runs it for every session that account opens.
COPY --chmod=0755 deploy/sandbox/session-command.sh /usr/local/bin/sandbox-session-command
# Started by the entrypoint as root before sshd: it stops the largest session
# process when the container nears its memory limit, so one oversized command
# fails instead of the container being OOMKilled with every session in it.
# Root-owned under libexec, so a session can neither rewrite nor stop it.
COPY --chmod=0755 deploy/sandbox/shell-memory-guard.py /usr/local/libexec/shell-memory-guard
# The kubectl admission /usr/local/bin/kubectl execs: it charges a large `get` the
# peak the cost table lists for it and refuses one the shell cannot hold, before
# it starts. The table is profiled ahead of time
# (.agents/skills/update-kubectl-cost-table); nothing is estimated at run time.
COPY --chmod=0755 deploy/sandbox/kubectl-admit.py /usr/local/libexec/kubectl-admit
# The table's directory first, so it's 0755: a COPY --chmod creates every
# missing directory on its destination path with the file's mode (BuildKit's
# fsutil MkdirAll), and under buildx, which publishes the images, that left
# /usr/local/share/kube-agents 0644. The agent user couldn't read the table, and
# the admission fails open on a table it can't read. A directory that exists
# keeps its mode; the RUN after the table checks it as that user.
RUN mkdir -p /usr/local/share/kube-agents
COPY --chmod=0644 deploy/sandbox/kubectl-costs.json /usr/local/share/kube-agents/kubectl-costs.json
# kubectl's preferences file, which the wrapper above names in KUBERC. Root-owned
# and 0644 like the table: a session reads it and cannot write it.
COPY --chmod=0644 deploy/sandbox/kubectl-kuberc.yaml /usr/local/share/kube-agents/kubectl-kuberc.yaml
# Root reads through any mode, so only a read as the agent's login sees a table
# that login can't read. kubectl exits 1 on every command, `version` included,
# when the file KUBERC names is missing, unreadable or not a preferences document
# it knows; a login that could write the file could set any flag's default. The
# read and write tests cover the modes. The last step runs the installed kubectl
# through the installed wrapper as that login: `describe --help` needs no server,
# and kubectl applies the file's `describe` entry to it, so it fails on a file
# kubectl cannot decode, an option `describe` does not have, or a value the option
# does not take (`version --client` fails on the first only). It does not show the
# default took effect: smoke-test.sh section 5 does, on the running image.
#
# The same login reads the license files of the four compiled tools (the
# tool-notices COPY above): for each the README, the LICENSE and the license
# of Go, and for tofu the license of its own module, five directories below
# /usr/share/licenses, the zip file of its source and the archive of the
# go.mod and go.sum of its build. A directory on one of those paths that only
# root enters fails the read. The login cannot write the directory of the
# source. All of it is inside the one quoted command, so a failure of any part
# fails the build. tests/test_image_tool_notices.py requires this to be the
# one `RUN su agent` after that COPY: add a later check to this command.
RUN su agent -s /bin/sh -c 'test -r /usr/local/share/kube-agents/kubectl-costs.json && test -r /usr/local/share/kube-agents/kubectl-kuberc.yaml && test ! -w /usr/local/share/kube-agents/kubectl-kuberc.yaml && test ! -w /usr/local/share/kube-agents && /usr/local/bin/kubectl describe --help >/dev/null && for tool in yq helm leeway tofu; do cat /usr/share/licenses/$tool/README /usr/share/licenses/$tool/LICENSE /usr/share/licenses/$tool/third_party/go/LICENSE >/dev/null || exit 1; done && test -r /usr/share/licenses/tofu/third_party/github.com/opentofu/opentofu/LICENSE && head -c 4 /usr/share/licenses/tofu/source/opentofu-v*.zip >/dev/null && test -r /usr/share/licenses/tofu/source/build-module.tar.gz && test ! -w /usr/share/licenses/tofu/source'

# What the agent's shell actually reads and runs, staged at /opt/defaults for the
# entrypoint to copy onto the volume (step 1a). Same two-part arrangement as the
# agent image (deploy/shared/docker-entrypoint.sh steps 2a/2b): a PVC mounts over
# /opt/data and would otherwise shadow anything baked there, so the image keeps its
# copy somewhere the mount cannot reach and the entrypoint puts it in place on
# every start -- under the operator, from the init container, before the shell
# mounts each tree read-only.
#
# It has to be here at all because the shell moved. A SKILL.md tells the model to
# run `"$HERMES_HOME"/scripts/github_token_refresh.py`; before #737 that resolved
# in the agent container, and now the command runs over SSH in this one. The three
# trees below are what those instructions name.
#
#   skills/     — the skill directories' own scripts/ and assets/. Discovery still
#                 happens in the agent pod, which reads SKILL.md from the platform
#                 profile and puts it in the prompt; what arrives here is only the
#                 part the resulting shell command touches.
#   governance/ — the SOPs. `fleet-audit` sends the model to them by full path
#                 (`/opt/data/profiles/platform/governance/compliance_audit_sop.md`)
#                 and the model reads them with a file tool, which is also over SSH now.
#   scripts/    — the shared modules, as an allowlist rather than the directory.
#
# Hermes' own ssh backend separately syncs a skills tree to /home/agent/.hermes/skills.
# That one is not authoritative and nothing here reads it: iter_skills_files resolves
# its source from HERMES_HOME, which names the machine-level home rather than the
# active profile, so it uploads the *chat* profile's skills — 19 of the platform
# agent's own are missing from it, and the copies it does send lag the image. The
# baked tree below is what $HERMES_HOME and TERMINAL_CWD both point at.
COPY agents/platform/skills/ /opt/defaults/skills/
COPY agents/platform/governance/ /opt/defaults/governance/

# The shared-scripts allowlist: the entry points a SKILL.md names, plus the
# transitive closure of what they import. Enumerated rather than copied wholesale
# because most of agents/platform/scripts/ is agent-pod machinery — the MCP server,
# the gateway relay, the cron tick — and a copy of it here would be code that cannot
# work, sitting where the model will find it and try.
#
#   sandbox_exec.py        the both-sides-safe dispatch; inert here (no
#                          /etc/hermes/config.yaml, so it runs commands locally)
#   repo_ref.py            the one repository parser, imported by forge,
#                          github_token_refresh and gitops_workspace. Stdlib
#                          only and deliberately so — the sidecar imports it
#                          across the credential boundary, so it may not reach
#                          for anything that shells out
#   forge.py               the typed layer over the version-control verbs —
#                          pull requests, comments, identity, permission —
#                          imported by pr_conversation. Not a REST client and no
#                          longer a GitHub one: it asks the broker for a verb and
#                          a forge module answers it, so it imports vcs_client
#                          rather than anything that speaks HTTP
#   pr_triggers.py         imported by pr_conversation, imports forge
#   github_token_refresh.py  imported for its `log` by submit_suggestion
#   wif_credentials.py     imported by github_token_refresh, and reached only by
#                          the branch the proxy container takes; here so that the
#                          import at the top of that script resolves
#   gitops_workspace.py    what is left of it that this container reads: the
#                          managed-repository config (`get_managed_github_repos`,
#                          `is_valid_repo_slug`, `validate_repo_org`), which every
#                          skill checks a `--repo` against before it acts. Its
#                          leased clone is still used from here by the skill
#                          that reads a whole tree, inspect-repository
#                          (`ensure_workspace(..., lease=...)`), by fleet-audit's
#                          audit_report, whose directory-mode fallback still
#                          reaches for it (the content mode it runs in does not),
#                          and by fleet-upgrade-verification's api_deprecation_scan
#                          only when CREDENTIAL_PROXY_URL is not set.
#                          Every working copy that *proposes* a change goes
#                          through `vcs_client`
#   gitops_preflight.py    the one-line answer a PR-writing skill or SOUL.md is to run
#                          first: is a GitOps repository registered and readable.
#                          It reads the registry through gitops_workspace
#                          and, with --repo, probes it through vcs.py; stdlib only
#   credential_proxy_client.py  how anything here reaches the broker at all, and
#                          the only way out of this container that carries a
#                          credential. Imported by vcs_client, and through it by
#                          every verb. The same file is also COPYed to
#                          /opt/credential-proxy/libexec above, for the
#                          kubectl/gcloud shim's launcher; that folder is not
#                          on these scripts' module path, so it is staged here
#                          as well
#   command_policy.py      the kubectl write classifier credential_proxy_client
#                          imports for --record-kubectl-write-attempt (the worker
#                          image's session kubectl wrapper runs it; nothing here
#                          does). Shipped beside the client so the client's
#                          imports resolve to root-owned code; pure stdlib
#   credential_shapes.py   the token shapes the feedback gate refuses and the broker
#                          redacts before logging: one list, imported by
#                          feedback_broker and submit_suggestion here and by
#                          credential_proxy off-pod
#   feedback_broker.py     the constants the kube-agents-feedback client reads (the
#                          route, the statuses, the fallback links, the payload's
#                          normalisation); the same module's broker half files the
#                          form from the broker pod, which is the side with egress
#   feedback_summary.py    the usage summary's collect, render and audit, imported
#                          by the same client for its `summary` subcommand: the
#                          resource read goes through the kubectl shim, and the
#                          in-pod sources are left off (exec is a write verb to
#                          the broker's command policy)
#   fleet_scope_args.py    the flags (`--scope-projects`, `--scope-unread`,
#                          `--scope-exclude-clusters`, `--scope-network-hosts`) the
#                          fleet-audit collectors take the install's declared scope
#                          by. The scope's snapshot sits on the agent pod's data
#                          volume, which this container does not share, so the agent
#                          reads it through the platform MCP server's fleet_scope tool
#                          and passes the flags on; this module parses them
#   kubeagents_switches.py the earned-autonomy switches' one reader: the root-owned
#                          files entrypoint.sh writes, then the session's variables
#   automation_rules.py    checks a GitOps checkout's .kube-agents/automation.yaml,
#                          the checkouts being here; imports kubeagents_switches
#   post_merge_stepdown.py opens the revert and the rules-file pull request for an
#                          auto-merged fix still broken after merge; imports
#                          automation_rules, kubeagents_switches and vcs_client
#   automerge_switch.py    the autonomy dial's per-kind switch: the rules-file pull
#                          request that turns auto-merge on or off for a kind of
#                          fix in one repository; imports automation_rules,
#                          automerge_blockers, automerge_switch_proposal,
#                          post_merge_stepdown, kubeagents_switches and vcs_client
#   automerge_switch_proposal.py  what that pull request is: its branch name, its
#                          texts and its edit of the rules file; imports
#                          automation_rules
#   post_merge_offer.py    opens the draft rules-file pull request that offers
#                          auto-merge for a kind of fix; imports post_merge_stepdown,
#                          repo_ref and clean_merges, whose thresholds it states
#   clean_merges.py        the clean-merge threshold; imports repo_ref
#   broker_admission.py    how wide the fleet-audit collectors sweep: it reads what
#                          the broker admits at once (GET /v1/exec/admission)
#                          through credential_proxy_client and sizes their pools
#                          from it, falling back to four. Every sweep collector
#                          imports it at load
#   logging_reads.py       a `gcloud logging read` through the broker's Cloud API
#                          relay (credential_proxy_client.ApiSession), for the
#                          stockout collector, the GCE compute collector and the
#                          readiness report's audit-log rules; when the relay does
#                          not answer, they run gcloud
#   vcs_client.py          the client half of the verb surface: it composes a
#                          request, sends it over the line above, and raises on a
#                          refusal. `vcs.py`, `forge.py`, submit-suggestion,
#                          inspect-repository and fleet-upgrade-verification's
#                          api_deprecation_scan all go through it, and it is
#                          the only thing in this image that composes a
#                          `/v1/vcs/<verb>` request. Other scripts
#                          here -- github_token_refresh, gke_endpoint,
#                          fleet-audit -- do reach the proxy directly, for its
#                          other routes, not for a forge verb
#   manifest_attribution.py  the kube-agents attribution keys submit-suggestion
#                          adds to the objects a pull request writes, and the
#                          switch fleet-audit's no-pdb fix reads; it imports
#                          fix_recipes/yaml_edit, staged below
#   workspace_paths.py     the workspace protocol's path validator, imported by
#                          fleet-audit's audit_report to check each path prefix
#                          before it asks for a copy. The broker delegates to
#                          this same file, so the two ends cannot drift into
#                          disagreeing about what is under `.git`
#   declared_intent_search.py  the declared-intent search fleet-audit's
#                          audit_report imports when it loads; the broker
#                          imports the same file, so the harness and the broker
#                          read a note the same way (#7950)
#   gke_endpoint.py        the DNS-endpoint decision gke-networking sends the model
#                          to read; stdlib only, and nothing in it is agent-pod-bound
#   cluster_preflight.sh   the Cluster Agent's first command on every kanban task
#                          (agents/cluster/SOUL.md); its kubectl is a proxy wrapper
#   stall_report.py        the Cluster Agent's gke-stall-detection detector; stdlib
#                          only, and its kubectl reads go through the same wrapper.
#                          Here rather than in the skill bundle because the cluster
#                          skill trees are not staged in this image (see
#                          deploy/sandbox/entrypoint.sh: everything agents/cluster
#                          names is under /opt/data/scripts)
#   audit_cluster.sh       the Cluster Agent's gke-workload-security audit; its
#                          gcloud read goes through the same wrapper. Here for the
#                          reason stall_report.py is, and copied from the Platform
#                          Agent's synced skill so both agents run one file
#   audit_storage.py       single-pass storage collector (PVCs, PVs, StorageClasses,
#                          VolumeAttachments) for Cluster Agent domain audits (#3285)
#   audit_networking.py    single-pass ingress, Gateway API, and LoadBalancer collector
#                          for Cluster Agent domain audits (#3285)
#   audit_certificates.py  single-pass cert-manager CRD, Certificate, Issuer, and GKE
#                          ManagedCertificate collector (#3285)
#   workload_triage.py     the Cluster Agent's workload-triage-scan reader: one
#                          pass over pods, controllers and Warning events; reads
#                          current-context locally via credential_proxy_client,
#                          its kubectl reads go through the same wrapper, and it
#                          is here for the same reason as stall_report.py
#   kcc_fleet_audit.py     batched parallel Config Connector (KCC) CRD and custom
#                          resource auditor for Cluster Agent KCC audits (#3142)
#   inventory_findings.py  the onboarding ranking card's bridge from
#                          INVENTORY.raw.md to the findings queue
#                          (governance/inventory_prioritize_sop.md). `extract`
#                          and `select` are stdlib and run here; `select`
#                          chooses the report's items from the scores file.
#                          `register` calls the queue on the agent pod's
#                          loopback, which this container cannot reach, so it
#                          exits 13, the SOP goes on to `select`, and
#                          bootstrap_delivery.py registers the batch from the
#                          agent pod
#   findings_queue.py      imported by inventory_findings for the finding
#                          schema it validates against. Its sqlite3 functions
#                          take a connection the caller opens, and nothing here
#                          opens one
#   machine_family_preflight.py  read-only GKE node-pool machine-family migration
#                          pre-flight validator (n1/e2/n2/n2d/c3/n4/c4 -> n2,
#                          n2d, n4, c3, c4) for gke-compute-classes,
#                          gcp-config-connector and gcp-terraform (#5733)
#   runbook_lookup.py      read-only OKF v0.2 team runbook lookup across
#                          configured managed and context repositories via
#                          vcs_client.snapshot (or local --repo), shared by
#                          Platform and Cluster Agents (#5044)
#   cloud_billing_pricing.py  read-only Cloud Billing Catalog SKU list-price
#                          comparison helper (VM families, GKE tiers, Standard
#                          vs. Autopilot) for gke-cost-analysis,
#                          gke-cost-optimization and gke-rightsizing-checks (#5735)
#   billing_export_queries.py  billed spend from the install's Cloud Billing
#                          export, by named query through the broker; says
#                          whether the install set it (gke-cost-analysis,
#                          gke-cost-optimization)
#
# agents/platform/scripts/test_sandbox_delivery.py holds this list to the agents'
# instructions: a skill that starts calling a shared script the sandbox does not
# have fails that test rather than failing in a pod.
#
# Deliberately absent, and stubbed below instead: three scripts that cannot run here.
# cluster_agent_profile.py and cluster_agent_reconcile.py shell out to
# `hermes profile create` and write /opt/data/profiles on the agent pod's PVC —
# cluster_agent_profile.py:325 says so of itself. eod_report_generator.py reads the
# session database on the agent pod's session volume; its SOP names it for a hand
# run, and its cron runs it in the agent pod. Leaving the paths empty reads as a
# broken image; the stub says what is actually true and exits non-zero.
COPY agents/platform/scripts/sandbox_exec.py \
     agents/platform/scripts/repo_ref.py \
     agents/platform/scripts/forge.py \
     agents/platform/scripts/pr_triggers.py \
     agents/platform/scripts/github_token_refresh.py \
     agents/platform/scripts/wif_credentials.py \
     agents/platform/scripts/gitops_workspace.py \
     agents/platform/scripts/gitops_preflight.py \
     agents/platform/scripts/credential_proxy_client.py \
     agents/platform/scripts/command_policy.py \
     agents/platform/scripts/credential_shapes.py \
     agents/platform/scripts/feedback_broker.py \
     agents/platform/scripts/feedback_summary.py \
     agents/platform/scripts/fleet_scope_args.py \
     agents/platform/scripts/kubeagents_switches.py \
     agents/platform/scripts/automation_rules.py \
     agents/platform/scripts/post_merge_stepdown.py \
     agents/platform/scripts/automerge_blockers.py \
     agents/platform/scripts/automerge_switch.py \
     agents/platform/scripts/automerge_switch_proposal.py \
     agents/platform/scripts/post_merge_offer.py \
     agents/platform/scripts/clean_merges.py \
     agents/platform/scripts/collector_run.py \
     agents/platform/scripts/broker_admission.py \
     agents/platform/scripts/logging_reads.py \
     agents/platform/scripts/vcs_client.py \
     agents/platform/scripts/manifest_attribution.py \
     agents/platform/scripts/workspace_paths.py \
     agents/platform/scripts/declared_intent_search.py \
     agents/platform/scripts/gke_endpoint.py \
     agents/platform/scripts/cluster_preflight.sh \
     agents/platform/scripts/stall_report.py \
     agents/platform/skills/gke-workload-security/scripts/audit_cluster.sh \
     agents/platform/scripts/audit_storage.py \
     agents/platform/scripts/audit_networking.py \
     agents/platform/scripts/audit_certificates.py \
     agents/platform/scripts/workload_triage.py \
     agents/platform/scripts/kcc_fleet_audit.py \
     agents/platform/scripts/inventory_findings.py \
     agents/platform/scripts/findings_queue.py \
     agents/platform/scripts/untrusted_text.py \
     agents/platform/scripts/machine_family_preflight.py \
     agents/platform/scripts/runbook_lookup.py \
     agents/platform/scripts/cloud_billing_pricing.py \
     agents/platform/scripts/billing_export_queries.py \
     /opt/defaults/scripts/
# The command policy above knows each global flag of the kubectl this image
# installs: check_kubectl_global_flags.py runs `kubectl options` and fails the
# build, with the names of the flags, for one that no table of command_policy.py
# has. The same check runs in the credential-proxy image, where the broker reads
# every kubectl command line with those tables, and in the worker image; the
# three pin one kubectl. -B, so the check writes no bytecode into
# /opt/defaults/scripts. The script is mounted for the RUN and is in no layer.
RUN --mount=type=bind,source=deploy/sandbox/check_kubectl_global_flags.py,target=/tmp/check_kubectl_global_flags.py \
    python3 -I -B /tmp/check_kubectl_global_flags.py /usr/local/libexec/kubectl /opt/defaults/scripts/command_policy.py
# automation_rules.py reads the kinds of fix from the fix-recipe registry, a
# package with one directory per kind, so it is its own COPY: a directory in the
# list above would land flattened into /opt/defaults/scripts.
COPY agents/platform/scripts/fix_recipes/ /opt/defaults/scripts/fix_recipes/
COPY --chmod=0755 deploy/sandbox/agent-pod-only-stub.py /opt/defaults/scripts/cluster_agent_profile.py
COPY --chmod=0755 deploy/sandbox/agent-pod-only-stub.py /opt/defaults/scripts/cluster_agent_reconcile.py
COPY --chmod=0755 deploy/sandbox/agent-pod-only-stub.py /opt/defaults/scripts/eod_report_generator.py

# Three things, in one layer.
#
# The tests stay out. The root .dockerignore now keeps the tests under agents/
# out of the build context, so the COPYs above bring none and no layer holds
# one; nothing here runs them, and test_audit_report.py alone is 354 KB. The
# two deletes below remain for a test that arrives another way, and for
# __pycache__.
#
# Then the shebang guard. Four scripts in this set used to start
# `#!/opt/hermes/.venv/bin/python3` — a path that exists in the agent image and not
# in this one, so `./audit_report.py` here died with "no such file or directory"
# naming an interpreter rather than the script. They now use /usr/bin/env, and this
# fails the build if one comes back so every staged script resolves python3 via
# PATH consistently across the agent and sandbox images.
#
# Then the executable bit, which `chmod -R u=rwX` does not set — X preserves an
# existing one rather than adding it, so a script committed 644 arrives here
# unrunnable. Five of the ten staged scripts were, `gitops_workspace.py` among
# them, and `./gitops_workspace.py` over ssh answered `Permission denied`. That
# is the same failure the shebang rewrite above was for, one step later: the
# design has these executed directly, so the mode has to say so. The agent image
# does exactly this to the same tree.
#
# Then ownership, which is root's, and a guard that fails the build if any of it
# is not. The model runs these files and so does the agent pod's code over ssh,
# so neither this staging copy nor the copies the entrypoint makes of it may be
# something uid 1000 can change. Most skill scripts and several shared ones
# append /opt/defaults/scripts to `sys.path` to find their siblings (audit_report,
# vcs and vcs_client among them); an agent-owned directory there would let the
# model supply any module the earlier entries miss. The copies under /opt/data are
# root-owned too, and under the operator each tree is also a read-only mount;
# deploy/sandbox/entrypoint.sh, step 1a, has why the mount is needed as well.
#
# Still not a trust boundary for the `hermes` principal, which must never
# execute anything under /opt/data: the model owns the rest of that volume. What
# `hermes` runs comes off PATH, out of root-owned /opt/credential-proxy/bin, and
# the scripts it forwards to are the separate copy under /opt/vcs/libexec below.
RUN find /opt/defaults -name '__pycache__' -type d -prune -exec rm -rf {} + && \
    find /opt/defaults -name 'test_*.py' -type f -delete && \
    find /opt/defaults -type d -name tests -prune -exec rm -rf {} + && \
    if grep -rl '^#!/opt/hermes/' /opt/defaults; then \
        echo "the files above name the agent image's venv interpreter, which does not exist here" >&2; \
        exit 1; \
    fi && \
    chown -R root:root /opt/defaults && \
    chmod -R u=rwX,go=rX /opt/defaults && \
    find /opt/defaults/scripts -type f -exec chmod 755 {} + && \
    find /opt/defaults/skills -path '*/scripts/*' -type f -exec chmod 755 {} + && \
    if find /opt/defaults \( ! -user root -o -perm /022 \) -print | grep .; then \
        echo "the paths above under /opt/defaults are not root-owned, or are group- or other-writable" >&2; \
        exit 1; \
    fi

# The trusted principal's own copy of the forwarded scripts. Root-owned.
#
# The pull-request and issue crons run in the agent pod, hold the forge
# credential, and do their forge work by sshing in as `hermes` and running a
# script here. The Cluster Agent reconcile and stall_watch do the same for their GKE
# reads (gke_cluster_reads.py, #3703). Two of the crons cross: forge.py for every forge verb
# (agents/platform/scripts/forge.py, `_forward`) and resolver.py for the issues
# sweep's `poll` (github-issue-resolver, `_forward_to_sandbox`). The copy under
# /opt/data is root-owned and, under the operator, a read-only mount, but it
# sits on the model's volume: uid 1000 owns that volume's mount point and the
# homes around each tree, and a run outside the operator's StatefulSet has no
# mount to stop it renaming a tree aside and putting its own in its place.
# Forwarding to that copy would stake the cron's credential on all of that
# holding, which is exactly the rule the block above states one caller short of
# keeping. So the forwarded path is this one instead, outside every volume the
# agent can write, as defence in depth. The model's own copy stays where its
# instructions say it is; nothing about what an agent runs changes here.
#
# The whole import closure is staged, not just the entry points:
# `sys.path[0]` is the script's own directory, so a module missing here would be
# found under /opt/data instead and the boundary would be gone with nothing to
# show for it.
#
# `-P` and a `PYTHONPATH` of this directory alone did not prove that, which an
# earlier version of this comment claimed they did. resolver.py, vcs_client.py,
# github_token_refresh.py and gke_cluster_reads.py each append /opt/defaults/scripts and
# /opt/data/scripts to `sys.path`, which is how a copy in the agent pod finds
# its siblings -- so a module loading after them could come from an agent-owned
# directory with an import-only check still passing. Two things answer that now.
# All four leave the appends off when the file they are running from is
# this copy, so the trusted process has no agent-writable directory on its path
# at all; and the guard below imports every entry point and then reads
# `__file__` off every module that got loaded, which is the check that was
# meant: where the code actually came from, at build time rather than at the
# first cron tick.
COPY agents/platform/scripts/forge.py \
     agents/platform/skills/github-issue-resolver/scripts/resolver.py \
     agents/platform/scripts/gitops_workspace.py \
     agents/platform/scripts/repo_ref.py \
     agents/platform/scripts/sandbox_exec.py \
     agents/platform/scripts/vcs_client.py \
     agents/platform/scripts/credential_proxy_client.py \
     agents/platform/scripts/command_policy.py \
     agents/platform/scripts/github_token_refresh.py \
     agents/platform/scripts/wif_credentials.py \
     agents/platform/scripts/untrusted_text.py \
     agents/platform/scripts/gke_cluster_reads.py \
     /opt/vcs/libexec/platform/
COPY deploy/sandbox/trusted-closure-guard.py /opt/vcs/libexec/trusted-closure-guard.py
RUN set -e; \
    chown -R root:root /opt/vcs/libexec/platform; \
    chmod 0755 /opt/vcs/libexec/platform; \
    find /opt/vcs/libexec/platform -type f -exec chmod 0755 {} +; \
    loose="$(find /opt/vcs/libexec/platform \( ! -user root -o -perm /go=w \) -print)"; \
    if [ -n "$loose" ]; then \
        echo "the trusted copy is writable by someone other than root:" >&2; \
        echo "$loose" >&2; \
        exit 1; \
    fi; \
    PYTHONPATH=/opt/vcs/libexec/platform PYTHONDONTWRITEBYTECODE=1 \
        python3 -P /opt/vcs/libexec/trusted-closure-guard.py; \
    rm -f /opt/vcs/libexec/trusted-closure-guard.py; \
    find /opt/vcs/libexec -name '__pycache__' -type d -prune -exec rm -rf {} +

# The same guard the agent image runs, for the same reason and with more at
# stake: a real gcloud or kubectl in this image is a credential path out of the
# sandbox that no network policy would see. /opt/credential-proxy/bin is not on
# the build PATH — profile.d puts it there at login — so `command -v` here can
# only be finding a native binary.
#
# `gh` and `git` are in the guard and have no shim. Neither spends a
# credential from here any more: the forge is reached through the
# version-control verbs, and a forwarded git would run in the broker's
# filesystem, not this one. The `git` the agent does get is /opt/vcs/bin's,
# which is not on the build PATH either, so a hit below still means a native
# binary arrived by some other route.
#
# The same RUN holds the dnsutils removal (see the apt layer at the top): the
# three programs, and the packages that came only with it.
RUN mkdir -p /opt/credential-proxy/bin && \
    ln -s /usr/local/bin/credential-proxy-exec /opt/credential-proxy/bin/gcloud && \
    test -x /usr/local/bin/kubectl && \
    test ! -e /opt/credential-proxy/bin/kubectl && \
    for binary in gcloud gh git; do \
        if command -v "${binary}" >/dev/null 2>&1; then \
            echo "unexpected credential-aware CLI in the sandbox image: ${binary}" >&2; \
            exit 1; \
        fi; \
    done && \
    for program in dig nslookup host; do \
        if command -v "${program}" >/dev/null 2>&1; then \
            echo "dnsutils was dropped from the sandbox image and is back: ${program}" >&2; \
            exit 1; \
        fi; \
    done && \
    for package in bind9-libs liblmdb0 libxml2 libxml2-16; do \
        if dpkg-query -W -f='${db:Status-Abbrev}' "${package}" 2>/dev/null | grep -q '^ii'; then \
            echo "a package brought ${package} back; it came only with dnsutils" >&2; \
            exit 1; \
        fi; \
    done

# Not 22: sshd runs on an unprivileged port so this image has the option of
# running as a non-root user later without the port being what blocks it.
EXPOSE 2222

ENTRYPOINT ["/usr/local/bin/sandbox-entrypoint"]
CMD ["/usr/sbin/sshd", "-D", "-e"]
