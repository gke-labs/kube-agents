# The GitHub token minter (minty, https://github.com/abcxyz/github-token-minter)
# compiled from its source. The build context is the repository root.
#
# Upstream publishes an image for each tag, with the binary it compiled on the
# day of the tag. That binary keeps the Go standard library of that day and the
# modules of upstream's go.mod (the v2.7.1 image has Go 1.24.13,
# golang.org/x/net v0.38.0 and google.golang.org/grpc v1.70.0), and a scanner
# reports their CVEs for /minty until upstream tags again. Compiled here, the
# binary has the Go of the builder image that the rest of the repository builds
# with, and the modules of the go.mod beside this file, which are upstream's
# or newer and which a person moves (the comment at the top of that go.mod).
#
# go.mod and go.sum in this directory are a module with no Go source. It
# requires upstream's module at the commit of the tag and names upstream's
# command as its tool, so the Go build list is this go.mod's and not
# upstream's: the source is upstream's, byte for byte, and the modules it links
# are the ones this go.mod selects. A build of the command from this module
# writes upstream's module, its version and its sum into the Go build
# information of the binary, where a build in a copy of the source with another
# go.mod writes `(devel)`, and a scanner would have no version of minty to
# compare an advisory with.
#
# The module version is a pseudo-version and not the tag: upstream's module
# path has no /v2, so Go refuses v2.7.1 as a version of it and names the commit
# of the tag by the time and the hash of the commit. MINTY_UPSTREAM_TAG and
# MINTY_UPSTREAM_COMMIT name that tag and commit for the version the binary
# reports. A move to another tag moves the four MINTY_ ARG values and the
# requirement in go.mod together; the steps above the RUN say which check holds
# which of them.
#
# tests/test_github_token_minter_from_source.py holds the shape of this file
# and its agreement with go.mod and go.sum, and tests/test_minty_cli_tag.py
# holds the tag the installer clones for the private key import equal to
# MINTY_UPSTREAM_TAG.
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

# go-licenses at the version hack/licenses/go.mod pins. A stage of its own, so
# the modules of the tool do not enter the module cache of minty-builder, which
# holds only what that stage checked.
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS licenses-tool
ENV GOTOOLCHAIN=local
COPY hack/licenses/go.mod hack/licenses/go.sum /licenses/
RUN go -C /licenses build -o /usr/local/bin/go-licenses github.com/google/go-licenses/v2

# $BUILDPLATFORM keeps the Go toolchain native on the build host; it
# cross-compiles to TARGETARCH.
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS minty-builder
# The official golang image sets this already; repeated so a substituted
# GOLANG_IMAGE cannot reintroduce GOTOOLCHAIN=auto, under which the build
# would download a toolchain the pin does not name.
ENV GOTOOLCHAIN=local
# Go changes neither go.mod nor go.sum, and refuses a module zip file or a
# go.mod file whose hash go.sum does not list. So go.sum, which is in the
# repository and under review, is the check on each file the build downloads:
# the zip file and the go.mod of upstream's module, and of each module it
# links.
ENV GOFLAGS=-mod=readonly
# The stage does not read the Go checksum database (sum.golang.org). Go reads
# it to write a line that go.sum does not have, which -mod=readonly forbids, so
# here it would check nothing, and without it the build does not depend on a
# second host that answers. The lines of go.sum were written with the database
# on (`go get`, `go mod tidy`). The files come from the Go module proxy, as
# they do for the other Go builder stages.
ENV GOSUMDB=off
ARG TARGETOS
ARG TARGETARCH
ARG MINTY_MODULE_VERSION=v0.0.25-0.20260408180611-dc0522c3787a
ARG MINTY_MODULE_SUM=h1:O2Of4XGRnQoufVbG8thTSU5K14z9DWc8ZlNswfp7elA=
ARG MINTY_UPSTREAM_TAG=v2.7.1
ARG MINTY_UPSTREAM_COMMIT=dc0522c3787af6088314673ff5894fcf75619c72
# The lowest Go that may build minty: the Go patch the repository's other
# from-source binaries have as their floor (deploy/sandbox/Dockerfile).
# GOLANG_VERSION names this patch by default, with the digest of its image, but
# a build can pass another tag, and a mirrored copy of a tag that names a minor
# stays at the patch it was copied at. The build fails on a binary from an
# older Go. Raise it when a later Go patch corrects a CVE that a scanner
# reports for minty.
ARG MINTY_MIN_GO_VERSION=1.27.5
WORKDIR /build
COPY deploy/github-token-minter/go.mod deploy/github-token-minter/go.sum ./
# The steps of the RUN, in order:
#
# 1. The build stops unless MINTY_MODULE_VERSION ends in the first twelve
#    characters of MINTY_UPSTREAM_COMMIT, which is how a pseudo-version names
#    its commit.
# 2. `go mod download` gets upstream's module at MINTY_MODULE_VERSION, and the
#    build stops unless the sum Go computed from the download is
#    MINTY_MODULE_SUM. Go also compares the download with the line of go.sum.
#    The sum covers the files of the zip file: the source, upstream's go.mod
#    and go.sum, LICENSE.
# 3. `go test` runs upstream's tests with the modules of this go.mod, for the
#    build host. The source is upstream's and the modules are not, so the tests
#    are the check that a module this go.mod moves has not changed what the
#    source does with it: a change to go.mod that breaks one fails the
#    image build. `go test` runs `go vet` too, which reports a call that a
#    newer module no longer accepts. The tests take under a minute.
# 4. `go list -deps` downloads the modules the command links for the target
#    platform under this go.mod, each checked against go.sum, and the build
#    stops unless the module of the command in that build list is upstream's at
#    MINTY_MODULE_VERSION: a go.mod that requires another version does not
#    build under the ARG values of this file.
# 5. `go build` compiles the command. GOPROXY=off: the module cache of this
#    stage holds what steps 2 to 4 checked, a file that is not there fails the
#    build, and nothing comes from the network.
# 6. The checks of the binary: its Go build information names upstream's module
#    with MINTY_MODULE_VERSION and MINTY_MODULE_SUM, each module it links is at
#    the version of the build list of step 4, and its Go is at or above the
#    floor.
#
# CGO_ENABLED=0, -trimpath, `-s -w` and the three -X values are those of
# upstream's release build (.goreleaser.docker.yaml at the tag). Name is the
# name upstream gives its server build. Version is the tag without its `v`;
# upstream's own image has the time of its build there. Commit is the commit of
# the tag, but the flag has no effect, here or upstream: the source gives that
# variable its value with a function call, which the linker does not replace.
# Upstream's binary reads the commit from the git data of its build; a module
# from the proxy has none, so `minty -version` prints HEAD for the commit, and
# the commit is in the module version of the Go build information. The RUN
# prints the Go version and the module list of the binary (`go version -m`)
# into the build log.
RUN MINTY_MODULE=github.com/abcxyz/github-token-minter && \
    if [ "${MINTY_MODULE_VERSION##*-}" != "$(printf '%.12s' "${MINTY_UPSTREAM_COMMIT}")" ]; then \
        echo "MINTY_MODULE_VERSION (${MINTY_MODULE_VERSION}) does not end in the first characters of MINTY_UPSTREAM_COMMIT (${MINTY_UPSTREAM_COMMIT})" >&2; \
        exit 1; \
    fi && \
    MODULE_SUM="$(go mod download -json "${MINTY_MODULE}@${MINTY_MODULE_VERSION}" | tee /dev/stderr | sed -n 's/^[[:space:]]*"Sum": "\([^"]*\)".*$/\1/p')" && \
    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${MINTY_MODULE_SUM}" ]; then \
        echo "the module ${MINTY_MODULE}@${MINTY_MODULE_VERSION} has the sum '${MODULE_SUM}', not MINTY_MODULE_SUM (${MINTY_MODULE_SUM})" >&2; \
        exit 1; \
    fi && \
    go test "${MINTY_MODULE}/..." && \
    export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}" && \
    go list -deps -f '{{with .Module}}{{.Path}} {{.Version}}{{end}}' "${MINTY_MODULE}/cmd/minty" | sort -u > /tmp/build-list && \
    if ! grep -q -x -F "${MINTY_MODULE} ${MINTY_MODULE_VERSION}" /tmp/build-list; then \
        echo "go.mod does not build ${MINTY_MODULE} at MINTY_MODULE_VERSION (${MINTY_MODULE_VERSION})" >&2; \
        exit 1; \
    fi && \
    mkdir -p /out && \
    GOPROXY=off go build -trimpath -ldflags="-s -w -X=${MINTY_MODULE}/pkg/version.Name=github-token-minter-server -X=${MINTY_MODULE}/pkg/version.Version=${MINTY_UPSTREAM_TAG#v} -X=${MINTY_MODULE}/pkg/version.Commit=${MINTY_UPSTREAM_COMMIT}" -o /out/minty "${MINTY_MODULE}/cmd/minty" && \
    test -f /out/minty && \
    go version -m /out/minty && \
    BUILT_MODULE="$(go version -m /out/minty | awk '$1 == "mod" { print $2 "@" $3 " " $4 }')" && \
    if [ "${BUILT_MODULE}" != "${MINTY_MODULE}@${MINTY_MODULE_VERSION} ${MINTY_MODULE_SUM}" ]; then \
        echo "the Go build information of minty names its module '${BUILT_MODULE}', not ${MINTY_MODULE}@${MINTY_MODULE_VERSION} ${MINTY_MODULE_SUM}" >&2; \
        exit 1; \
    fi && \
    go version -m /out/minty | awk '$1 == "mod" || $1 == "dep" { print $2 " " $3 }' | sort -u > /tmp/built-list && \
    if ! cmp -s /tmp/build-list /tmp/built-list; then \
        echo "the modules in the Go build information of minty are not the build list of go.mod" >&2; \
        diff /tmp/build-list /tmp/built-list >&2; \
        exit 1; \
    fi && \
    BUILT_GO="$(go version /out/minty | sed -n 's/^.*: go\([0-9][0-9.]*\)$/\1/p')" && \
    if [ -z "${BUILT_GO}" ] || [ "$(printf '%s\n%s\n' "${MINTY_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)" != "${MINTY_MIN_GO_VERSION}" ]; then \
        echo "minty was built with Go '${BUILT_GO}', below the floor ${MINTY_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \
        exit 1; \
    fi

# The license of each Go module in the binary, minty's own among them, with the
# other license and notice files beside it, Go's own, and this repository's
# LICENSE, for the image to ship (hack/licenses/notices.sh). The module set is
# the build list of go.mod, so the notices are those of the modules the binary
# links and not of upstream's go.mod. The build fails if a license is not on
# hack/licenses/allowed-licenses.txt. GOPROXY=off, as for the compile.
COPY --from=licenses-tool /usr/local/bin/go-licenses /usr/local/bin/go-licenses
COPY hack/licenses/notices.sh hack/licenses/allowed-licenses.txt /licenses/
COPY LICENSE /licenses/LICENSE
RUN GOPROXY=off GOARCH="${TARGETARCH:-amd64}" \
    GO_LICENSES_BIN=/usr/local/bin/go-licenses LICENSE_FILE=/licenses/LICENSE \
    /licenses/notices.sh save . /out/licenses github.com/abcxyz/github-token-minter/cmd/minty && \
    test -f /out/licenses/third_party/github.com/abcxyz/github-token-minter/LICENSE

FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}

WORKDIR /
COPY --from=minty-builder /out/minty /minty
COPY --from=minty-builder /out/licenses/ /usr/share/licenses/kube-agents/

# The user of the base image. Upstream's image names no user and so runs as
# root; the chart and the kustomize manifest set their own non-root user.
USER 65532:65532

# The two values upstream's image sets. The chart and the kustomize manifest
# set both themselves.
ENV CONFIGS_DIR=/configs
ENV PORT=8080

ENTRYPOINT ["/minty"]
CMD ["server", "run"]
