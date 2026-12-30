# check=skip=InvalidDefaultArgInFrom
#
# LAYER BUDGET. Docker's overlay2 driver refuses to mount a stack deeper than
# 128 layers ("max depth exceeded"). The deepest chain that ships --
# agent-base -> platform -- is measured against that ceiling by
# scripts/check_image_layers.py, which CI runs on every pull request. That
# docstring owns the rest of the rationale, including why the gate follows
# whichever shipping chain is deepest; do not restate it here.
#
# entrypoint-gate-test is two instructions deeper still, but it is a build-time
# assertion that buildx alone ever produces and no daemon ever mounts, so the
# gate deliberately does not follow it.
#
# The ceiling is a property of the classic Docker daemon, not of images: buildx
# has no such limit, so a build that is over budget passes `docker-build.yml`
# and the GHCR publish and then fails only in Cloud Build, on main, after merge.
# It has done exactly that twice -- build f9f1747c (2026-08-07, mitigated by
# consolidating COPYs) and again on 2026-08-12 at 132 layers, which broke six
# consecutive publishes to Artifact Registry (#658). The checker exists so the
# third time is a red pull request instead.
#
# What this means when editing: every RUN and COPY below is a layer, and the
# budget is shared by both stages of that chain. Adding one is fine;
# adding a block of them is what to avoid. Where files share a destination they
# travel in one COPY, and appliers are staged into a directory rather than
# copied in one at a time -- that is why those instructions look the way they
# do. Run the checker rather than counting by hand:
#
#     python3 scripts/check_image_layers.py
#
# Comments below that put the chain at the ceiling, or a layer or three under
# the budget, date from when the Hermes base added its own layers to it. agent-base now
# copies the Hermes files in as one layer, so the chain has more room than
# those comments say; the checker's output is the present figure.
#
# Every base image is a build arg so this can be rebuilt behind a firewall,
# where the public registries are unreachable and the bases have been copied
# into an approved one. Each takes a full reference rather than a shared
# registry prefix: `make mirror-images` writes a flat layout that keeps the
# trailing name only, so gcr.io/distroless/static lands as <prefix>/distroless
# -static and no amount of prefix-splicing reproduces the original path.
#
# HERMES_AGENT_TAG has no default — the image-build workflows read the one pin
# from tags.env, and the root Makefile `include`s it — so a direct docker build has
# to pass it too, or the hermes-upstream stage resolves to a reference with an empty
# tag:
#
#   docker build -f deploy/docker/Dockerfile --target platform \
#     --build-arg HERMES_AGENT_TAG="$(sed -n 's/^HERMES_AGENT_TAG=//p' tags.env)" \
#     --build-arg HERMES_AGENT_IMAGE=registry.example.com/mirror/hermes-agent \
#     --build-arg ENVOY_IMAGE=registry.example.com/mirror/envoy \
#     --build-arg GOLANG_IMAGE=registry.example.com/mirror/golang \
#     --build-arg DEBIAN_SNAPSHOT_URL=https://registry.example.com/debian-snapshot .
#
# The defaults are the upstream references, so an ordinary build is unchanged.
ARG HERMES_AGENT_TAG
ARG HERMES_AGENT_IMAGE=nousresearch/hermes-agent
ARG ENVOY_VERSION=v1.39.6@sha256:1fde8efee875e4e4f6a39a90fe49d9338e1caacce5762034ef9fb4bbb9ad6aed
ARG ENVOY_IMAGE=envoyproxy/envoy
ARG GH_VERSION=2.108.0
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
# The credential-proxy image's base: Ubuntu 26.04 LTS pinned by digest in
# images.json, not the Hermes image. See the proxy-tools stage.
ARG UBUNTU_IMAGE=ubuntu
ARG UBUNTU_VERSION=resolute@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
# Declared here as well as in the `platform` stage that consumes it, so the
# credential-proxy build -- which shares deploy/docker/cloudbuild.yaml and is
# therefore handed the same --build-arg -- does not warn about an argument no
# stage declares. The value and what it is for are documented where the ENV is
# set, at the end of the `platform` stage.
ARG KUBE_AGENTS_VERSION=dev
# The day of the Debian archive that hermes-cleaned upgrades the Hermes base
# to, as snapshot.debian.org names it. A date, not "today", for two reasons: the
# same Dockerfile gives the same packages in the base layer on every build, and
# moving the date is the one edit that takes newer security fixes there, so a
# cached build cannot hold an old upgrade without the file saying so. That is
# a claim about the base layer only: the `apt-get install` steps in the later
# stages read the live archive (proxy-tools upgrades from it, and names the
# date so that its layer is built again when the date moves). Move the date
# forward to pick up a fix; the stage's own comment says what to check when
# you do. The form is fixed (YYYYMMDDTHHMMSSZ), and both Hermes stages that
# read it fail the build on any other: hermes-pruned also reads it as the time
# it gives every file the upgrade wrote.
ARG DEBIAN_SNAPSHOT=20261217T120000Z
# Where that day is read from: the root that holds the `debian` and
# `debian-security` archives by day, over https with the CA bundle the Hermes
# image ships. A build that cannot reach snapshot.debian.org passes a mirror
# of it, as it does for the base images.
ARG DEBIAN_SNAPSHOT_URL=https://snapshot.debian.org/archive
FROM ${ENVOY_IMAGE}:${ENVOY_VERSION} AS envoy-bin

# Every binary in the final image must match the architecture the image ships
# as, and nothing in this Dockerfile can pin that: the runtime base
# (nousresearch/hermes-agent) and envoy are multi-arch indexes, so the image
# follows whatever platform the build resolves to. Deployment targets are
# always linux/amd64 GKE nodes, which is why every build invocation in this
# repository passes --platform=linux/amd64 (Makefile, cloudbuild.yaml,
# dev_rebuild_agent.sh, and the docker-build / docker-publish-ghcr workflows).
# A build that omits it produces a host-arch image: internally consistent, but
# it will CrashLoopBackOff on "exec format error" if pushed to a cluster from
# an arm64 machine (#560).
#
# $BUILDPLATFORM keeps the Go toolchain running natively on the build host; it
# cross-compiles to TARGETARCH, the architecture of the image being produced.
# The :-amd64 fallback only fires on builders that don't populate TARGETARCH.
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS watcher-builder
# The official golang image sets this already; repeated so a substituted
# GOLANG_IMAGE cannot reintroduce GOTOOLCHAIN=auto, under which a
# k8s-operator/go.mod newer than GOLANG_VERSION would download a toolchain the
# pin does not name instead of failing. Same reason as k8s-operator/Dockerfile
# (#1138).
ENV GOTOOLCHAIN=local
ARG TARGETOS
ARG TARGETARCH
# go-fetch-retry runs a module fetch again on a transient Go module service
# error (hack/go_fetch_retry.sh); verification is unchanged. The workflow's
# step retry does not help here: a failed RUN keeps no module, so the retry
# starts the download again from nothing and can meet the same outage (#9952).
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry
# go-licenses and identify_license at the versions hack/licenses/go.mod pins,
# ahead of the sources so the layer caches.
COPY hack/licenses/go.mod hack/licenses/go.sum /licenses/
RUN go-fetch-retry go -C /licenses build -o /usr/local/bin/go-licenses github.com/google/go-licenses/v2 && \
    go-fetch-retry go -C /licenses build -o /usr/local/bin/identify_license github.com/google/licenseclassifier/v2/tools/identify_license
WORKDIR /workspace/k8s-operator
# The modules, ahead of the sources: the layer caches across source edits, and
# the fetch is the last step here that reaches the network. GOPROXY=off after it
# makes a module the download missed fail the build, not fetch with no retry.
COPY k8s-operator/go.mod k8s-operator/go.sum ./
RUN go-fetch-retry go mod download
ENV GOPROXY=off
COPY k8s-operator/ /workspace/k8s-operator/
# Two binaries, one stage and one RUN: both are peer processes that
# start-services.sh launches inside the credential-proxy sidecar, both come out
# of the k8s-operator module already copied above, and a second RUN would buy a
# layer for nothing. The stage keeps the watcher's name because the file names
# stages after what they produce and no single name covers two of them.
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} \
    go build -ldflags="-w -s" -o /workspace/k8s-event-watcher ./cmd/k8s-event-watcher/ && \
    CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} \
    go build -ldflags="-w -s" -o /workspace/drift-detector ./cmd/drift-detector/
# The binaries' third-party license notices, Go's own and this repository's
# LICENSE (hack/licenses/notices.sh); the build fails on a dependency whose
# license is not on hack/licenses/allowed-licenses.txt.
COPY hack/licenses/notices.sh hack/licenses/allowed-licenses.txt /licenses/
COPY LICENSE /licenses/LICENSE
RUN GOARCH=${TARGETARCH:-amd64} GO_LICENSES_BIN=/usr/local/bin/go-licenses LICENSE_FILE=/licenses/LICENSE \
    /licenses/notices.sh save . /workspace/licenses ./cmd/k8s-event-watcher ./cmd/drift-detector

# The a2a CLI — the topics reader/writer for the A2A bus. Same pattern as
# the event watcher above. The binary ships at /usr/local/bin and is inert
# until something invokes it; the thing that invokes it — the a2a-topics
# skill — ships as its own template (see the /opt/a2a-template COPY below and
# docker-entrypoint.sh step 2.6a-bis).
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS a2a-builder
# Repeated for the same reason as watcher-builder above: a substituted
# GOLANG_IMAGE must not reintroduce GOTOOLCHAIN=auto (#1138).
ENV GOTOOLCHAIN=local
ARG TARGETOS
ARG TARGETARCH
# The same module fetch retry as watcher-builder above, for the same reason.
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry
# go-licenses at the version hack/licenses/go.mod pins, ahead of the sources
# so its layer caches.
COPY hack/licenses/go.mod hack/licenses/go.sum /licenses/
RUN go-fetch-retry go -C /licenses build -o /usr/local/bin/go-licenses github.com/google/go-licenses/v2
WORKDIR /workspace/a2a
# The modules ahead of the sources, then GOPROXY=off, as in watcher-builder.
COPY a2a/go.mod a2a/go.sum ./
RUN go-fetch-retry go mod download
ENV GOPROXY=off
COPY a2a/ /workspace/a2a/
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} \
    go build -ldflags="-w -s" -o /workspace/bin/a2a ./cmd/a2a/ && \
    CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH:-amd64} \
    go build -ldflags="-w -s" -o /workspace/bin/curator ./cmd/curator/
# The binaries' third-party license notices, Go's own and this repository's
# LICENSE (hack/licenses/notices.sh); the build fails on a dependency whose
# license is not on hack/licenses/allowed-licenses.txt. Two sets: the agent
# image ships both binaries, and credential-proxy ships a2a alone, so its set
# names a2a alone and holds no module that only curator links.
COPY hack/licenses/notices.sh hack/licenses/allowed-licenses.txt /licenses/
COPY LICENSE /licenses/LICENSE
RUN GOARCH=${TARGETARCH:-amd64} GO_LICENSES_BIN=/usr/local/bin/go-licenses LICENSE_FILE=/licenses/LICENSE \
    /licenses/notices.sh save . /workspace/licenses ./cmd/a2a ./cmd/curator && \
    GOARCH=${TARGETARCH:-amd64} GO_LICENSES_BIN=/usr/local/bin/go-licenses LICENSE_FILE=/licenses/LICENSE \
    /licenses/notices.sh save . /workspace/licenses-a2a ./cmd/a2a

# Compile the gh CLI from its pinned Go module for credential-proxy and collect
# its transitive Go module license notices and reciprocal (MPL-2.0) module
# source archives in one stage. Mirrors the wrapper-module `go get` floor
# pattern in deploy/sandbox/Dockerfile (helm-builder, leeway-builder,
# tofu-builder): verifies github.com/cli/cli/v2@v${GH_VERSION} against
# GH_MODULE_SUM and its proxy go.mod with GOSUMDB=off, then builds inside a
# temporary wrapper module with floor-guarded `go get` bumps verified via
# sum.golang.org (currently github.com/go-openapi/swag/yamlutils@v0.30.1 for
# CVE-2026-85280). Building via the wrapper module records the pinned module
# and its h1: sum in `go version -m` instead of (devel), and running
# hack/licenses/go_tool_notices.sh against that wrapper module with GOPROXY=off
# covers the exact linked dependency versions (including any bumped module).
FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS gh-builder
ENV GOTOOLCHAIN=local
ARG TARGETOS
ARG TARGETARCH
ARG GH_VERSION
ARG GH_MODULE_SUM=h1:/ED1Ho3Yoc5dLgV23Me8G4KSsFOhIp0wovLgR7GyAng=
ARG GH_MIN_GO_VERSION=1.27.5
COPY --chmod=0755 hack/go_fetch_retry.sh /usr/local/bin/go-fetch-retry
COPY --from=watcher-builder /usr/local/bin/go-licenses /usr/local/bin/identify_license /usr/local/bin/
RUN --mount=type=bind,source=hack/licenses,target=/mnt \
    set -eu; \
    GH_MODULE=github.com/cli/cli/v2; \
    export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}"; \
    MODULE_SUM="$(GOSUMDB=off go-fetch-retry go mod download -json "${GH_MODULE}@v${GH_VERSION}" | tee /dev/stderr | sed -n 's/^[[:space:]]*"Sum": "\([^"]*\)".*$/\1/p')"; \
    if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${GH_MODULE_SUM}" ]; then \
      echo "the module ${GH_MODULE}@v${GH_VERSION} has sum '${MODULE_SUM}', not GH_MODULE_SUM (${GH_MODULE_SUM})" >&2; \
      exit 1; \
    fi; \
    MODULE_CACHE="$(go env GOMODCACHE)"; \
    if ! cmp -s "${MODULE_CACHE}/cache/download/${GH_MODULE}/@v/v${GH_VERSION}.mod" "${MODULE_CACHE}/${GH_MODULE}@v${GH_VERSION}/go.mod"; then \
      echo "the proxy go.mod for ${GH_MODULE}@v${GH_VERSION} does not match the checked module zip" >&2; \
      exit 1; \
    fi; \
    mkdir -p /tmp/gh-build /out; \
    (cd /tmp/gh-build && \
      go mod init build && \
      awk '/^replace \(/,/^\)/ { print; next } /^replace / { print }' "${MODULE_CACHE}/${GH_MODULE}@v${GH_VERSION}/go.mod" >> go.mod && \
      go-fetch-retry go get "${GH_MODULE}/cmd/gh@v${GH_VERSION}" && \
      for req in github.com/go-openapi/swag/yamlutils@v0.30.1; do \
        pkg="${req%@*}"; floor="${req#*@}"; \
        cur="$(go list -m -f '{{.Version}}' "${pkg}" 2>/dev/null || true)"; \
        if [ -z "${cur}" ] || [ "${cur#${floor}-}" != "${cur}" ] || [ "$(printf '%s\n%s\n' "${floor#v}" "${cur#v}" | sort -V | head -n1)" != "${floor#v}" ]; then \
          go-fetch-retry go get "${req}" || exit 1; \
        fi; \
      done && \
      go build -trimpath -ldflags="-s -w -X github.com/cli/cli/v2/internal/build.Version=${GH_VERSION}" -o /out/gh "${GH_MODULE}/cmd/gh"); \
    go version -m /out/gh; \
    BUILT_MODULE="$(go version -m /out/gh | awk '$1 == "mod" { print $2 "@" $3 " " $4 }')"; \
    if [ "${BUILT_MODULE}" != "${GH_MODULE}@v${GH_VERSION} ${GH_MODULE_SUM}" ]; then \
      echo "the Go build information of gh names its module '${BUILT_MODULE}', not ${GH_MODULE}@v${GH_VERSION} ${GH_MODULE_SUM}" >&2; \
      exit 1; \
    fi; \
    BUILT_GO="$(go version /out/gh | sed -n 's/^.*: go\([0-9][0-9.]*\)$/\1/p')"; \
    if [ -z "${BUILT_GO}" ] || [ "$(printf '%s\n%s\n' "${GH_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)" != "${GH_MIN_GO_VERSION}" ]; then \
      echo "gh was built with Go '${BUILT_GO}', below the floor ${GH_MIN_GO_VERSION}: use a GOLANG_IMAGE and GOLANG_VERSION at or above it" >&2; \
      exit 1; \
    fi; \
    GOPROXY=off GOSUMDB=off GO_LICENSES_BIN=/usr/local/bin/go-licenses \
      IDENTIFY_LICENSE_BIN=/usr/local/bin/identify_license \
      /mnt/go_tool_notices.sh save /tmp/gh-build /out/licenses /out/src gh "${GH_MODULE}" "${GH_MODULE}/cmd/gh"; \
    rm -rf /tmp/gh-build; \
    test -x /out/gh && test -s /out/licenses/README && test -s /out/licenses/third_party/go/LICENSE && test -s /out/src/README

# The Hermes image as published. Nothing ships FROM it: agent-base copies its
# files instead, because the copy leaves things out: three packages for their
# licences, GSAP, python-telegram-bot and pillow-heif (below), the Playwright Chromium,
# root's npm and uv caches and the node_modules trees only Hermes' build used
# (the hermes-cleaned comment says which), and it reads a tree that
# hermes-cleaned has upgraded and stripped of what these images do not run. Hermes' dashboard workspace installs GSAP
# (/opt/hermes/node_modules/gsap), which is under Webflow's "no charge" licence
# rather than an open-source one. Hermes' built dashboard does not contain it
# and nothing imports it at run time, but an `rm` in a later layer of a shipped
# image would leave the bytes in the base layers of every image pushed. So
# hermes-pruned, a stage nothing ships, holds a copy of the tree without the
# package, and agent-base copies that: no layer of a pushed image ever holds
# it. That is a claim about the images; a registry build cache written with
# mode=max keeps the upstream stage's layers, the package included.
#
# python-telegram-bot is the second. Hermes' venv installs it for the Telegram
# platform adapter, under LGPL-3.0-only. It sits in three places: the venv's
# site-packages (the `telegram` package and its dist-info), the same files
# hard-linked in uv's cache under /root/.cache/uv/archive-v0, and that cache's
# pointer directory for the wheel. No install here configures Telegram. The
# gateway and the tools reach the package in two places, that adapter and the
# send path, each behind an ImportError guard; `hermes doctor` probes for it
# behind a guard of its own, and one script under evals/ imports it unguarded
# and is not run here. So the copy leaves all three out. The copy now leaves
# out the whole of /root/.cache as well, which takes the two cache places with
# it; their own exclusions stay as a second guard, for a build that keeps the
# cache again.
#
# pillow-heif is the third. Hermes' venv installs it to decode HEIC and HEIF
# images, and its wheel carries the decoders with it: libx265 under
# GPL-2.0-or-later, libheif and libde265 under LGPL-3.0-or-later, in
# site-packages/pillow_heif.libs. Hermes imports the package in two places,
# tools/vision_tools_image_prep.py and agent/image_routing.py, each behind a
# guard, and nothing else in the venv imports it; Pillow reads AVIF on its own.
# So the copy leaves out the package (the pillow_heif directory and the
# _pillow_heif extension module beside it), its libraries and its dist-info,
# and an image in one of those two formats is no longer converted:
# vision_analyze returns Hermes' "no HEIF decoder is available" message, and an
# attachment goes to the model without the image. Unlike python-telegram-bot it is a core
# requirement of hermes-agent and not an extra, so agent-base's install would
# resolve it again; python-excluded-packages.txt says how that is stopped. It
# has no entry in Hermes' lazy-install table.
FROM ${HERMES_AGENT_IMAGE}:${HERMES_AGENT_TAG} AS hermes-upstream

# The copy is made with tar from a read-only mount of the upstream tree into
# /out, not by deleting from the tree in place, for two reasons. `COPY
# --exclude` would do it in one line, but Cloud Build's Docker (20.10) rejects
# the flag. And a RUN changes its own root: the delete moves node_modules'
# time, and BuildKit's resolv.conf and hosts mounts move /etc's, to the time of
# the build. The copied layer, the largest in the image, would then differ on
# every uncached build, so each release would push it again and each node pull it
# again. Under /out every entry Hermes' build wrote keeps the time that build
# gave it. hermes-cleaned (below) is a RUN, so every file it wrote carries the
# time of this build; the copy sets each of those to the day DEBIAN_SNAPSHOT
# names instead. The layer then changes only when the Hermes pin, that day,
# the cleaning step, the uv, Node or npm pin, or python-security-overrides.txt
# does.
# The Python upgrade does not read the day's newest release of anything: the
# build fails if the install moves a package that has no line in that file.
# npm's own self-update is the one input that is pinned by version only.
#
# The exclusion names the package, not the one path it sits at today: npm
# decides where a workspace's dependency lands, so a Hermes bump can move it
# under another node_modules. The checks are wider than the exclusion on
# purpose, so that what it misses fails the build: any package whose name
# starts with gsap or sits in the @gsap scope, and GSAP's own globals in the
# JavaScript Hermes has already built, which is where the library would land
# if the dashboard began to use it. For python-telegram-bot the exclusions name
# each of its three places, with `*` held to one path component so that
# archive-v0/*/telegram cannot reach a `telegram` directory nested inside some
# other cached package. Its check is wider too: any entry named for the
# distribution, and the package's own telegram/ext/_application.py wherever a
# copy lands. For pillow-heif the exclusions name its four places in
# site-packages, and the check is any entry with the package's name in its own
# or named for one of the three libraries, anywhere in the tree, so a second
# copy of a library that another wheel or a Debian package brings fails the
# build too.
# File capabilities are the only extended
# attribute carried; the pinned image has none, and copying every attribute
# would also try to copy a builder's SELinux labels. The mount is on /mnt and
# the last `touch` sets /etc's time to the same day so that this stage's own
# layer, which a mode=max build cache stores, is the same on every build too
# (Docker 20.10 moves /etc's time once more after the step, so there it is
# not). hermes-cleaned's own layer is not: it holds the upgrade as the build
# wrote it, and a mode=max cache stores a new copy of it per uncached build.
#
# hermes-cleaned comes first and is what the copy reads. The Hermes image is
# built on a Debian point release that is months old when it is pinned (13.4
# for v2026.9.14), so the stage upgrades every Debian package to the archive
# of DEBIAN_SNAPSHOT. It does that here, not in agent-base, because agent-base
# copies this tree in as its one base layer: a file an upgrade replaces in a
# later layer stays in the layer under it, and here the old file is never in a
# pushed image. The credential-proxy image is not built on this tree: it is
# built on the Ubuntu base, and its proxy-tools stage upgrades its own Ubuntu
# packages from the live archive. The archive is the pinned snapshot only for
# this RUN; the
# image keeps Hermes' own sources, so agent-base's later installs read the live
# archive as before. Nothing is held and nothing is kept back: the two tests
# after the upgrade fail the build if either changes. The second one simulates
# a dist-upgrade, because `upgrade` installs no new package and so reports
# nothing for an update it left out for needing one. The Python check is the
# one thing an upgrade here can break without a later step seeing it at once:
# the venv's interpreter is Debian's, and Hermes points it at its own SQLite
# through ld.so.conf.d. When moving DEBIAN_SNAPSHOT, read the list of upgraded
# packages in the build log. The logs and caches the upgrade writes are
# removed so that they do not reach the copy.
#
# The same RUN first purges what Hermes installs and nothing here runs, from
# dpkg's own state and before the archive is read, so the upgrade fetches
# nothing for a package that is about to go and the two tests cover only what
# ships. ffmpeg is
# for voice: text-to-speech delivery, transcription of an inbound voice note,
# and the Discord, Telegram, Signal, WhatsApp, Matrix, Feishu and QQ adapters.
# Every profile disables the tts toolset, no install configures those
# adapters, and each caller looks for the binary first and goes without it.
# The compiler set (gcc, g++, make, cmake, the Python, libffi and libolm
# headers) is there to build a wheel that has no binary for the platform.
# Every wheel this file installs has one, and the purge is before those
# installs, so a package that starts to need a compiler fails the build here
# instead of at run time; at run time Hermes installs nothing, since the image
# sets HERMES_DISABLE_LAZY_INSTALLS and the operator pins
# security.allow_lazy_installs to false, and the model's shell is the sandbox
# image, not this one. The purge takes their dependencies with it, the kernel
# headers (linux-libc-dev) among them, which carry most of the image's known
# vulnerabilities and are read only by a compiler. libolm3 stays, marked
# manual, because the venv's python-olm loads it.
#
# The second purge is the browser. Hermes' image runs `playwright install
# --with-deps chromium --only-shell`: a headless Chromium under
# /opt/hermes/.playwright, the fonts, X11, Mesa and NSS packages it loads, and
# the Playwright package itself in root's npx cache. Every profile disables
# the browser toolset. The image has never held the driver either: Hermes
# starts a browser through the agent-browser or browser-use CLI and fetches
# that at run time. So the packages go here and the copy below leaves the
# browser and that npx cache out. Without a Chromium on disk, Hermes'
# check_browser_requirements is false and the browser tools are not offered
# to the model, so a profile that enables the toolset gets no browser tools,
# not a failing one; an install that wants a browser builds an image with one.
# PLAYWRIGHT_BROWSERS_PATH stays set in agent-base because that stage's check
# holds its environment to Hermes'. docker-cli goes with the same purge: it is
# for Hermes' Docker terminal backend, the operator pins the backend to the
# ssh sandbox, and the pod has no Docker socket. The loops fail the build if
# a named package survives, if one of the programs is still on PATH however it
# was installed (a later Hermes may ship one outside dpkg), or if the purge
# takes a package the image needs, and the ldd pass fails it if a library the
# venv, node or uv loads went with them. The last RUN of `platform` looks for
# the programs and the browser directory again, since a later `apt-get install`
# in that stage could bring one back.
#
# The first purge also takes python3-venv. That package brings the standard
# library's ensurepip and, under /usr/share/python-wheels, the pip and
# setuptools wheels that `python3 -m venv` copies into a new environment
# (python3-pip-whl and python3-setuptools-whl). A scanner reports the pip in
# that wheel, and Debian has no fixed package for trixie: its tracker marks the
# finding a minor issue. Nothing here runs it: uv made Hermes'
# venv and does every install of the agent image's stages, no environment has a pip, and
# nothing in the image calls `python3 -m venv` or ensurepip. uv and uvx make an
# environment without either. After the purge `python3 -m venv` stops with
# Debian's "ensurepip is not available" message, and `--without-pip` still
# makes one. The checks fail the build if one of the three packages survives or
# a pip or setuptools wheel is left under /usr, and the last RUN of `platform`
# looks again.
#
# Last, four bumps for fixes that Hermes' pins do not have yet. uv is a tool
# the image keeps (the build below uses it, and a configured MCP server may
# start through uvx). npm is build-only: the mcp-remote-builder stage builds
# mcp-remote with it, and hermes-pruned leaves npm, npx and corepack out of the
# copy agent-base starts from, so no shipped layer holds them and a configured
# MCP server cannot start through npx. Each still moves to a pinned release for
# the build: uv from its release archive, checked against the digest below, and
# npm to a pinned 11.x release, which Hermes' package.json allows. Each pin is a
# floor: a Hermes that already ships that release or a newer one keeps its own.
#
# Node is the runtime the image keeps: mcp-remote runs under it (the `command:`
# of the mcp_servers entries), and so would Hermes' TUI bundle. Hermes' image
# holds one file of it, /usr/local/bin/node, copied from the official Node
# image (26.5.1 for v2026.9.14), with npm's tree beside it and no headers. So
# the bump replaces that one file with the `bin/node` of the official release
# archive for the platform, checked against the digest below, which is the
# archive's line in the release's SHASUMS256.txt, and puts the archive's
# LICENSE at /usr/share/licenses/node/LICENSE, since the binary is no longer
# the one Hermes distributes. The floor is compared in three ways, not two: a
# Hermes whose Node has a version the comparison cannot read (a pre-release
# such as 27.0.0-alpha.0.2.0) fails the build with its own message, where
# counting it as older would replace it with the older pin. It is done here for the same
# reason as the Debian upgrade: a file replaced in a later layer stays in the
# layer under it, and here the old binary is never in a pushed image. It comes
# before the npm bump, so that npm and the mcp-remote build run under the Node
# that ships. A release of the same major keeps the module ABI
# (process.versions.modules), and nothing that ships loads a native addon in
# any case: the `.node` files of the Hermes image are all under the
# node_modules trees the copy leaves out. Nothing bumps this pin or uv's:
# Dependabot has no view of an ARG, so each moves only when someone edits it,
# and tests/test_agent_image_node_pin.py holds Node's at or above the release
# that fixed the last finding. When the Hermes pin ships that release or a
# newer one, four things go together: the NODE_VERSION, NODE_SHA256_AMD64 and
# NODE_SHA256_ARM64 ARGs, the block of the RUN from `node_floor=0` to the
# `node -e` line, tests/test_agent_image_node_pin.py, and the sentences on
# Node in the site's docker-images.md and third-party-software.md.
#
# npm and Node write a cache of compiled modules to /tmp/node-compile-cache.
# Hermes' image has one from its own build, and the npm runs of this RUN would
# write a second, keyed to the new Node. Nothing at run time reads either, so
# the RUN turns the cache off for its own npm runs and removes the directory
# at its end, where a check holds it absent from the tree the copy reads.
#
# The Python packages are the ones in python-security-overrides.txt; that file
# says how it is read and which of them Hermes pins, and
# patches/apply_python_overrides.py holds the rules, each with its tests. A line
# raises a package Hermes' venv holds, or names a dependency that a raised
# package adds: a line Hermes
# has reached or passed fails the build, so a Hermes bump cannot be moved back
# to an older package by a line nobody dropped. Versions are compared as Python
# versions, not as text. The install may move the file's packages and no other;
# a dependency it would pull forward needs a line of its own, and so does one
# it would add. The build installs no line by name for a package the venv does
# not hold, and fails if no raised package brought it. No line at all installs
# nothing.
#
# Hermes sets a release-age filter for uv (`exclude-newer` in its
# pyproject.toml), and uv obeys it in this build. `overrides unfiltered` takes
# the file's packages, and only those, out of the filter: a line is an exact
# version that a pull request names and a review reads, and the filter would
# refuse a fix that is a few days old. The age gate that stays on a line is
# Dependabot's cooldown; a line a person raises has none. The packages that
# the agent-base install resolves on its own (ddgs, kubernetes and the others
# it names) stay filtered.
#
# Hermes also compares what is installed with exact pins in its own source:
# tools/lazy_deps.py decides from them whether a feature such as
# platform.slack or provider.vertex is installed, and two Google helpers hold
# the same kind of list. Lazy installs are off in these images, so a raised
# package would make ensure() raise FeatureUnavailable, and the Google Chat
# sign-in helper stop, for a package that is there. The step rewrites those
# pins to the file's versions, so each gate still asks for one exact version,
# and fails on a pin of a raised package anywhere else in Hermes' Python. The
# imports after it are every module the raised packages install, read from
# their metadata, and Hermes' own entry modules, so a bump that breaks one
# fails here. The opentelemetry modules are named there too: the packages share
# one namespace with no code of its own, so the import of the top-level name
# loads nothing, and Hermes and its plugin load these modules only when they
# export. agent-base runs the last checks on the finished environment,
# after its own install.
#
# The copy then leaves out what only Hermes' build used: uv's cache under
# /root/.cache, and the node_modules trees. The dashboard (web_dist) and the
# TUI (ui-tui/dist/entry.js, one bundle that imports only Node's own modules)
# are already built, so the workspace's node_modules, web's and ui-tui's are
# build inputs; the Photon sidecar's belongs to an iMessage adapter no install
# configures. The checks after the copy fail the build if a node_modules
# directory survives under /opt/hermes or /root, or if either built file is
# missing. mcp-remote's own tree is built in mcp-remote-builder and copied into
# agent-base. agent-base's installs write no cache back (uv runs with
# --no-cache), and the last RUN of `platform` fails the build if /root/.cache or
# /root/.npm is there again.
#
# The copy leaves out two more kinds of file. Nothing in the image reads them,
# and a scanner of the image reports them.
#
# The first is Hermes' lockfiles and its project file. A scanner reports the
# versions a lockfile pins, and those are not the versions installed: the venv
# is upgraded above, and the node_modules trees that the three
# package-lock.json files describe are left out. Only npm reads an npm
# lockfile, and no shipped layer has npm. Hermes reads uv.lock and
# pyproject.toml in its self-update and install-repair paths; `hermes update`
# refuses to run in a container, and each of the others treats a missing
# pyproject.toml as an install that has no source tree. `hermes --version`
# takes the version from hermes_cli, and the editable install's metadata is in
# the venv. One value changes: `code_version` in gateway_state.json is null,
# beside a `code_sha` that stays, and only `hermes update` compares it. uv does
# read pyproject.toml during this build: its [tool.uv] table holds Hermes'
# release-age filter and dependency overrides, and uv takes them from the
# working directory. hermes-cleaned still has the file. agent-base does not, so
# hermes-upstream-config keeps a copy and agent-base's install runs from a
# mount of it, which is in no layer.
#
# The second is tests, where a secret scanner reports the sample credentials:
# the test sources of the TUI and the dashboard (both are already built),
# tests-js, and the tests of the optional skills, the achievements plugin, the
# installer scripts, the WhatsApp bridge and the evals. Nothing imports one.
# The tests of the document skills under skills/productivity stay, because the
# PowerPoint skill's SKILL.md names its suite as a step. hermes_cli's
# approvals_test.py is the `hermes approvals test` command, not a test, which
# is why no pattern here is `*_test.py`.
#
# The checks after the copy fail the build if a file of either kind is in it.
# mcp-remote-builder removes the same two kinds from the tree it builds, and
# the last RUN of `platform` looks over the finished image, where this
# repository's own tests would be: .dockerignore keeps those out of the build
# context, so no COPY brings one in.
FROM hermes-upstream AS hermes-cleaned
ARG DEBIAN_SNAPSHOT
ARG DEBIAN_SNAPSHOT_URL
ARG TARGETARCH
ARG UV_VERSION=0.13.13
ARG UV_SHA256_AMD64=926d1122d4033fc7ff0d710d65430d98fdb2fad1fd527ee7fb78ad244910a271
ARG UV_SHA256_ARM64=f6eab0649a3544e687ef5ecacac27130054fbbb53251f9bc97302bd10cd95fbe
ARG NODE_VERSION=26.15.1
ARG NODE_SHA256_AMD64=382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae
ARG NODE_SHA256_ARM64=47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420
ARG NPM_VERSION=11.21.3
RUN --mount=type=bind,source=deploy/docker/python-security-overrides.txt,target=/tmp/python-security-overrides.txt \
    --mount=type=bind,source=deploy/docker/patches/apply_python_overrides.py,target=/tmp/apply_python_overrides.py \
    --mount=type=bind,source=deploy/docker/patches/patchlib.py,target=/tmp/patchlib.py \
    set -eu; \
    overrides() { /opt/hermes/.venv/bin/python3 -B /tmp/apply_python_overrides.py "$@"; }; \
    at_least() { overrides at-least "$1" "$2"; }; \
    echo "${DEBIAN_SNAPSHOT}" | grep -Eq '^[0-9]{8}T[0-9]{6}Z$' || { echo "DEBIAN_SNAPSHOT is not YYYYMMDDTHHMMSSZ: '${DEBIAN_SNAPSHOT}'" >&2; exit 1; }; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt_config=/tmp/apt-snapshot.conf; \
    printf 'Types: deb\nURIs: %s/debian/%s\nSuites: trixie trixie-updates\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.pgp\n\nTypes: deb\nURIs: %s/debian-security/%s\nSuites: trixie-security\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.pgp\n' "${DEBIAN_SNAPSHOT_URL}" "${DEBIAN_SNAPSHOT}" "${DEBIAN_SNAPSHOT_URL}" "${DEBIAN_SNAPSHOT}" > /tmp/snapshot.sources; \
    printf 'Dir::Etc::sourcelist "/tmp/snapshot.sources";\nDir::Etc::sourceparts "/dev/null";\nAcquire::Check-Valid-Until "false";\nAcquire::Retries "8";\n' > "${apt_config}"; \
    apt-mark manual libolm3 >/dev/null; \
    apt-get purge -y --auto-remove ffmpeg gcc g++ make cmake python3-dev python3-venv libffi-dev libolm-dev; \
    apt-get purge -y --auto-remove docker-cli xvfb xfonts-scalable \
      fonts-freefont-ttf fonts-ipafont-gothic fonts-liberation fonts-noto-color-emoji fonts-tlwg-loma-otf fonts-unifont fonts-wqy-zenhei \
      libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libfontconfig1 libfreetype6 libgbm1 \
      libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2; \
    export APT_CONFIG="${apt_config}"; \
    apt-get update; \
    apt-get upgrade -y --no-install-recommends; \
    test -z "$(apt-mark showhold)"; \
    simulated="$(apt-get -s dist-upgrade)"; \
    if printf '%s\n' "${simulated}" | grep -q '^Inst'; then echo "the upgrade kept a package back" >&2; exit 1; fi; \
    for package in ffmpeg linux-libc-dev libc6-dev binutils cpp gcc g++ make cmake docker-cli xvfb libnss3 libgbm1 libllvm19 libx11-6 libcups2t64 python3-venv python3-pip-whl python3-setuptools-whl; do \
      if dpkg-query -W -f='${db:Status-Abbrev}' "${package}" 2>/dev/null | grep -q '^.i'; then \
        echo "still installed after the purge: ${package}" >&2; exit 1; \
      fi; \
    done; \
    for program in ffmpeg ffprobe gcc cc g++ c++ cpp make cmake ld as docker Xvfb; do \
      if command -v "${program}" >/dev/null 2>&1; then \
        echo "still on PATH after the purge: ${program}" >&2; exit 1; \
      fi; \
    done; \
    test ! -e /usr/share/python-wheels; \
    test -z "$(find /usr \( -iname 'pip-*.whl' -o -iname 'setuptools-*.whl' \) -print -quit)"; \
    if python3 -m ensurepip --version >/dev/null 2>&1; then echo "ensurepip still runs after the purge" >&2; exit 1; fi; \
    for package in python3 python-is-python3 ca-certificates curl iputils-ping ripgrep libatomic1 libolm3 procps openssh-client xz-utils; do \
      dpkg-query -W -f='${db:Status-Abbrev}' "${package}" | grep -q '^ii' \
        || { echo "the purge took a package the image needs: ${package}" >&2; exit 1; }; \
    done; \
    unresolved="$(find /opt/hermes/.venv /usr/local/bin /usr/local/lib -maxdepth 8 -type f \( -name '*.so' -o -name '*.so.*' -o -name node -o -name uv -o -name uvx \) -not -path '*/node_modules/*' -exec ldd {} + 2>/dev/null | grep 'not found' | sort -u || true)"; \
    test -z "${unresolved}" || { echo "a shared library is missing after the purge: ${unresolved}" >&2; exit 1; }; \
    node --version >/dev/null; \
    /opt/hermes/.venv/bin/python3 -c "import ssl, sqlite3, ctypes, lzma, zlib, hashlib, olm; assert sqlite3.sqlite_version_info >= (3, 51, 3), sqlite3.sqlite_version"; \
    case "${TARGETARCH:-amd64}" in \
      amd64) uv_arch=x86_64; uv_sha="${UV_SHA256_AMD64}" ;; \
      arm64) uv_arch=aarch64; uv_sha="${UV_SHA256_ARM64}" ;; \
      *) echo "no uv build is pinned for TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    uv_shipped="$(/usr/local/bin/uv --version 2>/dev/null | cut -d' ' -f2 || true)"; \
    if ! at_least "${uv_shipped:-0}" "${UV_VERSION}"; then \
      curl -fsSL --retry 8 --retry-all-errors -o /tmp/uv.tar.gz "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${uv_arch}-unknown-linux-musl.tar.gz"; \
      printf '%s  %s\n' "${uv_sha}" /tmp/uv.tar.gz | sha256sum -c -; \
      tar -C /usr/local/bin --strip-components=1 --no-same-owner -xzf /tmp/uv.tar.gz "uv-${uv_arch}-unknown-linux-musl/uv" "uv-${uv_arch}-unknown-linux-musl/uvx"; \
      rm -f /tmp/uv.tar.gz; \
    fi; \
    at_least "$(/usr/local/bin/uv --version | cut -d' ' -f2)" "${UV_VERSION}"; \
    case "${TARGETARCH:-amd64}" in \
      amd64) node_arch=x64; node_sha="${NODE_SHA256_AMD64}" ;; \
      arm64) node_arch=arm64; node_sha="${NODE_SHA256_ARM64}" ;; \
      *) echo "no Node build is pinned for TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    export NODE_DISABLE_COMPILE_CACHE=1; \
    node_floor=0; at_least "$(/usr/local/bin/node --version | cut -c2-)" "${NODE_VERSION}" || node_floor=$?; \
    case "${node_floor}" in \
      0) ;; \
      1) \
        curl -fsSL --retry 8 --retry-all-errors -o /tmp/node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"; \
        printf '%s  %s\n' "${node_sha}" /tmp/node.tar.xz | sha256sum -c -; \
        tar -C /usr/local/bin --strip-components=2 --no-same-owner -xJf /tmp/node.tar.xz "node-v${NODE_VERSION}-linux-${node_arch}/bin/node"; \
        mkdir -p /usr/share/licenses/node; \
        tar -C /usr/share/licenses/node --strip-components=1 --no-same-owner -xJf /tmp/node.tar.xz "node-v${NODE_VERSION}-linux-${node_arch}/LICENSE"; \
        rm -f /tmp/node.tar.xz; \
        test "$(/usr/local/bin/node --version)" = "v${NODE_VERSION}"; \
        test -s /usr/share/licenses/node/LICENSE; \
        test "$(stat -c '%U:%G %a' /usr/share/licenses/node/LICENSE)" = 'root:root 644'; \
        ;; \
      *) echo "the Node of the Hermes image has a version the build cannot compare with NODE_VERSION=${NODE_VERSION}: $(/usr/local/bin/node --version 2>&1 || true)" >&2; exit 1 ;; \
    esac; \
    test ! -e /tmp/node.tar.xz; \
    at_least "$(/usr/local/bin/node --version | cut -c2-)" "${NODE_VERSION}"; \
    test "$(command -v node)" = /usr/local/bin/node; \
    test "$(stat -c '%U:%G %a' /usr/local/bin/node)" = 'root:root 755'; \
    if ldd /usr/local/bin/node | grep -q 'not found'; then echo "the pinned Node needs a library the image does not have" >&2; exit 1; fi; \
    node -e "require('node:crypto').createHash('sha256'); require('node:zlib'); require('node:https')"; \
    if ! at_least "$(npm --version)" "${NPM_VERSION}"; then \
      npm install -g --no-audit --no-fund --fetch-retries=5 "npm@${NPM_VERSION}"; \
    fi; \
    at_least "$(npm --version)" "${NPM_VERSION}"; \
    npm cache clean --force; \
    /usr/local/bin/uv pip freeze --no-cache --python /opt/hermes/.venv/bin/python > /tmp/python-before.txt; \
    overrides plan /tmp/python-security-overrides.txt /tmp/python-before.txt > /tmp/python-present.txt; \
    if [ -s /tmp/python-present.txt ]; then \
      /usr/local/bin/uv pip install --no-cache --python /opt/hermes/.venv/bin/python --override /tmp/python-security-overrides.txt $(overrides unfiltered /tmp/python-security-overrides.txt) -r /tmp/python-present.txt; \
    fi; \
    /usr/local/bin/uv pip freeze --no-cache --python /opt/hermes/.venv/bin/python > /tmp/python-after.txt; \
    overrides closed /tmp/python-security-overrides.txt /tmp/python-before.txt /tmp/python-after.txt; \
    overrides pins /tmp/python-security-overrides.txt /opt/hermes; \
    overrides imports /tmp/python-security-overrides.txt /opt/hermes run_agent model_tools gateway.run hermes_cli.main tools.mcp_tool \
      opentelemetry.trace opentelemetry.sdk.trace.export opentelemetry.sdk._logs.export \
      opentelemetry.exporter.otlp.proto.http.trace_exporter opentelemetry.exporter.otlp.proto.http._log_exporter opentelemetry.exporter.otlp.proto.http.metric_exporter; \
    rm -f /tmp/python-before.txt /tmp/python-after.txt /tmp/python-present.txt; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb /var/cache/apt/*.bin /var/log/apt /var/log/dpkg.log /var/log/alternatives.log /var/cache/ldconfig/aux-cache /var/cache/debconf/*-old /var/lib/dpkg/*-old /tmp/snapshot.sources "${APT_CONFIG}"; \
    rm -rf /tmp/node-compile-cache; \
    test ! -e /tmp/node-compile-cache

FROM hermes-upstream AS hermes-pruned
ARG DEBIAN_SNAPSHOT
RUN --mount=type=bind,from=hermes-cleaned,source=/,target=/mnt \
    echo "${DEBIAN_SNAPSHOT}" | grep -Eq '^[0-9]{8}T[0-9]{6}Z$' && \
    snapshot_time="$(echo "${DEBIAN_SNAPSHOT}" | sed -E 's/^([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z$/\1-\2-\3 \4:\5:\6 UTC/')" && \
    date -u -d "${snapshot_time}" >/dev/null && \
    mkdir /out && \
    bash -o pipefail -c "tar -C /mnt --numeric-owner --xattrs --xattrs-include=security.capability --exclude=./opt/hermes/.playwright --exclude=./root/.npm --exclude=./root/.cache --exclude=./usr/local/lib/node_modules/npm --exclude=./usr/local/lib/node_modules/corepack --exclude=./usr/local/bin/npm --exclude=./usr/local/bin/npx --exclude=./usr/local/bin/corepack --exclude=./opt/hermes/node_modules --exclude=./opt/hermes/ui-tui/node_modules --exclude=./opt/hermes/web/node_modules --exclude=./opt/hermes/web/package.json --exclude=./opt/hermes/plugins/platforms/photon/sidecar/node_modules --exclude=node_modules/gsap --no-wildcards-match-slash --exclude='python_telegram_bot-*.dist-info' --exclude=site-packages/telegram --exclude='archive-v0/*/telegram' --exclude=wheels-v6/pypi/python-telegram-bot --exclude='pillow_heif-*.dist-info' --exclude=site-packages/pillow_heif --exclude=site-packages/pillow_heif.libs --exclude='site-packages/_pillow_heif.*' --exclude=./opt/hermes/pyproject.toml --exclude=./opt/hermes/uv.lock --exclude=package-lock.json --exclude=pnpm-lock.yaml --exclude=yarn.lock --exclude=__tests__ --exclude='*.test.ts' --exclude='*.test.tsx' --exclude='*.test.mjs' --exclude=./opt/hermes/tests-js --exclude=./opt/hermes/scripts/tests --exclude='./opt/hermes/optional-skills/*/*/tests' --exclude='./opt/hermes/plugins/*/tests' --exclude='./opt/hermes/evals/*/tests' --exclude='./opt/hermes/evals/*/test_*.py' -cf - . | tar -C /out --numeric-owner --xattrs --xattrs-include=security.capability -xpf -" && \
    python3 -c 'import json, pathlib; p = pathlib.Path("/out/opt/hermes/ui-tui/package.json"); d = json.loads(p.read_text()); p.write_text(json.dumps({k: d[k] for k in ("name", "version", "private", "type") if k in d}, indent=2) + "\n")' && \
    test ! -e /out/opt/hermes/web/package.json && \
    python3 -c 'import json, pathlib; d = json.loads(pathlib.Path("/out/opt/hermes/ui-tui/package.json").read_text()); assert d.get("type") == "module" and "dependencies" not in d and "devDependencies" not in d' && \
    test -z "$(find /out \( -path '*/node_modules/gsap*' -o -path '*/node_modules/@gsap' \) -print -quit)" && \
    { grep -rqE 'gsapVersions|GreenSock' /out/opt/hermes/hermes_cli/web_dist /out/opt/hermes/ui-tui/dist /out/opt/hermes/plugins; test $? -eq 1; } && \
    test -z "$(find /out \( -iname 'python_telegram_bot*' -o -iname 'python-telegram-bot*' -o -path '*/telegram/ext/_application.py' \) -print -quit)" && \
    test -z "$(find /out \( -iname '*pillow_heif*' -o -iname '*pillow-heif*' -o -name 'libx265*' -o -name 'libheif*' -o -name 'libde265*' \) -print -quit)" && \
    test -x /out/usr/bin/python3 && \
    test -x /out/usr/local/bin/node && \
    for program in npm npx corepack; do { test ! -e "/out/usr/local/bin/${program}" && test ! -L "/out/usr/local/bin/${program}"; } || exit 1; done && \
    test -z "$(find /out -type d \( -path '*/node_modules/npm' -o -path '*/node_modules/corepack' \) -print -quit)" && \
    test ! -e /out/opt/hermes/.playwright && \
    test -z "$(find /out/opt/hermes /out/root -type d -name node_modules -print -quit)" && \
    test ! -e /out/root/.cache && \
    test ! -e /out/opt/hermes/pyproject.toml && test ! -e /out/opt/hermes/uv.lock && \
    test -z "$(find /out \( -name uv.lock -o -name package-lock.json -o -name .package-lock.json -o -name npm-shrinkwrap.json -o -name pnpm-lock.yaml -o -name yarn.lock \) -print -quit)" && \
    test -z "$(find /out/opt/hermes \( -path /out/opt/hermes/.venv -o -path '/out/opt/hermes/skills/productivity/*/tests' \) -prune -o \( -type d \( -name tests -o -name __tests__ -o -name tests-js \) -o -type f \( -name 'test_*.py' -o -name conftest.py -o -name '*.test.*' \) \) -print -quit)" && \
    test -f /out/opt/hermes/ui-tui/dist/entry.js && test -f /out/opt/hermes/hermes_cli/web_dist/index.html && \
    test -z "$(find /out \( -name 'chrome-headless-shell*' -o -name 'chromium_headless_shell-*' -o -path '*/node_modules/playwright-core' \) -print -quit)" && \
    find /out -newermt "${snapshot_time}" -exec touch -h -d "${snapshot_time}" {} + && \
    test -z "$(find /out -newermt "${snapshot_time}" -print -quit)" && \
    touch -d "${snapshot_time}" /etc

# A copy of files does not carry the image config, so agent-base re-declares
# what Hermes' sets. This stage records what the pinned image really has, read
# from inside it, and agent-base's check fails the build when the two differ:
# a Hermes bump that adds or changes an ENV or the WORKDIR shows up there, not
# at run time. The shell's own variables are dropped on both sides, and so is
# the trace context a container-driver builder gives each step, which differs
# from one step to the next. A build
# cannot read the rest of the config, so the check does not cover it: VOLUME is
# carried by hand below, ENTRYPOINT, CMD and USER are this file's own, and
# Hermes' revision label is not carried. Compare `docker inspect` of the new
# pin with the old when bumping Hermes.
#
# It also keeps Hermes' pyproject.toml, which the copy leaves out, for the one
# reader left: agent-base's uv install mounts this directory and takes it as
# its working directory, so uv finds the [tool.uv] table it has always read
# from /opt/hermes.
FROM hermes-upstream AS hermes-upstream-config
RUN mkdir /hermes-config && \
    cp /opt/hermes/pyproject.toml /hermes-config/pyproject.toml && \
    grep -q '^\[tool\.uv\]$' /hermes-config/pyproject.toml && \
    env | grep -vE '^(HOSTNAME|PWD|OLDPWD|SHLVL|_|TRACEPARENT|TRACESTATE)=' | sort > /hermes-config/env && \
    pwd > /hermes-config/workdir

# mcp-remote is built here, from the Hermes files with npm still in them, and
# agent-base copies in only the built tree (section 3 there says what the
# build is and why it is a fork). npm, npx and corepack never reach a shipped
# layer: hermes-pruned leaves them out of the copy agent-base starts from, so
# a scanner that reads each layer, not only the merged filesystem, finds no
# npm and no tar of npm's. Nothing from this stage ships but /opt/mcp-remote.
#
# The built tree goes without its lockfiles and tests, for the reasons above
# hermes-cleaned. package-lock.json is the one `npm install` writes here and
# still lists the development packages that `npm prune` removes;
# node_modules/.package-lock.json is npm's own record of the tree; the two
# pnpm-lock.yaml files are the fork's, which npm never reads. mcp-remote runs
# as `node dist/proxy.js`, and node reads none of them. test/ and the
# *.test.ts files beside the sources are the fork's tests, and the bundle in
# dist/ holds no test. A package under node_modules keeps what it ships.
#
# The stage also writes /out/npm-notices, which agent-base copies to
# /usr/share/licenses/npm-packages: the license files of each npm package
# whose code ships with mcp-remote (hack/licenses/npm_notices.py). That is two
# sets, so the script runs twice. tsup bundles the development dependencies
# the sources import into dist/ (the MCP SDK and what it needs), and
# `npm prune` then removes those packages, so the first run reads the bundle's
# module comments while they are still on disk. The second run, after the
# prune, takes every package left in node_modules, which is what `node` loads
# at run time. The build fails on a package with no license text. For a
# package of node_modules, a line of hack/licenses/npm-notice-exceptions.txt
# names the file to ship instead; `--strict` also fails the build on a line of
# that list for a package or a version that node_modules no longer has. Each
# bundled package carries its own text today, so the first run takes no list;
# one that carries none needs a list of its own, because `--strict` would
# refuse its line in the second run.
FROM hermes-cleaned AS mcp-remote-builder
RUN --mount=type=bind,source=deploy/docker/patches/apply_mcp_remote_forward_errors.py,target=/tmp/apply_mcp_remote_forward_errors.py \
    --mount=type=bind,source=hack/licenses,target=/tmp/licenses \
    --mount=type=bind,source=deploy/docker/patches/apply_mcp_remote_bearer_file.py,target=/tmp/apply_mcp_remote_bearer_file.py \
    --mount=type=bind,source=deploy/docker/patches/patchlib.py,target=/tmp/patchlib.py \
    apt-get update && apt-get install -y --no-install-recommends git && \
    git clone https://github.com/bradhoekstra/mcp-remote.git /opt/mcp-remote && \
    cd /opt/mcp-remote && \
    git checkout 2ff8f16753d8c744e6982b99e6ed5ab62f44f311 && \
    npm pkg set devDependencies.@modelcontextprotocol/sdk=1.30.0 && \
    npm install && \
    /opt/hermes/.venv/bin/python3 -B /tmp/apply_mcp_remote_forward_errors.py /opt/mcp-remote && \
    /opt/hermes/.venv/bin/python3 -B /tmp/apply_mcp_remote_bearer_file.py /opt/mcp-remote && \
    npm run build && \
    grep -q 'Failed to forward message to remote server' dist/*.js && \
    grep -q 'MCP_REMOTE_BEARER_FILE' dist/*.js && \
    /opt/hermes/.venv/bin/python3 -B /tmp/licenses/npm_notices.py save /out/npm-notices $(printf ' --bundle %s' dist/*.js) && \
    npm prune --production && \
    /opt/hermes/.venv/bin/python3 -B /tmp/licenses/npm_notices.py save /out/npm-notices --exceptions /tmp/licenses/npm-notice-exceptions.txt --strict --tree node_modules && \
    rm -rf .git test package-lock.json pnpm-lock.yaml node_modules/.package-lock.json && \
    find src -type f -name '*.test.*' -delete && \
    test -z "$(find /opt/mcp-remote \( -name uv.lock -o -name package-lock.json -o -name .package-lock.json -o -name npm-shrinkwrap.json -o -name pnpm-lock.yaml -o -name yarn.lock \) -print -quit)" && \
    test -z "$(find /opt/mcp-remote -path /opt/mcp-remote/node_modules -prune -o \( -type d \( -name test -o -name tests -o -name __tests__ \) -o -type f -name '*.test.*' \) -print -quit)" && \
    test -f dist/proxy.js && \
    test -z "$(find /opt/mcp-remote -type d \( -path '*/node_modules/npm' -o -path '*/node_modules/corepack' \) -print -quit)"

FROM scratch AS agent-base
COPY --from=hermes-pruned /out/ /

ENV PATH=/opt/hermes/bin:/opt/hermes/.venv/bin:/opt/data/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/hermes/.playwright \
    npm_config_install_links=false \
    HERMES_WEB_DIST=/opt/hermes/hermes_cli/web_dist \
    HERMES_TUI_DIR=/opt/hermes/ui-tui \
    HERMES_HOME=/opt/data \
    HERMES_WRITE_SAFE_ROOT=/opt/data \
    HERMES_DISABLE_LAZY_INSTALLS=1 \
    HERMES_LAZY_INSTALL_TARGET=/opt/data/lazy-packages
WORKDIR /opt/hermes
VOLUME /opt/data

USER root

RUN --mount=type=bind,from=hermes-upstream-config,source=/hermes-config,target=/mnt \
    test -z "$(find / -xdev \( -path '*/node_modules/gsap*' -o -path '*/node_modules/@gsap' \) -print -quit)" && \
    test -z "$(find / -xdev \( -iname 'python_telegram_bot*' -o -iname 'python-telegram-bot*' -o -path '*/telegram/ext/_application.py' \) -print -quit)" && \
    test -z "$(find / -xdev \( -iname '*pillow_heif*' -o -iname '*pillow-heif*' -o -name 'libx265*' -o -name 'libheif*' -o -name 'libde265*' \) -print -quit)" && \
    env | grep -vE '^(HOSTNAME|PWD|OLDPWD|SHLVL|_|TRACEPARENT|TRACESTATE)=' | sort | diff /mnt/env - && \
    pwd | diff /mnt/workdir - && \
    test ! -e "${PLAYWRIGHT_BROWSERS_PATH}" && \
    scratch="$(mktemp -d)" && \
    HERMES_HOME="${scratch}" /opt/hermes/.venv/bin/python3 -c "from tools import browser_tool_install as b; assert b._chromium_installed() is False, 'a Chromium is on disk'; assert b.check_browser_requirements() is False, 'Hermes would offer the browser tools'" && \
    HERMES_HOME="${scratch}" /opt/hermes/.venv/bin/python3 -c "import importlib.util; assert importlib.util.find_spec('pillow_heif') is None, 'pillow-heif is importable'; from PIL import features; assert features.check('avif'), 'Pillow does not read AVIF on its own'; from agent import image_routing; from tools import vision_tools_image_prep; assert image_routing._transcode_to_png((24).to_bytes(4, 'big') + b'ftypheic' + bytes(12)) is None, 'the attachment path did not return None for a HEIC header'" && \
    rm -rf "${scratch}"

# Licensing: configuring Telegram does not fetch python-telegram-bot. The copy
# above leaves the package out, but Hermes keeps an allowlist of packages it
# installs on demand (tools/lazy_deps.py), HERMES_LAZY_INSTALL_TARGET points
# those installs at the data volume, and the Telegram adapter asks for its
# entry when someone configures that platform. The applier removes the entry.
# That closes the one path Hermes takes on its own. It does not stop a person:
# an operator who installs the package onto the data volume by hand gets it,
# since Hermes puts that directory on sys.path. The same RUN proves the three
# things the removal rests on: the venv cannot import the package, the
# allowlist refuses the feature, and Hermes' Telegram adapter and send path
# still import without it and report the dependency as absent. This stage's
# later installs could bring the package back as a dependency, so the last RUN
# of `platform` looks for it again; `credential-proxy` checks its own install.
COPY deploy/docker/patches/apply_no_telegram_lazy_install.py \
     deploy/docker/patches/patchlib.py \
     /tmp/no-telegram/
RUN /opt/hermes/.venv/bin/python3 /tmp/no-telegram/apply_no_telegram_lazy_install.py /opt/hermes && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 -c "\
import importlib.util; \
assert importlib.util.find_spec('telegram') is None, 'python-telegram-bot is importable'; \
from tools import lazy_deps; \
assert 'platform.telegram' not in lazy_deps.LAZY_DEPS; \
assert not [s for specs in lazy_deps.LAZY_DEPS.values() for s in specs if 'telegram' in s.lower()], 'a lazy-install spec still names the package'; \
import tools.send_message_senders; \
from plugins.platforms.telegram import adapter; \
assert adapter.TELEGRAM_AVAILABLE is False and adapter.check_telegram_requirements() is False" && \
    rm -rf /tmp/no-telegram

# 1. Install all common system utilities and dependencies
# No dnsutils: nothing in this container runs dig, nslookup or host, and the
# package brought bind9's libraries with it, liblmdb0 and libxml2 among them,
# which no other package here needs. The model's shell is the sandbox image,
# which has none of the three either. `getent ahosts <name>` lists the
# addresses the agent's own processes get for a name, search list included.
# The last RUN of `platform` fails if the programs or bind9's libraries are back.
RUN apt-get update && apt-get install -y --no-install-recommends \
    apt-transport-https \
    ca-certificates \
    curl \
    gnupg \
    iputils-ping \
    jq \
    nano \
    patch \
    vim \
    wget \
    && rm -rf /var/lib/apt/lists/*

# 2. No helm, k9s or yq. They were here for the model's shell, and the shell now
# runs in the sandbox image (deploy/sandbox/Dockerfile), which installs the two
# of them it can use at the same pinned versions. Nothing left in this container
# invokes a cluster CLI: Hermes and the Python services that used to shell out to
# one call agents/platform/scripts/sandbox_exec.py and run it over SSH instead.
# The guard at the end of this stage fails the build if any of them returns.

# pysocks is for httplib2, the transport under google-api-python-client (the
# credential broker's Google Chat API client): without it httplib2 ignores
# HTTPS_PROXY and connects directly, so behind an outbound proxy
# (spec.proxy) the broker's Chat API calls never reach the proxy. Measured in
# this image: no CONNECT at the proxy without it, one with it. The check at
# the end fails the build if httplib2 loses its proxy support again.
#
# The install takes python-security-overrides.txt as an override, so an exact
# pin in a Hermes extra does not move a raised package back. `gates` then reads
# the finished environment (patches/apply_python_overrides.py): every line of
# the file is installed at its version; `uv pip check` reports only
# hermes-agent's own pins on the file's packages and the one conflict the image
# had before; no package in Hermes' lazy-install table is installed at a
# version the table refuses, which is what would make Hermes report an
# installed feature as missing; and the Google Chat sign-in helper finds its
# packages.
#
# The install also takes python-excluded-packages.txt as `--excludes`. Hermes
# requires pillow-heif and the copy this stage starts from leaves it out, so
# without the option uv resolves `hermes-agent[...]` and installs the newest
# release of it. `gates` reads that file too: a package of it that is installed
# fails the build, and `uv pip check` reports each as a requirement of
# hermes-agent that is not installed, which is the one such report the build
# expects.
#
# The install runs with `--directory /mnt`, a mount of hermes-upstream-config,
# because uv takes Hermes' release-age filter and dependency overrides from the
# pyproject.toml of its working directory and the copy this stage starts from
# has none (the comment above hermes-cleaned says why). /mnt is a directory
# the image already has, so the mount leaves nothing in the layer.
#
# The command after the install proves that uv takes the table from there.
# `--show-settings` makes uv print the settings it resolved and install
# nothing, with no network: from /mnt the release-age filter is set and the
# overrides of the project file are not empty, and the build fails if either
# is not so. It reads uv's debug output, so a uv that prints these two settings
# another way fails here too; update the two patterns then. The install runs
# with the same `--directory`, and the command takes the install's options
# with it, so the settings are the ones the install resolved. No step proves that the resolver then applied
# the filter to each package: that needs a package newer than the filter,
# which no build can count on.
#
# primp (brought by ddgs) ships no license file in its wheel metadata, so
# hack/licenses/python-notice-exceptions.txt holds an exact version for it;
# pinning primp here keeps both moving together instead of failing on the next
# primp release that ages past the filter.
RUN --mount=type=bind,source=deploy/docker/python-security-overrides.txt,target=/tmp/python-security-overrides.txt \
    --mount=type=bind,source=deploy/docker/python-excluded-packages.txt,target=/tmp/python-excluded-packages.txt \
    --mount=type=bind,source=deploy/docker/patches/apply_python_overrides.py,target=/tmp/apply_python_overrides.py \
    --mount=type=bind,from=hermes-upstream-config,source=/hermes-config,target=/mnt \
    /usr/local/bin/uv pip install --no-cache --python /opt/hermes/.venv/bin/python \
    --directory /mnt \
    --override /tmp/python-security-overrides.txt \
    --excludes /tmp/python-excluded-packages.txt \
    $(/opt/hermes/.venv/bin/python3 -B /tmp/apply_python_overrides.py unfiltered /tmp/python-security-overrides.txt) \
    ddgs \
    google-api-python-client \
    google-auth \
    google-cloud-pubsub \
    "hermes-agent[google_chat]" \
    "hermes-agent[slack]" \
    kubernetes \
    opentelemetry-api \
    opentelemetry-sdk \
    opentelemetry-exporter-otlp-proto-http \
    primp==2.0.2 \
    pysocks && \
    test -s /mnt/pyproject.toml && test ! -e /opt/hermes/pyproject.toml && \
    uv_settings="$(/usr/local/bin/uv pip install --show-settings --no-cache --python /opt/hermes/.venv/bin/python --directory /mnt --override /tmp/python-security-overrides.txt --excludes /tmp/python-excluded-packages.txt $(/opt/hermes/.venv/bin/python3 -B /tmp/apply_python_overrides.py unfiltered /tmp/python-security-overrides.txt) ddgs)" && \
    { printf '%s\n' "${uv_settings}" | grep -A1 'exclude_newer: ExcludeNewer {' | grep -q 'global: Some(' || { echo "uv did not take Hermes' release-age filter from /mnt/pyproject.toml" >&2; exit 1; }; } && \
    { printf '%s\n' "${uv_settings}" | grep -q 'overrides_from_workspace: \[$' || { echo "uv did not take Hermes' dependency overrides from /mnt/pyproject.toml" >&2; exit 1; }; } && \
    /usr/local/bin/uv pip freeze --no-cache --python /opt/hermes/.venv/bin/python > /tmp/python-installed.txt && \
    { /usr/local/bin/uv pip check --no-cache --python /opt/hermes/.venv/bin/python > /tmp/python-check.txt 2>&1 || true; } && \
    /opt/hermes/.venv/bin/python3 -B /tmp/apply_python_overrides.py gates \
      /tmp/python-security-overrides.txt /opt/hermes /tmp/python-check.txt /tmp/python-installed.txt \
      /tmp/python-excluded-packages.txt && \
    rm -f /tmp/python-installed.txt /tmp/python-check.txt && \
    /opt/hermes/.venv/bin/python3 -c "import httplib2; \
assert httplib2.socks is not None, 'httplib2 has no proxy support: PySocks is not importable'; \
assert httplib2.ProxyInfo(httplib2.socks.PROXY_TYPE_HTTP, 'proxy.invalid', 3128).isgood(), 'httplib2 would ignore a configured proxy'"

# Anchor the launchctl approval pattern. v2026.9.14's
# tools/approval_detection.py opens the "stop/restart hermes launchd service" rule with two unanchored
# whole-input lookaheads, so re.search retries them at every position of a command that does not match,
# once per normalised variant the detector generates for the command (one per word whose deobfuscation
# differs: a handful for a plain command, hundreds for a findings heredoc). The time grows roughly with the
# cube of the command's length and the scan holds the GIL, so the worker stalls whole: no heartbeat, no
# tool result. Timed on v2026.9.14 at 3.5 s for 4.7 KB and 23 s for 8.9 KB, and in nightly build
# 2103273400171499520 every terminal call of 16 KB or more hung or timed out at the tool executor's 420 s
# guard (kube-agents #2013; upstream agent/tool_executor.py, _DEFAULT_CONCURRENT_TOOL_TIMEOUT_S). A
# JSON-bodied heredoc of the fleet-audit findings' shape reproduces it (5 s at 4.6 KB and 33 s at 8.7 KB
# unanchored; 0.3 s, 1.0 s and 13.5 s at 32 KB anchored), which is how a fleet-audit worker that has
# finished its checks hangs on the one call that writes them. Upstream anchored the rule with \A in
# ea870b4d3e, shipped from v2026.9.21 (on v2026.9.24 a 32 KB command checks in 0.24 s); this carries the
# one edit until the base moves, and the count guard fails the build the day the base already has it. The
# last line is upstream's regression test for the fix: the anchored rule answers a 100 KB non-matching
# input in microseconds and the unanchored one in tens of seconds, so a 5 s bound tells the two apart.
RUN /opt/hermes/.venv/bin/python3 -c "import pathlib; p = pathlib.Path('/opt/hermes/tools/approval_detection.py'); c = p.read_text(); t = r\"(r'(?=[\s\S]*\blaunchctl\"; r = r\"(r'\A(?=[\s\S]*\blaunchctl\"; p.write_text(c.replace(t, r)) if c.count(t) == 1 else exit(1)" && \
    grep -qF "(r'\A(?=[\s\S]*\blaunchctl" /opt/hermes/tools/approval_detection.py && \
    cd /opt/hermes && timeout 5 /opt/hermes/.venv/bin/python3 -c "from tools.approval_detection import DANGEROUS_PATTERNS_COMPILED as P; r = [rx for rx, d in P if d == 'stop/restart hermes launchd service (kills running agents)']; assert len(r) == 1 and r[0].search('x' * 100000) is None"

# A dependency-free text utility, copied in on its own and ahead of both of its
# callers. tools/cron_run_scope.py imports it a few layers below for a different
# clip entirely, and gateway/kanban_watchers_notifier.py is wired to it by
# the kanban_notifier patch much further down. See the module docstring in
# deploy/docker/patches/kanban_handoff_clip.py.
COPY --chmod=0644 deploy/docker/patches/kanban_handoff_clip.py /opt/hermes/gateway/kanban_handoff_clip.py

# Hotfix: let a worker report progress mid-run. A delegated card is silent from
# claim to completion — p50 264s and p90 1102s of nothing on the live board —
# which is the single biggest reason delegation feels slower than doing the work
# in the thread. kanban_heartbeat(note=...) already writes the note; the
# notifier just never delivered that kind. A handful of anchored edits across
# gateway/kanban_watchers_notifier.py and tools/kanban_tools_schemas.py, so
# the surgery lives in an applier script. See the module docstring in
# deploy/docker/patches/kanban_progress_lines.py.
# The send edit is what keeps the fix from becoming its own nuisance: the notes
# roll into ONE message per card, edited in place, so a five-milestone card pings
# the space once instead of five times and the completion is the notification.
# Every failure mode of that is silent -- an unresolved import, an adapter that
# stopped overriding edit_message, a render budget that crossed the adapter's
# text cap all degrade to one-message-per-note, which is exactly what shipped
# before and so looks like nothing is wrong. verify_kanban_progress_lines.py
# therefore drives the patched runtime rather than grepping it.
# With KAGE_SLACK_UX on, a Slack card's message settles to its last line, a
# failure the wake will explain is held, and a recovery drops a held line; for
# those it imports gateway/kanban_notifier.py at delivery time, a file copied in
# further down, so an image without it reads as flag off.
# The _WAKE_KINDS grep below pins upstream's module-level tuple as upstream
# text, and nothing more: apply_kanban_notifier.py further down this stage
# wraps the line that reads the tuple, not the tuple itself, so it is still in
# the shipped image but no longer decides who is woken. The invariant it used
# to claim -- heartbeat never wakes the creator, because a progress note that
# costs a full LLM turn is the most expensive thing on the board rather than a
# free one -- is enforced against the set that actually decides,
# DEFAULT_WAKE_KINDS in gateway/kanban_notifier.py, by the assertion in the
# kanban_notifier RUN below. Keep this grep anyway: it fails the build the
# moment a base-image bump adds a kind upstream can wake for, which is when
# DEFAULT_WAKE_KINDS has to be widened to match, and it names the tuple that
# changed rather than leaving that to verify_kanban_notifier.py's subset check.
COPY --chmod=0644 deploy/docker/patches/kanban_progress_lines.py /opt/hermes/gateway/kanban_progress_lines.py
# Applier and verifier share one COPY into a directory, for the same reason the
# kanban_notifier pair below does: this stage is the base for `platform`, the
# chain measured against Docker's layer-depth ceiling, which a build from here
# broke through once already (f9f1747c, 2026-08-07). A new build gate does not
# buy a layer.
COPY deploy/docker/patches/apply_kanban_progress_lines.py \
     deploy/docker/patches/verify_kanban_progress_lines.py \
     deploy/docker/patches/patchlib.py \
     /tmp/kanban-progress/
RUN /opt/hermes/.venv/bin/python3 /tmp/kanban-progress/apply_kanban_progress_lines.py /opt/hermes && \
    grep -qF 'TERMINAL_KINDS = ' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF '+ ("heartbeat", "pr_opened")' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q '^def _fmt_heartbeat(ev, n) -> tuple:' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF '"heartbeat": _fmt_heartbeat,' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q 'note = _progress_note(ev.payload)' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q '_send_res = await _progress_deliver(' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'await _progress_silent_event(self, ev)' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'self.runner, adapter, sub, ev.kind, ev, msg, metadata,' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'self.progress_header = f"{self.board_tag}{tag}"' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q 'from gateway.kanban_progress_lines import deliver as _progress_deliver' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q '^_WAKE_KINDS = ("completed", "gave_up", "crashed", "timed_out", "blocked", "review_requested", "changes_requested", "block_loop_detected")' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    /opt/hermes/.venv/bin/python3 -c "import pathlib; p='/opt/hermes/gateway/kanban_watchers_notifier.py'; compile(pathlib.Path(p).read_text(), p, 'exec')" && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/kanban-progress/verify_kanban_progress_lines.py && \
    rm -rf /tmp/kanban-progress

# Hotfix: make a dispatched cron run report back, and stop it closing the
# kanban card of the caller that dispatched it. Upstream discards the run's
# final response and lets the run inherit HERMES_KANBAN_TASK, which is how
# three fleet-audit streams published wrong ledgers on 2026-08-04. The same
# applier also carries the work's origin: it wraps the scheduler tick's run in
# cron_tick_origin_scope, runs the cronjob tool's run action in the asking
# turn's origin (cron_direct_origin_scope), and makes the cronjob tool record a
# job's origin on create and update (deploy/docker/patches/cron_job_template.py).
# Twenty edits across four files, so the surgery lives in an applier script rather
# than inline; it fails the build on any anchor that no longer matches. Since
# v2026.9.14 split the run body, the saved output path rides back on
# upstream's _RunDelivery record before the out-param is filled in.
# verify_cron_run_scope.py then exercises the patched code. The applier only
# proves the anchors matched, and the first regression here was a runtime type
# error no anchor could have caught: save_job_output returns a pathlib.Path,
# the run action json.dumps it, and the caller got a TypeError in place of the
# report it had waited six minutes for.
# See the module docstring in deploy/docker/patches/cron_run_scope.py.
# cron_job_template.py rides the same COPY: the tick's run-origin scope and
# the cronjob tool's per-job origin record import it from tools/.
COPY --chmod=0644 deploy/docker/patches/cron_run_scope.py \
     deploy/docker/patches/cron_job_template.py \
     /opt/hermes/tools/
# patchlib.py is the shared build-time helper every apply_*.py below imports:
# the exact-once anchor check, the ast.parse gate, the write. It is staged
# beside the appliers rather than installed -- Python puts the running script's
# own directory first on sys.path, and nothing else puts /tmp there, so an
# applier resolves `import patchlib` only against a copy in its OWN directory.
# Hence this copy for the appliers staged flat in /tmp (this block, which
# removes it; mcp-remote's appliers mount their own in mcp-remote-builder), and
# a further copy inside each of the per-patch staging directories below. Those
# directories exist to keep a block to one COPY instead of one per file: the
# layer budget at the top of this file is what pays for the duplication, and it
# is bytes in a discarded build stage rather than layers in the image.
COPY deploy/docker/patches/patchlib.py \
     deploy/docker/patches/apply_cron_run_scope.py \
     deploy/docker/patches/verify_cron_run_scope.py \
     /tmp/
# The signature grep matches the text the applier inserts, not the signature it
# inserts into: run_one_job's parameter list is upstream's to reformat, and
# v2026.8.13 wrapped it onto three lines. The applier locates it by AST.
RUN /opt/hermes/.venv/bin/python3 /tmp/apply_cron_run_scope.py /opt/hermes && \
    grep -qF ", outcome=None" /opt/hermes/cron/scheduler.py && \
    grep -q 'with cron_run_scope(job_id, risk=' /opt/hermes/tools/cronjob_tools.py && \
    grep -qF "extra_prompt=extra_prompt, outcome=outcome," /opt/hermes/tools/cronjob_tools.py && \
    grep -q "cron_ownership_violation(tid)" /opt/hermes/tools/kanban_tools.py && \
    grep -q 'd.output_file = str(output_file)' /opt/hermes/cron/scheduler.py && \
    grep -q 'job\["risk"\] = _eff_risk' /opt/hermes/cron/jobs.py && \
    grep -qF 'with cron_tick_origin_scope(claimed_job):' /opt/hermes/cron/scheduler.py && \
    grep -qxF '@with_direct_origin' /opt/hermes/tools/cronjob_tools.py && \
    grep -c 'record_job_origin(job\["id"\])' /opt/hermes/tools/cronjob_tools.py | grep -qx 2 && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 -c "\
from gateway.kanban_handoff_clip import clip_handoff; \
from tools.cron_run_scope import clip_cron_response, cron_direct_origin_scope, cron_run_scope, cron_tick_origin_scope, with_direct_origin; \
from tools.cron_job_template import record_job_origin, run_origin; \
clipped = clip_cron_response(('word ' * 2000) + 'https://example.invalid/issues/27'); \
exit(1) if ('https://' in clipped or not 3000 < len(clipped) <= 4000) else None" && \
    /opt/hermes/.venv/bin/python3 /tmp/verify_cron_run_scope.py && \
    rm /tmp/apply_cron_run_scope.py /tmp/verify_cron_run_scope.py /tmp/patchlib.py

# Fix: give a spawned `hermes cron tick` the scheduler lifecycle it never had.
# The platform profile has no ticker thread -- it is ticked once a minute by
# spawning `hermes cron tick`, whose body is `tick(verbose=True)` in a
# try/except that only reports a `CronTickYielded` --
# so everything Hermes hangs off the ticker's lifetime is absent or wrong there.
# Three consequences; the first two are fixed by the twelve anchored edits in
# the applier, the third upstream has since closed itself:
#   * `tick()` defaults to sync=True and held <HERMES_HOME>/cron/.tick.lock
#     across the whole `as_completed` wait, so a fleet audit starved every other
#     job for its full runtime. Measured over 17h: 3 of 35
#     github-issue-resolver firings 418s / 179s / 1142s late, each unblocking
#     within seconds of the blocking audit finishing. The lock now covers only
#     what its own comment says it is for -- get_due_jobs, advance_next_runs,
#     create_execution, pool.submit -- and a per-job flock replaces the
#     cross-process in-flight guard the wide lock was implicitly providing.
#     flock rather than a ledger row on purpose: the kernel drops it when the
#     holder dies, so unlike a `running` row it cannot wedge a job id forever.
#   * `cronjob(action='run')` took no per-job lock at all, and the
#     claim_job_for_fire CAS it relied on never blocked a tick, so a dispatched
#     audit could run on top of a scheduled one and share its output file.
#   * recover_interrupted_executions() ran only from the two gateway-ticker
#     lifecycles, so nothing ever reaped an abandoned attempt on this profile:
#     the live ledger held 6 permanently `running` rows, the oldest a day old,
#     against 0 of 1000 on the default store the gateway does sweep. Upstream
#     closed that before v2026.9.14: tick() now calls _maybe_reap_dead_owners()
#     itself, so the applier's hermes_cli/cron.py edit is retired, the grep
#     below pins upstream's call instead, and the verifier still drives the
#     sweep from a real spawned tick.
# Must stay AFTER the cron_run_scope block: every anchor was verified against
# the post-cron_run_scope source.
# See the module docstring in deploy/docker/patches/cron_tick_lock_scope.py.
COPY deploy/docker/patches/cron_tick_lock_scope.py /opt/hermes/tools/cron_tick_lock_scope.py
COPY deploy/docker/patches/apply_cron_tick_lock_scope.py \
     deploy/docker/patches/verify_cron_tick_lock_scope.py \
     deploy/docker/patches/patchlib.py \
     /tmp/cron-tick-lock/
RUN /opt/hermes/.venv/bin/python3 /tmp/cron-tick-lock/apply_cron_tick_lock_scope.py /opt/hermes && \
    grep -q "from tools.cron_tick_lock_scope import AdvisoryLock, JobLocks" /opt/hermes/cron/scheduler.py && \
    grep -q "_tick_lock = AdvisoryLock(lock_fd, fcntl, globals().get(\"msvcrt\"))" /opt/hermes/cron/scheduler.py && \
    grep -q "_job_lock = _job_locks.claim(job_id)" /opt/hermes/cron/scheduler.py && \
    grep -q "_run_lock = _job_locks.claim(job_id)" /opt/hermes/tools/cronjob_tools.py && \
    grep -q '^        _maybe_reap_dead_owners()$' /opt/hermes/cron/scheduler.py && \
    ! grep -q "        _release_tick_lock(lock_fd)" /opt/hermes/cron/scheduler.py && \
    ! grep -q "_job_locks.release(" /opt/hermes/cron/scheduler.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/cron-tick-lock/verify_cron_tick_lock_scope.py && \
    rm -rf /tmp/cron-tick-lock

# Cron ledger: record occurrences that were due but did not run, and retain
# history per job rather than per board.
#
# Upstream's status CHECK admits only claimed/running/completed/failed/unknown,
# so a skipped occurrence leaves no trace at all -- a watchdog that silently
# stops firing looks exactly like one with nothing to report. The applier
# widens the CHECK to include 'skipped', migrates the existing ledger in place
# (table rebuild under BEGIN IMMEDIATE, refused rather than guessed if the DDL
# is ambiguous), and writes a row at each of the seven places the scheduler
# drops an occurrence today.
#
# Upstream also prunes to the newest 1000 terminal rows across ALL jobs, so the
# minute-ly ticker evicts a daily watchdog's only row inside 17 hours.
# Retention becomes per job, with a global ceiling and a per-job floor.
#
# Must stay AFTER the cron_tick_lock_scope block: two of the twenty anchors
# are text that patch inserts.
COPY --chmod=0644 deploy/docker/patches/cron_skip_ledger.py /opt/hermes/tools/cron_skip_ledger.py
COPY deploy/docker/patches/apply_cron_skip_ledger.py \
     deploy/docker/patches/verify_cron_skip_ledger.py \
     deploy/docker/patches/patchlib.py \
     /tmp/cron-skip-ledger/
RUN /opt/hermes/.venv/bin/python3 /tmp/cron-skip-ledger/apply_cron_skip_ledger.py /opt/hermes && \
    grep -q "from tools.cron_skip_ledger import (" /opt/hermes/cron/executions.py && \
    grep -q "'claimed','running','completed','failed','unknown','skipped'" /opt/hermes/cron/executions.py && \
    grep -q "_ensure_skip_schema(conn)" /opt/hermes/cron/executions.py && \
    grep -q "def record_skipped_execution(" /opt/hermes/cron/executions.py && \
    grep -q "def skip_execution(" /opt/hermes/cron/executions.py && \
    grep -q "reason=SKIP_ALREADY_RUNNING_ELSEWHERE" /opt/hermes/cron/scheduler.py && \
    grep -q "reason=SKIP_INTERPRETER_SHUTDOWN" /opt/hermes/cron/scheduler.py && \
    grep -q "reason=SKIP_DISPATCH_CLAIM_REJECTED" /opt/hermes/cron/scheduler.py && \
    grep -q "reason=SKIP_CREATE_EXECUTION_FAILED" /opt/hermes/cron/scheduler.py && \
    grep -q "reason=SKIP_FIRE_CLAIM_LOST" /opt/hermes/cron/scheduler.py && \
    ! grep -q 'error="Fire claim lost' /opt/hermes/cron/scheduler.py && \
    grep -q "reason=SKIP_MISSED_WINDOW" /opt/hermes/cron/jobs.py && \
    grep -q "reason=SKIP_ALREADY_RUNNING," /opt/hermes/tools/cronjob_tools.py && \
    grep -q "reason=SKIP_ALREADY_RUNNING_ELSEWHERE" /opt/hermes/tools/cronjob_tools.py && \
    grep -q '"unknown", "skipped"}' /opt/hermes/agent/monitoring/cron_health.py && \
    ! grep -q "LIMIT -1 OFFSET" /opt/hermes/cron/executions.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/cron-skip-ledger/verify_cron_skip_ledger.py && \
    rm -rf /tmp/cron-skip-ledger

# Cron: the Hermes cron off-switch (#5625). While PlatformAgent
# spec.schedules.hermesCron is Disabled and in effect, the operator mounts a
# yield list; the job store's due scan skips each job on it (its built-in
# AgentSchedule runs it), recording the occurrence as skipped with reason
# `yielded`, and the fire claim refuses a run-now of one. Unused, it changes
# nothing. See the module docstring in deploy/docker/patches/cron_off_gate.py.
#
# Must stay AFTER the cron_skip_ledger block: the gate records through its
# record_skip and the `yielded` reason it adds to the ledger's vocabulary.
COPY --chmod=0644 deploy/docker/patches/cron_off_gate.py /opt/hermes/tools/cron_off_gate.py
COPY deploy/docker/patches/apply_cron_off_gate.py \
     deploy/docker/patches/verify_cron_off_gate.py \
     deploy/docker/patches/patchlib.py \
     /tmp/cron-off-gate/
RUN /opt/hermes/.venv/bin/python3 /tmp/cron-off-gate/apply_cron_off_gate.py /opt/hermes && \
    grep -q "from tools import cron_off_gate as _cron_off_gate" /opt/hermes/cron/jobs.py && \
    grep -q "if _cron_off_gate.scan_job(" /opt/hermes/cron/jobs.py && \
    grep -q "if _cron_off_gate.claim_refused(job, store=_cron_off_gate_store()):" /opt/hermes/cron/jobs.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/cron-off-gate/verify_cron_off_gate.py && \
    rm -rf /tmp/cron-off-gate

# Licensing: Hermes' external command scanner is not run, shipped or fetched.
# Upstream's tools/tirith_security.py spawns a third-party AGPL binary before
# each terminal command and downloads the latest release into every profile's
# $HERMES_HOME/bin when PATH holds none. The stand-in replaces that module, so
# the image has no downloader and every caller gets the verdict upstream gives
# with the scan off. The cron risk gate's RUN below checks the replacement took.
# See the module docstring in deploy/docker/patches/no_external_scanner.py.
COPY --chmod=0644 deploy/docker/patches/no_external_scanner.py /opt/hermes/tools/tirith_security.py

# Cron: a run directory per agent run (gke-labs/kube-agents#2989). A job with
# no workdir (all of ours) started its terminal in the sandbox's unwritable
# login home, so a run that needed scratch made its own on the shared volume,
# the profile home among it, where it stayed and became a later run's input. The patch
# records <hermes home>/cron/runs/<job>_<execution> as the run's tool-layer cwd;
# the session cwd, and so context-file loading, is unchanged, and script jobs
# keep their cwd. kanban_workspace_gc.py prunes old run directories.
#
# Shares the block: per-job turn budget (gke-labs/kube-agents#1947). The
# scheduler read a run's iteration cap from the profile's agent.max_turns alone,
# so the 250 the fleet audits need reached every kanban worker spawned under the
# platform profile. The patch reads a roster entry's own `max_turns` first
# (mirroring NousResearch/hermes-agent#134059); the audits carry 250 and the
# profile default drops to 150. Same staging directory, one COPY and one RUN,
# for the layer budget at the top of this file.
COPY deploy/docker/patches/apply_cron_run_workdir.py \
     deploy/docker/patches/verify_cron_run_workdir.py \
     deploy/docker/patches/apply_cron_job_max_turns.py \
     deploy/docker/patches/verify_cron_job_max_turns.py \
     deploy/docker/patches/patchlib.py \
     /tmp/cron-run-workdir/
RUN /opt/hermes/.venv/bin/python3 /tmp/cron-run-workdir/apply_cron_run_workdir.py /opt/hermes && \
    grep -q "kube-agents patch: cron run workdir" /opt/hermes/cron/scheduler.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/cron-run-workdir/verify_cron_run_workdir.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/cron-run-workdir/apply_cron_job_max_turns.py /opt/hermes && \
    grep -q "kube-agents patch: per-job turn budget" /opt/hermes/cron/scheduler.py && \
    /opt/hermes/.venv/bin/python3 /tmp/cron-run-workdir/verify_cron_job_max_turns.py /opt/hermes && \
    rm -rf /tmp/cron-run-workdir

# Security: cron risk gate, execute_code refuse, and content checks (THREAT-002).
# The same RUN proves the scanner stand-in above is the module Hermes imports
# and that the module holds no download or spawn. The platform stage checks
# that PATH resolves no scanner binary in the finished image.
COPY --chmod=0644 agents/platform/scripts/command_policy.py \
     deploy/docker/patches/cron_risk_gate.py \
     /opt/hermes/tools/
COPY deploy/docker/patches/apply_cron_risk_gate.py \
     deploy/docker/patches/verify_cron_risk_gate.py \
     deploy/docker/patches/patchlib.py \
     /tmp/cron-risk-gate/
RUN /opt/hermes/.venv/bin/python3 /tmp/cron-risk-gate/apply_cron_risk_gate.py /opt/hermes && \
    grep -q "from tools.cron_risk_gate import" /opt/hermes/tools/approval.py && \
    grep -q "cron_execute_code_block" /opt/hermes/tools/approval.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/cron-risk-gate/verify_cron_risk_gate.py && \
    /opt/hermes/.venv/bin/python3 -c "from tools import tirith_security as s; assert s.ensure_installed() is None and not s.is_platform_supported() and s.check_command_security('x')['action'] == s.ACTION_ALLOW" && \
    ! grep -rqE 'releases/(latest/)?download|urlopen|subprocess' /opt/hermes/tools/tirith_security.py && \
    rm -rf /tmp/cron-risk-gate

# Cron delivery: `deliver: "chat"` hands a job's finished report to the Chat
# Agent instead of posting it, so the finding lands in a thread that can answer
# "why does that matter?".
# Upstream resolves `deliver` to a chat platform and sends. On this install that
# is where a watchdog's report goes to die: profile_cron_tick.py can only hand a
# child profile the Slack home channel, so on Google Chat `deliver: "all"`
# expands to an empty target list and the run records "no delivery target
# resolved" while posting nowhere. Even where it does post, the report arrives
# from a process that has exited -- the Chat Agent, which is who the user
# replies to, never saw it.
# A delivery MODE rather than a line in every job's prompt, because the prompt
# only reaches jobs shipped in this image. A job the user asks for at runtime is
# created through cronjob(action='create') and carries no such contract, which
# is the case this has to cover: `deliver` is a field every creation path can
# set, including the model's own tool call.
# NOT a patch. Upstream already routes `deliver=<name>` through the platform
# registry, and cron/scheduler_delivery.py::_plugin_cron_env_var says in its own words
# that a plugin setting `cron_deliver_env_var` gets "cron delivery support
# without editing this module". So this is a bundled platform plugin, dropped
# into plugins/platforms/ where Hermes auto-registers it: zero lines of the
# Hermes tree are modified and there is no anchor to go stale.
# What replaces the patch's build-time failure is verify_chat_relay.py. The
# plugin depends on a handful of upstream behaviours and every one of them
# fails QUIETLY -- a watchdog that reports nothing looks exactly like a watchdog
# with nothing to report -- so the verifier drives the real _deliver_result
# against a loopback stand-in for the Session KV server and asserts on what
# crossed the wire. Its own docstring enumerates them.
# See the module docstring in deploy/docker/plugins/chat/adapter.py.
#
# The verifier rides in on the plugin's own COPY and is deleted by the RUN that
# executes it, rather than being staged into /tmp of its own: one COPY for the
# four, not two for three and one, because `platform` builds FROM this chain
# and the budget at the top of this file is the binding constraint. It
# resolves the plugin through `os.getcwd()`, so /opt/hermes is still the cwd it
# needs and nothing about the check changes -- only where the file sits for the
# one layer it exists.
COPY --chmod=0644 deploy/docker/plugins/chat/plugin.yaml \
     deploy/docker/plugins/chat/__init__.py \
     deploy/docker/plugins/chat/adapter.py \
     deploy/docker/plugins/verify_chat_relay.py \
     /opt/hermes/plugins/platforms/chat/
RUN cd /opt/hermes && \
    /opt/hermes/.venv/bin/python3 plugins/platforms/chat/verify_chat_relay.py && \
    rm -f plugins/platforms/chat/verify_chat_relay.py

# One patch for the kanban notifier's terminal-event path, because clipping the
# handoff, delivering `result`, and deciding whether to wake the creator are
# three edits to the same few lines of what is now
# gateway/kanban_watchers_notifier.py. One applier owns all six anchors in
# that file -- the handoff, the wake set, the incident row (which shared the
# wake anchor until upstream split the per-event send loop from the wake step),
# the completion message, the wake step's outcome, and the blocked-card wake
# reason -- plus an unchanged pin on the `self.platform_str` binding the
# completion message reads, so an upstream edit that breaks one fails one build
# step that names it.
#   * Clip: upstream hard-slices the handoff at 200/160 characters and discards
#     every line after the first, which delivered a severed GitHub link -- a
#     ledger URL cut to ".../is" -- on 2026-08-03. Both slices are swapped for a
#     whitespace-boundary clip, so a URL survives whole or is dropped, never
#     truncated into a dead link.
#   * Deliver: `result` goes into the completion message the notifier already
#     builds -- one send, inheriting the existing failure counter, cursor
#     rewind, and subscription-drop machinery. It REPLACES the handoff rather
#     than appending to it, because in the branch with no event summary the
#     handoff is itself a 1200-character clip of `result`, and appending sent
#     the opening of a report and then the report.
#   * Wake: on a terminal event the notifier both sends the worker's summary to
#     the thread AND injects a synthetic message that costs the creator a full
#     model turn, which re-reads the card and paraphrases a message the user is
#     already looking at. Measured at 5.9s and 32,460 input tokens on task
#     t_c31a1f00. Upstream hardcodes the wake set with no config key; this makes
#     it read kanban.wake_on_events, defaulting to the upstream tuple. The
#     narrowing is scoped to push-capable adapters: where the notifier skips its
#     own send(), the wake is the delivery rather than a duplicate of it.
#   * Record: the wake was doing two jobs and only one was redundant. It told
#     the user (already done by the send above) and it told the AGENT -- the
#     synthetic message was the only thing that ever entered the creator's
#     transcript to say the card had finished. Dropping it left the front door
#     with `subscribed: true` as the last thing it knew, so on task t_a8f58a2a
#     it promised results that had been on screen for 106 seconds and the user
#     waited 9m46s. A one-shot note is parked on the creator's session state
#     instead, riding the next user message's api_content sidecar: no model
#     turn, ~70 tokens, no new config key -- it fires only where
#     kanban.wake_on_events suppressed a wake.
#   * Quiet (KAGE_SLACK_UX, Slack only; flag off is upstream's text): the
#     completion message drops its `done` head line, and a failure line the
#     creator's wake will explain is held rather than posted. The wake step
#     drops it once the wake is admitted for its kind, and posts it if the wake
#     raises or never asked for the kind, so a failed wake does not by itself
#     leave the failure untold (the module's section 6 lists what still does).
#   * Block reason: upstream's `build_wake_text` drops the `reason` payload of
#     `blocked` and `block_loop_detected` events, so non-push adapters (such as
#     `api_server` / Web Console) received a blocked notification with no
#     explanation. `append_block_reason` appends `\nReason: <reason>` (clipped
#     with `clip_handoff` at 800 chars, keeping the start) ahead of the wake
#     guidance footer.
#
# The wake edit is now three greps rather than one because v2026.8.13 gave the
# subscription its own `delivery_mode`, so the patched line is a parenthesized
# `_wake_kinds_for(...) if self.wake_agent else set()` and one grep no longer
# spans it. All three needles are text the applier itself emits, so -- like the
# signature grep above -- they pin that the edit landed in the shape expected,
# not that upstream still writes `wake_agent`. They cannot fail independently of
# the applier: WAKE_ANCHOR carries `if self.wake_agent` too, so upstream
# dropping the per-subscription gate fails the substitution first.
#
# The pin on upstream is in verify_kanban_notifier.py, which asserts
# `self.send_passive = mode != "wake"` is still in the notifier's own source
# (_KanbanNotification's constructor). That string belongs to upstream and no
# applier writes it, so a rename is caught there -- before the patched line
# reaches a notifier tick and raises AttributeError. The applier pins
# `self.platform_str`'s binding the same way, as an anchor substituted
# unchanged.
#
# The first of those greps carries `passive_delivered=self.send_passive` rather
# than stopping at `adapter=self.adapter`, and the argument is not cosmetic: it
# is the whole difference between narrowing a wake that duplicates a text ping
# and narrowing one that IS the delivery. `delivery_mode="wake"` skips the ping
# on a push adapter, so a gate satisfied by `adapter=self.adapter` alone would
# pass on a build that drops completions for every wake-only subscriber.
#
# The anchors prove only that the text landed, and every way the wake half can
# go wrong is silent: it fails towards upstream, so a moved hermes_cli.config, a
# moved gateway.wake, or a DEFAULT_WAKE_KINDS whitelist that fell behind the
# notifier all look exactly like an operator who never set the key.
# verify_kanban_notifier.py therefore drives the patched runtime -- the real
# config loader, the real APIServerAdapter (the non-push adapter the carve-out
# exists for), and the notifier's own list of describable kinds -- rather than
# hand-rolled stand-ins. The marker is worse again -- it writes into gateway
# session state that nothing else in the build reads back, so a note parked on a
# session id instead of a session key is a silent no-op -- so section 9 drives a
# real SessionStore, the real GatewayRunner sidecar-note methods, and the real
# consume_gateway_turn_context_notes the next turn calls.
# See the module docstring in deploy/docker/patches/kanban_notifier.py.
COPY deploy/docker/patches/kanban_notifier.py /opt/hermes/gateway/kanban_notifier.py
# Applier and verifier share one COPY into a directory: this stage is the base
# for `platform`, whose chain broke through Docker's layer-depth ceiling once
# already (build f9f1747c, 2026-08-07), so patches here do not each buy a layer.
COPY deploy/docker/patches/apply_kanban_notifier.py \
     deploy/docker/patches/verify_kanban_notifier.py \
     deploy/docker/patches/patchlib.py \
     /tmp/kanban-notifier/
RUN /opt/hermes/.venv/bin/python3 /tmp/kanban-notifier/apply_kanban_notifier.py /opt/hermes && \
    grep -q "wake_handoff = _clip_handoff(payload_summary)" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q "wake_handoff = _clip_handoff(n.task.result)" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q "handoff = _kanban_handoff_with_result(handoff, n.task)" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q "wake_handoff = _kanban_wake_handoff_with_result(wake_handoff, handoff, n)" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'self.d["events"], adapter=self.adapter, passive_delivered=self.send_passive' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'if self.wake_agent' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'wake_configured=self.wake_agent,' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q "_kanban_note_suppressed(" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF '_kanban_store_incident(ev, self.task, self.sub, posted=self.send_passive)' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'return _kanban_completion_text(n.head, n.title, handoff, n.platform_str)' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF '_kanban_tell_unexplained(self.runner, self.adapter, self.sub, set(), self._owner_scope)' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 -c "\
import sys; from gateway.kanban_notifier import DEFAULT_WAKE_KINDS; \
sys.exit('heartbeat is in DEFAULT_WAKE_KINDS: every mid-run progress note would wake the card creator for a full LLM turn') if 'heartbeat' in DEFAULT_WAKE_KINDS else None" && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-notifier/verify_kanban_notifier.py && \
    rm -rf /tmp/kanban-notifier

# Slack: let bold and italic survive an inline code span in Block Kit output.
# `_inline_elements` tokenized inline code by *splitting* the run on it and
# handing each gap to the emphasis scan separately, so a `**` that opened before
# a code span and closed after it could never pair -- both delimiters reached
# Slack as literal asterisks. Card t_549d081c posted
# "**`adam-new-cluster`** (us-east4) -> ..." into a user's thread that way. Only
# the rich_text path is affected (list items, quotes, table cells): section
# blocks go through the adapter's format_message, which protects inline code
# before converting bold, so the identical markdown rendered correctly in a
# paragraph and wrongly in a list item.
#
# A grep guard cannot catch this class of bug. All four anchors can match and
# the renderer still emit a literal "**" -- a sentinel that is never restored, a
# style dict that comes back empty, an emphasis rule that stops pairing across
# the mask -- and every one of those failures looks exactly like a report that
# happened to contain no bolded code. verify_slack_code_emphasis.py therefore
# drives the real patched render_blocks over the reported line and asserts on
# the elements it returns.
# See the module docstring in deploy/docker/patches/apply_slack_code_emphasis.py.
#
# Slack agent view, behind KAGE_SLACK_UX (on unless set off; off leaves the file
# behaving as upstream). With it on, --agent-view describes the app by its
# --name. This step does not patch Hermes' own Slack adapter; the A2A gateway
# sets the suggested prompts. The default
# stays assistant view: agent view is one-way in Slack. Runs after the
# reactions-scope patch below because both edit slack_cli.py; the verifier
# drives the real manifest command with the flag off and on.
# Rides this COPY and RUN too.
# See the module docstring in deploy/docker/patches/apply_slack_agent_view.py.
#
# Slack: ask for the reactions scope the adapter already spends. `hermes slack
# manifest` is the only description of the Slack app an installer ever writes --
# the operator pastes that JSON in and clicks Save -- and its bot_scopes list
# grants reactions:read and stops. The adapter calls reactions.add from two
# sites (eyes on pickup, white_check_mark or x on the outcome) and
# reactions.remove once, all through its one _react(..., remove=) helper and
# all needing reactions:write, so Slack answers every one missing_scope
# and no kube-agents install has ever shown a reaction. The manifest is
# self-inconsistent rather than merely short: it already subscribes to
# reaction_added and reaction_removed, so the app it describes is built to hear
# reactions and not to make any.
#
# Nothing surfaces the failure. _react swallows every exception at debug level
# and its docstring names this exact case ("Failures (already reacted, missing
# scope) are debug-logged only"); _add_reaction/_remove_reaction are one-line
# wrappers over it, neither processing hook reads the False it returns, and
# the turn otherwise succeeds -- a dead feature is indistinguishable from a
# slow agent. SLACK_REACTIONS defaults to true, so it is enabled everywhere and
# works nowhere.
#
# A grep guard is not enough on its own here either. _build_full_manifest
# appends to bot_scopes on two of its three messaging_experience branches and
# sorts before emitting, so the element being in the source says nothing about
# the JSON that gets pasted. verify_slack_reactions_scope.py calls the real
# function once per branch and reads the scope out of the manifest it returns,
# and fails the build the other way too -- if upstream drops the reaction calls,
# the patch is widening the app's permissions for nothing.
#
# Rides this COPY and RUN too: this stage is the base for `platform`, the
# deepest chain shipped, so a patch here does not spend a layer of its own.
# See the module docstring in
# deploy/docker/patches/apply_slack_reactions_scope.py.
#
# Slack: with KAGE_SLACK_UX on, react to each ask with its kind (mag, globe,
# arrow_up, moneybag, shield, hammer_and_wrench, clipboard, rotating_light or
# eyes) until its answer posts -- for delegated work, the final answer rather
# than the acknowledgement -- with double_vertical_bar while a card waits on
# the user and x left on work that failed; nothing is left on work that
# succeeded. A removal the credential proxy refuses leaves the reaction on and
# is logged. gateway/slack_ux_reactions.py holds the rules and the kanban
# notifier calls it; no patch wires it into Hermes' own Slack adapter, since an
# operator install does not run it. slack_presenter.py is staged here only so the
# verifier can import it; the image ships it under /opt/defaults/scripts. Also
# rides this COPY and RUN. See deploy/docker/patches/slack_ux_reactions.py.
#
# Slack: with KAGE_SLACK_UX on, send agents.sessions.setStatus the enum it
# accepts (processing/suspended/closed) instead of Hermes's free-text phrase,
# which it refuses on every call; title a channel thread's session after its
# first ask; and show a thread's delegated cards as one plan message with a row
# per card, edited in place. kanban_progress_lines calls
# gateway/slack_ux_status.py for a Slack card; no patch wires it into Hermes'
# own Slack adapter. slack_status.py is staged for the verifier as
# slack_presenter.py is. Also rides this COPY and RUN. See
# deploy/docker/patches/slack_ux_status.py.
#
# Slack: with KAGE_SLACK_UX on, a click on one of our choice buttons runs as the
# clicker's own reply in the thread, the clicked message rewritten to name who
# chose what; it passes the
# same authorization as a typed message. gateway/slack_ux_clicks.py holds those
# rules; no patch wires it into Hermes' own Slack adapter, so nothing registers
# its listeners. Also rides this COPY and RUN. See deploy/docker/patches/slack_ux_clicks.py.
#
# Slack: with KAGE_SLACK_UX on, a PR a card opened (or a GitLab merge request,
# on gitlab.com or on the host of a GitLab entry in managed_repos) and a question
# a card is blocked on (kind needs_input) each post as a message of their own,
# with url or choice buttons. kanban_progress_lines calls gateway/slack_ux_moments.py,
# and the notifier's wake notes a posted question so the Planning Agent does not
# ask it again (apply_slack_ux_moments.py; the wake is unchanged with the flag
# off). slack_moments.py is staged for the verifier as slack_presenter.py is;
# gitops_workspace.py and repo_ref.py are not, so the verifier runs the
# gitlab.com-only path, with no self-managed hosts read.
# Also rides this COPY and RUN. See deploy/docker/patches/slack_ux_moments.py.
#
# Slack: with KAGE_SLACK_UX on, an incident's triage report edits its alert in
# place into the headline, one button per option and the report folded, instead
# of replying under it. The kanban notifier's deliver call gets the adapter
# gateway/slack_ux_incident.py returns, which is the notifier's own with the
# flag off. Anchors on apply_kanban_progress_lines' call above. Also rides this
# COPY and RUN. See deploy/docker/patches/slack_ux_incident.py.
# Same flag: a finished card's answer posts as its first sentence in bold and
# the rest in a collapsed "why" fold. gateway/slack_ux_answer.py's adapter sits
# inside the incident one, so it anchors on that patch's line and applies
# after it. Also rides this COPY and RUN. See
# deploy/docker/patches/slack_ux_answer.py.
# Slack: with KAGE_SLACK_UX on, the Planning Agent's reply to a blocked or failed
# card's wake is drawn with its first sentence in bold and its closing question,
# when it has one, as a choice button. The wake marks the thread, the wake's turn
# claims the mark when it starts (_process_message_background, or the queued
# follow-up), its final send carries the claim, the chat.notify stand-in lays it
# out, and a user's turn starting after the mark clears it (apply_slack_ux_failure.py; runs
# after apply_slack_ux_moments.py, whose wake line it follows). Also rides this COPY and RUN. See deploy/docker/patches/slack_ux_failure.py.
# Same flag, same block: gateway/slack_boilerplate.py keeps Hermes' own
# boilerplate off Slack -- the cron wrapper (other targets, and the Chat relay
# that routes on it, keep it), the opt-in heartbeat's tool trace (generic
# phrase instead), the back-online notices, session-database warnings and
# busy-input hint (not sent), and the steer and auth failure replies (replaced
# where the turn runner builds them; on an operator install that is a card
# wake's turn, not a user's own turn, which the API server words itself). This
# patch does not touch Hermes' own SlackAdapter: an operator install does not
# run it, so Hermes' other system replies keep upstream's wording. See
# deploy/docker/patches/slack_boilerplate.py.
# Slack thread context, whatever the flag: a thread root the bot posted itself is
# labelled "[thread parent, posted by you earlier]" instead of reading as a
# person's message, and every context block says it is conversation, not observed
# cluster state. Without it a sample report the bot once posted read as real, and
# a "fix the first one" under it filed a fix for a workload that never existed
# (#3080). verify_slack_thread_provenance.py runs the shipped methods over that
# thread. See deploy/docker/patches/apply_slack_thread_provenance.py.
COPY deploy/docker/patches/apply_slack_code_emphasis.py \
     deploy/docker/patches/verify_slack_code_emphasis.py \
     deploy/docker/patches/apply_api_platform_hint.py \
     deploy/docker/patches/apply_slack_reactions_scope.py \
     deploy/docker/patches/verify_slack_reactions_scope.py \
     deploy/docker/patches/verify_slack_ux_reactions.py \
     deploy/docker/patches/slack_ux_reactions.py \
     deploy/docker/patches/verify_slack_ux_status.py \
     deploy/docker/patches/slack_ux_status.py \
     deploy/docker/patches/verify_slack_ux_clicks.py \
     deploy/docker/patches/slack_ux_clicks.py \
     deploy/docker/patches/apply_slack_ux_moments.py \
     deploy/docker/patches/verify_slack_ux_moments.py \
     deploy/docker/patches/slack_ux_moments.py \
     deploy/docker/patches/apply_slack_ux_incident.py \
     deploy/docker/patches/verify_slack_ux_incident.py \
     deploy/docker/patches/slack_ux_incident.py \
     deploy/docker/patches/apply_slack_ux_answer.py \
     deploy/docker/patches/verify_slack_ux_answer.py \
     deploy/docker/patches/slack_ux_answer.py \
     deploy/docker/patches/apply_slack_ux_failure.py \
     deploy/docker/patches/verify_slack_ux_failure.py \
     deploy/docker/patches/slack_ux_failure.py \
     deploy/docker/patches/verify_kanban_progress_lines.py \
     deploy/docker/patches/apply_slack_boilerplate.py \
     deploy/docker/patches/verify_slack_boilerplate.py \
     deploy/docker/patches/slack_boilerplate.py \
     deploy/docker/patches/apply_chat_turn_metrics.py \
     deploy/docker/patches/verify_chat_turn_metrics.py \
     deploy/docker/patches/chat_turn_metrics.py \
     deploy/docker/patches/apply_kanban_dispatch_failures.py \
     deploy/docker/patches/verify_kanban_dispatch_failures.py \
     deploy/docker/patches/kanban_dispatch_failures.py \
     agents/platform/scripts/slack_presenter.py \
     agents/platform/scripts/slack_status.py \
     agents/platform/scripts/slack_moments.py \
     deploy/docker/patches/patchlib.py \
     deploy/docker/patches/apply_slack_agent_view.py \
     deploy/docker/patches/verify_slack_agent_view.py \
     deploy/docker/patches/apply_slack_thread_provenance.py \
     deploy/docker/patches/verify_slack_thread_provenance.py \
     /tmp/message-surface/
RUN /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_code_emphasis.py /opt/hermes && \
    grep -q "_CODE_SENTINEL_RE" /opt/hermes/plugins/platforms/slack/block_kit.py && \
    ! grep -q "inline code is opaque" /opt/hermes/plugins/platforms/slack/block_kit.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_api_platform_hint.py /opt/hermes && \
    grep -qF "kube-agents chat gateway" /opt/hermes/agent/prompt_builder.py && \
    ! grep -qF "assume plain text" /opt/hermes/agent/prompt_builder.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_reactions_scope.py /opt/hermes && \
    grep -qF '"reactions:write"' /opt/hermes/hermes_cli/slack_cli.py && \
    install -m 0644 /tmp/message-surface/slack_ux_reactions.py /opt/hermes/gateway/slack_ux_reactions.py && \
    install -m 0644 /tmp/message-surface/slack_ux_status.py /opt/hermes/gateway/slack_ux_status.py && \
    install -m 0644 /tmp/message-surface/slack_ux_clicks.py /opt/hermes/gateway/slack_ux_clicks.py && \
    install -m 0644 /tmp/message-surface/slack_ux_moments.py /opt/hermes/gateway/slack_ux_moments.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_ux_moments.py /opt/hermes && \
    grep -qF "_kage_moments_wake_text(" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    install -m 0644 /tmp/message-surface/slack_ux_incident.py /opt/hermes/gateway/slack_ux_incident.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_ux_incident.py /opt/hermes && \
    grep -qF "_kage_slack_incident.adapter_for(" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    install -m 0644 /tmp/message-surface/slack_ux_answer.py /opt/hermes/gateway/slack_ux_answer.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_ux_answer.py /opt/hermes && \
    grep -qF "_kage_slack_answer.adapter_for(" /opt/hermes/gateway/kanban_watchers_notifier.py && \
    install -m 0644 /tmp/message-surface/slack_ux_failure.py /opt/hermes/gateway/slack_ux_failure.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_ux_failure.py /opt/hermes && \
    install -m 0644 /tmp/message-surface/slack_boilerplate.py /opt/hermes/gateway/slack_boilerplate.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_boilerplate.py /opt/hermes && \
    grep -qF "_kage_slack_boilerplate.cron_delivery_text" /opt/hermes/cron/scheduler_delivery.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_thread_provenance.py /opt/hermes && \
    grep -qF "kube-agents patch: thread-context provenance" /opt/hermes/plugins/platforms/slack/adapter.py && \
    install -m 0644 /tmp/message-surface/chat_turn_metrics.py /opt/hermes/gateway/chat_turn_metrics.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_chat_turn_metrics.py /opt/hermes && \
    grep -qF "_kage_chat_turn_metrics.record_turn_error(source)" /opt/hermes/gateway/run_turn.py && \
    grep -qF "_kage_chat_turn_metrics.record_turn_error(ctx.source)" /opt/hermes/gateway/run_turn_runner.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_chat_turn_metrics.py /opt/hermes && \
    install -m 0644 /tmp/message-surface/kanban_dispatch_failures.py /opt/hermes/gateway/kanban_dispatch_failures.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_kanban_dispatch_failures.py /opt/hermes && \
    grep -qF "_kage_dispatch_failures.record_tick(slug, exc)" /opt/hermes/gateway/kanban_watchers_dispatcher.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_kanban_dispatch_failures.py /opt/hermes && \
    cd /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/apply_slack_agent_view.py /opt/hermes && \
    grep -qF "def _kage_slack_ux_on(" /opt/hermes/hermes_cli/slack_cli.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_agent_view.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_code_emphasis.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_reactions_scope.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_ux_reactions.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_ux_status.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_ux_clicks.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_ux_moments.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_ux_incident.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_ux_answer.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_ux_failure.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_kanban_progress_lines.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_boilerplate.py && \
    /opt/hermes/.venv/bin/python3 /tmp/message-surface/verify_slack_thread_provenance.py /opt/hermes && \
    rm -rf /tmp/message-surface

# Perf: hide worker-only kanban tools from orchestrator profiles. Upstream gates
# every lifecycle tool with _check_kanban_mode, which is true for any profile
# carrying the kanban toolset — so the Chat Agent front door is shipped
# kanban_complete/block/heartbeat/link/attach* on every call despite SOUL.md
# §1.5 forbidding it from calling them. Hermes has no per-tool denylist, so the
# 10,041 characters (~2,510 tokens) of schema cannot be dropped by config.
#
# The gate is also closed for a delegate_task child, which runs in its parent's
# own process and inherits its HERMES_KANBAN_TASK: upstream's two kanban gates
# both draw that line, and a gate that read the env var alone was the only one
# in the file that called a child a worker. Since v2026.9.14 upstream registers
# the kanban tools from one _TOOLS table in a single loop, so the patch is one
# _gate override inside that loop rather than a check_fn= per tool. The grep
# proves the override landed;
# verify_kanban_worker_tools.py proves the gate answers correctly against the
# real agent.delegation_context and that the schemas actually disappear.
# See the module docstring in deploy/docker/patches/kanban_worker_tools.py.
# The three ownership predicates -- dispatcher worker, delegate_task child, cron
# run -- shared with hermes_cli/kanban_guardrail_exit.py further down, which asks
# the same two questions with the opposite `on_unknown`. Landed in this block
# because it is the first that needs it; the guardrail block imports the same
# tools.kanban_ownership and adds no COPY of its own.
COPY deploy/docker/patches/kanban_worker_tools.py \
     deploy/docker/patches/kanban_ownership.py \
     /opt/hermes/tools/
# Also staged next to the applier: it imports WORKER_ONLY_TOOLS from
# kanban_worker_tools, which imports kanban_ownership, and only the script's own
# directory is on sys.path.
COPY deploy/docker/patches/kanban_worker_tools.py \
     deploy/docker/patches/kanban_ownership.py \
     deploy/docker/patches/apply_kanban_worker_tools.py \
     deploy/docker/patches/verify_kanban_worker_tools.py \
     deploy/docker/patches/patchlib.py \
     /tmp/kanban-worker-tools/
RUN /opt/hermes/.venv/bin/python3 /tmp/kanban-worker-tools/apply_kanban_worker_tools.py /opt/hermes && \
    test "$(grep -c '_gate = _check_kanban_worker_mode' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    grep -q 'no_cache_check_fn(_check_kanban_worker_mode)' /opt/hermes/tools/kanban_tools.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/kanban-worker-tools/verify_kanban_worker_tools.py && \
    rm -rf /tmp/kanban-worker-tools

# Hotfix: make a card's answer reach the person who asked for it. On 2026-08-07
# a user asked which cron jobs were enabled; three cards ran, all closed `done`,
# and the list never arrived. The board shows why: `tasks.result IS NULL` on all
# three. The workers built the catalogue, printed it to their own stdout, and
# dropped it at the kanban_complete call -- because upstream's schema calls
# `result` a "Short result log line (legacy field)... Use ``summary`` instead"
# and accepts `summary or result`, while the kernel stores the chat line as
# `(summary or result).strip().splitlines()[0][:400]` (`_completed_event_payload`
# via `_first_line`). So the only field that
# can carry a report is marked legacy, the field the model is steered to holds
# one line of 400 characters, and nothing posts `result` to chat at all.
#
# Applied after the patches above so it composes with them rather than
# competing for the same lines (later kanban blocks in this file follow it),
# and deterministic -- it does not try to classify a card as
# "asked for information", because every card has an answer.
#   * kanban_result_required: rewrites the schema wording and requires `result`.
#     Refuses a card once, remembers that refusal for NUDGE_TTL_SECONDS (15
#     minutes, the dispatcher's claim TTL), and lets the retry through --
#     promoting `summary` into `result` -- so the gate can never wedge a card
#     shut. The memory expires rather than lasting for the process's life: a
#     refusal older than the claim belongs to a run that is already gone, and
#     the fresh worker now holding that card has not been nudged yet.
#   * kanban_report_format (added 2026-08-08): says what a report should look
#     like, and measures. Requiring `result` got the answer into chat; it did
#     not make two answers to the same question look alike. A fan-out of four
#     near-identical sleep cards produced four formats, two of which a human
#     read as wrong -- an `#` H1 duplicating the card title the message already
#     shows, and a banner over a bare list. All four were valid Markdown, so the
#     Block Kit renderer was working; nothing had ever told the worker a shape.
#     The stanza now travels in the card body at kanban_create, where it
#     competes with the task text instead of losing to it from the persona.
#     Shape is asked for, never enforced: this module also backed a refusal in
#     kanban_complete from 2026-08-08 to 2026-08-11, and it was removed because
#     it could lose a complete report but could not guarantee a well-formed one
#     -- the retry skipped the check and stored the same ugly copy. What is left
#     is a two-level log on the delivery path. See that module's docstring.
#   * kanban_verified_claims: kanban_complete takes `verified_claims`, each a
#     claim with the command and output excerpt that prove it. The terminal
#     result path records each call of the card, and the gate refuses a claim
#     whose command did not run in the card or whose excerpt is not in its
#     output, once, then drops it on the retry. Accepted claims are appended to
#     `result` as an evidence section. A card's claim also passes when it
#     matches one the gate accepted on a card it created.
#   * kanban_rightsizing_checks: a second rule in that gate. kanban_complete
#     takes `rightsizing`, one entry per workload with its dependency kind and
#     the five checks, required on a card whose body names the
#     gke-rightsizing-checks skill and refused once when missing or invalid.
#     A Platform card whose request asks to cut requests or limits, and that
#     created no card, is refused once when it passed no entries.
#     The gate renders a card's entries, and its settled descendants', in
#     `result` before any evidence section, so a summary cannot drop one.
# Getting that answer into the chat message is the other half of the fix and
# belongs to the kanban_notifier patch above; verify_kanban_result.py still owns
# the seam, replaying a real refusal through the real gate and into the real
# delivery path.
#
# All three patches ship in ONE COPY pair + ONE RUN, and the four COPY lines this
# block used to have are now two: this stage is the base for `platform`, whose
# chain has hit Docker's layer-depth ceiling once already (build f9f1747c,
# 2026-08-07), so the report-format patch is added at no layer cost rather than
# buying a block of its own. The guarantees are unchanged -- same appliers, same
# grep guards, same behavioural verifies.
#
# Order within the RUN is a requirement, not a preference: all three appliers
# rewrite tools/kanban_tools.py, and the verify scripts drive the completion
# path, so they can only run once ALL the patches are in. The COPY puts the
# modules in /opt/hermes/tools first; report-format is applied first so a
# failure in the smaller, newer patch is not reported as a failure of the older
# one, and verified-claims last, since it inserts after the result gate's lines.
# verify_kanban_verified_claims.py creates platform cards from inside a platform
# card, so this RUN must also precede the kanban_self_copy applier (which
# refuses such a card) and the kanban_children_settled applier (whose create
# hook records the child itself).
# See the module docstrings in deploy/docker/patches/kanban_result_required.py,
# deploy/docker/patches/kanban_report_format.py and
# deploy/docker/patches/kanban_verified_claims.py.
COPY deploy/docker/patches/kanban_result_required.py \
     deploy/docker/patches/kanban_report_format.py \
     deploy/docker/patches/kanban_verified_claims.py \
     deploy/docker/patches/kanban_rightsizing_checks.py \
     /opt/hermes/tools/
# The first two appliers import their anchors from their modules, and only the
# script's own directory is on sys.path -- hence the second copy of those two
# modules alongside them. apply_kanban_verified_claims.py imports nothing from
# its module, so it has no copy there.
COPY deploy/docker/patches/apply_kanban_result_required.py \
     deploy/docker/patches/verify_kanban_result.py \
     deploy/docker/patches/apply_kanban_report_format.py \
     deploy/docker/patches/verify_kanban_report_format.py \
     deploy/docker/patches/apply_kanban_verified_claims.py \
     deploy/docker/patches/verify_kanban_verified_claims.py \
     deploy/docker/patches/apply_kanban_rightsizing_checks.py \
     deploy/docker/patches/kanban_result_required.py \
     deploy/docker/patches/kanban_report_format.py \
     deploy/docker/patches/patchlib.py \
     /tmp/kanban-result/
RUN /opt/hermes/.venv/bin/python3 /tmp/kanban-result/apply_kanban_report_format.py /opt/hermes && \
    grep -qF 'body=_with_report_format(args.get("body")),' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_report_format import" /opt/hermes/tools/kanban_tools.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-result/apply_kanban_result_required.py /opt/hermes && \
    grep -q "_result_err, result = _require_result(tid, summary, result)" /opt/hermes/tools/kanban_tools.py && \
    grep -q "_apply_result_schema(KANBAN_COMPLETE_SCHEMA)" /opt/hermes/tools/kanban_tools.py && \
    ! grep -q "provide at least one of: summary (preferred), result" /opt/hermes/tools/kanban_tools.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-result/apply_kanban_verified_claims.py /opt/hermes && \
    grep -q "_apply_verified_claims_schema(KANBAN_COMPLETE_SCHEMA)" /opt/hermes/tools/kanban_tools.py && \
    grep -q "record_terminal_call(command, returncode, output)" /opt/hermes/tools/terminal_tool_result.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-result/apply_kanban_rightsizing_checks.py /opt/hermes && \
    grep -q "^from tools import kanban_rightsizing_checks as _kanban_rightsizing_checks" /opt/hermes/tools/kanban_tools.py && \
    cd /opt/hermes && \
    /opt/hermes/.venv/bin/python3 -c "from tools import kanban_verified_claims as g, kanban_rightsizing_checks as r; assert r.rightsizing_rule in g.RULES" && \
    grep -q "^_kanban_rightsizing_checks.apply_schema(KANBAN_COMPLETE_SCHEMA)" /opt/hermes/tools/kanban_tools.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-result/verify_kanban_result.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-result/verify_kanban_report_format.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-result/verify_kanban_verified_claims.py && \
    rm -rf /tmp/kanban-result

# Hotfix: three kanban scheduler faults, all measured on the cluster 2026-08-07,
# all in what is now `hermes_cli/kanban_db.py` plus its `kanban_db_dispatch.py`
# split. One patch, because three appliers rewriting the same source could not
# see each other's anchors and their ordering lived in a comment rather than in
# a constraint.
#
#   * Self-parenting deadlock. `task_links` is a predecessor edge, so a card
#     that creates work with `parents=[<itself>]` and then blocks on it can
#     never be satisfied -- claim_task refuses the children until the parent is
#     done, and the parent is waiting on them. Worse, a `dependency` block
#     routes to `todo` rather than `blocked`, which skips the block-recurrence
#     loop breaker, so the parent respawned a full agent run every few seconds.
#     One worker escaped by shelling out to sqlite3 and closing three cards
#     `done` with a fabricated 27-character result. The patch inverts the
#     mis-directed edges at the block point, but only for children the blocking
#     card fanned out after it started running and is the last unfinished parent
#     of. A pipeline successor someone else planned predates the card's first
#     `claimed` event, so real pipelines and fan-ins are untouched.
#
#   * Claim tokens outlive the process that made them. `_claimer_id()` is
#     `hostname:pid`, and under Kubernetes hostname is the pod name --
#     pod-scoped, not restart-scoped. When the gateway took a SIGBUS (exit 135)
#     the replacement container kept the pod name, reset its PID namespace, and
#     adjudicated its predecessor's worker PIDs: six cards marked `crashed`.
#     `_error_fingerprint` then normalised the PID out of "pid <N> not alive",
#     so six independent crashes read as one systemic fault, which drops
#     failure_limit to 1 -- every one of them gave up on its first failure.
#     The fence narrows the liveness check to this exact process life and hands
#     back cards whose owner is provably gone, closing the 900s dark window a
#     rollout otherwise costs. The fence is what keeps a predecessor's workers
#     out of the fingerprint bucket, so `_error_fingerprint` itself is left
#     alone -- every message on that path is pid-prefixed, and dropping the
#     substitution gives each worker its own bucket, which the systemic
#     heuristic can then never fill.
#
#     A handed-back card is charged one failure against the dispatcher's own
#     retry budget *unless* the reclaim was infrastructure rather than fault.
#     Free reclaims across the board were a closed loop: a card that kills the
#     gateway is reclaimed by the replacement process, dispatched, and kills it
#     again, with nothing counting. Charging all of them was the opposite
#     failure: DEFAULT_FAILURE_LIMIT is 2 and nothing overrides it, so two
#     ordinary rollouts in a long-lived card's life parked it in `blocked`. The
#     discriminator charges unless the claim came from a *different* pod AND
#     predates this process's start -- the only combination that proves nobody
#     watched the owner die. Same pod is a container restart, which is exactly
#     the poison-card signature, and is still charged. The charge also runs
#     outside the fingerprint pass, so an in-place death releasing every
#     in-flight card at once still cannot collapse into one systemic verdict.
#
#   * The circuit breaker's trip does not survive the tick that wrote it.
#     `dispatch_once` calls `detect_crashed_workers` and then, a few lines
#     later, `recompute_ready`. Both decide whether a card is over its retry
#     budget, and they do not use the same threshold. `_record_task_failure`
#     persists `consecutive_failures = old + 1` -- the raw attempt count --
#     while the two callers that trip early pass a threshold the dispatcher
#     never sees: the clean-exit protocol-violation path adjudicates its own
#     streak and passes `force_trip=True`, and the systemic same-error path
#     passes `failure_limit=1`. `recompute_ready` re-derives the verdict from
#     the column alone against the dispatcher's limit (2), sees 1 < 2, flips the
#     card back to `ready` and emits `promoted`; the next lines of the same tick
#     claim and respawn it. The policy "stop after 3 protocol violations and
#     hand to a human" silently means 4. The fix stores the exhausted budget
#     rather than the raw attempt count, so the counter -- which stays the
#     single arbiter -- says what the trip decided. That matters more than it
#     sounds: the obvious alternative, having `recompute_ready` read the
#     `gave_up` event, was built and rejected because `assign_task` zeroes the
#     counter and emits `assigned`, not `unblocked`, so an event-stickiness
#     guard pins every reassigned card in `blocked` forever.
#
#     Two consequences operators need. `assign_task` to the SAME profile no
#     longer frees a tripped card -- it only zeroes the counter when the
#     assignee actually changes, which was survivable while a systemic trip
#     stored 1 (below the dispatcher's 2). Reassign elsewhere or
#     `hermes kanban unblock`. And the floor is `DEFAULT_FAILURE_LIMIT`, not the
#     configured limit, because `detect_crashed_workers` never sees the latter:
#     raise `kanban.failure_limit` above 2 and systemic trips become revertible
#     again, above 3 and protocol trips follow.
#
#   * A coordinator waiting on the work it fanned out is still `running`, so it
#     holds a `max_in_progress` slot its own children need, and two waiters
#     wedge the shipped cap of 2. Neither exit from `running` is open to it:
#     `kanban_complete` is refused by the children-settled guard and SOUL.md
#     forbids the dependency block. The patch discounts those cards inside
#     `count_running_tasks`, using the same settled test the guard uses so the
#     two never disagree. It reads a table a later build stage writes, so the
#     read fails open and the applier reconciles both names at import time
#     (issue #1252).
#
# All four are emergent scheduling behaviour rather than a bad string, so the
# anchors alone prove nothing: verify_kanban_scheduling.py replays every
# incident against a real board through the patched engine, and -- the part that
# actually earns its runtime -- asserts that `assign_task`, `unblock_task`,
# parent-dependency promotion and worker `kanban_block` stickiness all still
# behave exactly as they did before.
#
# The counted greps below are the floor's blast radius: exactly one trip UPDATE
# binds `persisted_failures` (v2026.9.14 merged the spawn-path and crash-path
# trips into one statement, so the two binds this used to count are one), and
# the two below-threshold UPDATEs still bind the raw `failures`, so a floor that
# leaked into a retry would show up as 2-and-1. The raw count is 1+1 rather
# than 2 because v2026.8.13 gave the below-threshold spawn path a leading
# `retry_status` bind -- it restores the phase it claimed from -- so the two
# below-threshold binds do not share a string. Counting them separately keeps
# both pinned; a single `-c` on the shorter text would have matched neither
# shape reliably.
#
# Must stay ahead of the kanban_wake_nudge block below, which anchors on
# `create_task`, `complete_task` and `unblock_task` in hermes_cli/kanban_db.py.
# The one anchor here in that file (`block_task`) and the ten in
# kanban_db_dispatch.py touch none of those three, and test_kanban_scheduling.py
# asserts that rather than leaving it to a reader.
#
# Edits 7-10 hold one worker slot for each class of card, user and background:
# at a cap of 2 or more, background cards (event triage, cron relays) and user
# cards may each hold every slot but one; a full cap records what holds the slots on the
# DispatchResult; and a user card left waiting gets one `queued` event per
# wait. Their runtime is hermes_cli/kanban_priority.py, installed here with
# `install -m 0644` inside the RUN rather than by a COPY of its own, to add no
# layer. The create-time priority stamp, the gateway's saturation warning and
# the notifier's delivery of `queued` are wired by apply_kanban_priority.py in
# the latency block further down. See deploy/docker/patches/kanban_priority.py.
# See the module docstring in deploy/docker/patches/kanban_scheduling.py and the
# applier docstring in deploy/docker/patches/apply_kanban_scheduling.py.
#
# kanban_admission rides this step's COPY and RUN, after the scheduling edits
# and before the fanout reaper's (which anchors on the same reclaim-phase line
# and inserts after it): the dispatcher admits workers by the pod's memory
# budget instead of /proc/meminfo, which under GKE Sandbox reports the sandbox's
# virtual memory and let the kubelet evict the pod three times at 3.1 to 3.5 GiB
# against a 2 GiB request (#4760). The tick classifies the container's cgroup v1
# usage (v2, then its own process tree) against kanban.admission.memory_budget_mib
# with upstream's own thresholds, fails closed when no counter is readable, stops
# a worker whose process tree is over worker_rss_cap_mib, and refuses a ready
# card that waited past queue_bound_seconds for memory or a slot; each refusal
# blocks the card with the new kind "capacity" and a reason the front door can
# relay. The module is installed with `install -m 0644` inside the RUN, as
# kanban_priority.py is, because the agent-base -> platform chain is one layer
# under the budget scripts/check_image_layers.py enforces. The applier is a
# no-op on a tree that already carries it. verify_kanban_admission.py drives
# the applied engine through dispatch_once, on a fixture and on this tree.
# See the module docstring in deploy/docker/patches/kanban_admission.py.
COPY --chmod=0644 deploy/docker/patches/kanban_scheduling.py /opt/hermes/hermes_cli/kanban_scheduling.py
# kanban_scheduling.py and kanban_children_settled.py are here as the applier's
# import-time cross-check reads them, not to be installed from here. The former
# lands in hermes_cli/ via the COPY above; the latter is installed by the
# kanban-children-settled stage further down and is only read here.
COPY deploy/docker/patches/apply_kanban_scheduling.py \
     deploy/docker/patches/verify_kanban_scheduling.py \
     deploy/docker/patches/kanban_scheduling.py \
     deploy/docker/patches/kanban_children_settled.py \
     deploy/docker/patches/kanban_priority.py \
     deploy/docker/patches/kanban_admission.py \
     deploy/docker/patches/apply_kanban_admission.py \
     deploy/docker/patches/verify_kanban_admission.py \
     deploy/docker/patches/patchlib.py \
     /tmp/kanban-scheduling/
RUN install -m 0644 /tmp/kanban-scheduling/kanban_priority.py /opt/hermes/hermes_cli/kanban_priority.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-scheduling/apply_kanban_scheduling.py /opt/hermes && \
    grep -q "_kanban_repair_inverted_deps(conn, task_id, reason)" /opt/hermes/hermes_cli/kanban_db.py && \
    grep -q "conn, _kanban_claimer, _kb._pid_alive, _kb._resolve_crash_grace_seconds" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "_kanban_claim_is_self(lock, _kanban_claimer)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "conn, sweep.reclaimed_chargeable, _record_task_failure" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "reclaimed_chargeable: list\[str\] = field(default_factory=list)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "persisted_failures = max(failures, effective_limit)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "return max(0, running - _kanban_count_waiting_on_children(conn))" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    test "$(grep -c 'lock.startswith(host_prefix)' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    test "$(grep -c '(persisted_failures, error, task_id),' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    test "$(grep -c '(failures, error, task_id),' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    test "$(grep -c '(retry_status, failures, error, task_id),' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    test "$(grep -c 'from hermes_cli.kanban_scheduling import' /opt/hermes/hermes_cli/kanban_db.py)" = "1" && \
    test "$(grep -c 'from hermes_cli.kanban_scheduling import' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    grep -q "if _kanban_slot.holds_back(row, result):" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "_kanban_slot = _kanban_reserved_slot(conn, max_in_progress, board)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "_kanban_slot.finish(result, dry_run=dry_run)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -q "skipped_reserved: list\[str\] = field(default_factory=list)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    test "$(grep -c '_kanban_record_saturation(' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    test "$(grep -c '_kanban_note_waiting(' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    test "$(grep -c 'from hermes_cli.kanban_priority import' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    install -m 0644 /tmp/kanban-scheduling/kanban_admission.py /opt/hermes/hermes_cli/kanban_admission.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-scheduling/apply_kanban_admission.py /opt/hermes && \
    grep -qF "pressure = _kanban_admission.pressure_level_for_tick(result, conn=conn)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -qF "spawn_budget = _kanban_admission.cap_spawn_budget(result, spawn_budget, conn=conn)" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    grep -qF "result.auto_blocked.extend(_kanban_admission.enforce_worker_rss_caps(conn))" /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    test "$(grep -c '_kanban_admission.refuse_overdue_ready(' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "2" && \
    test "$(grep -c '_kanban_admission.drain_slot_allows(' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "2" && \
    test "$(grep -c 'from hermes_cli import kanban_admission as _kanban_admission' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    grep -qF '"transient", "capacity"}' /opt/hermes/hermes_cli/kanban_db.py && \
    test "$(grep -c '    pressure = _memory_pressure_level()' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "0" && \
    test "$(grep -c '    result.timed_out = enforce_max_runtime(conn)' /opt/hermes/hermes_cli/kanban_db_dispatch.py)" = "1" && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/kanban-scheduling/verify_kanban_scheduling.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-scheduling/verify_kanban_admission.py && \
    rm -rf /tmp/kanban-scheduling

# Hotfix: kanban workers leaving `run_conversation` without a board write.
#
# Upstream guards this in exactly one place -- the text-response phase
# (agent/turn_stop_gates.py), where `build_kanban_stop_nudge` gives a worker
# that is about to stop talking another turn to call
# `kanban_complete`/`kanban_block`. Every other way out of that loop is a
# `return _verdict("break")` from one of the agent/turn_*.py phase helpers and
# jumps straight over it. The worker exits rc=0 having never touched the board
# and the reaper stamps a `protocol_violation` after the fact -- a failure with
# no explanation in it, because by then the reason is gone.
#
# Card t_d3efabef burned four runs and 38 minutes this way on 2026-08-07. Each
# run halted on `loop_web_search_cap` with 173 successful searches in hand and
# was never told; the halt path (agent/turn_tool_round.py) ends the turn from
# inside the tool round without showing the model the block result.
#
#   * kanban_guardrail_exit's first edit makes that halt kanban-aware: reuse
#     upstream's own nudge helper (already bounded at two attempts, already a
#     no-op for non-workers) and add the one thing its text does not say -- the
#     tool is gone for this run, stop trying to use it. Clearing
#     `_tool_guardrail_halt_decision` is mandatory; `reset_for_turn` clears it
#     per turn, not per iteration.
#   * The second edit backstops the six sibling exits that leak identically, in
#     `finalize_turn` (agent/turn_finalizer.py) -- the single funnel every exit
#     passes through. An
#     unexplained protocol violation becomes a counted `timed_out` whose error
#     text names the exit reason. Goal-mode workers are excluded: they call
#     `finalize_turn` once per turn, so recording on turn 1 of N would release
#     the claim underneath the loop. Dispatched cron runs are excluded for the
#     same reason from the other end: cron_run_scope (above) leaves
#     HERMES_KANBAN_TASK pointing at the DISPATCHER's card so its claim keeps
#     heart-beating, and the run may not terminate that card -- so recording
#     would charge a caller that is still blocked on the run. `delegate_task`
#     children are excluded on the same argument once more: they run in the
#     parent's process with the parent's HERMES_KANBAN_TASK still set and own no
#     card, which is why upstream's `_reject_delegated_child_mutation` refuses
#     every board mutation from one.
#   * The same finalize_turn insert opens with the budget hand-off
#     (gke-labs/kube-agents#4902). Upstream's budget fallback asks the model
#     for a closing summary and charges the card `timed_out`, then drops the
#     summary: the run closed with none, no comment, and the retry started
#     cold. The insert saves it as the run's `summary` (what `hermes kanban
#     show` prints as "Latest summary" and the retry worker's prompt lists
#     under "Prior attempts") and as a card comment, only onto the worker's
#     own run when that charge closed it.
#
# The anchors prove only that the text landed. verify_kanban_guardrail_exit.py
# additionally parses the patched loop to prove the nudge is reachable, ahead of
# the break, and terminal; drives it against the real `agent.kanban_stop` (whose
# signature the patch would otherwise absorb in silence); and records a leak on a
# real board through the real `_record_task_failure`.
#
# The per-turn `max_web_searches` ceiling that triggered this is a config change
# rather than a patch -- see the /opt/platform-template/config.yaml assertion
# further down. It must not ship alone: raising the cap only moves when the bug
# fires.
#
# Quota storms (2026-09-03, #1225) add two edits to the same block. A worker
# whose 429 retries are exhausted used to leave its card `running` with no
# reason on the board and exit 75 for the reaper to classify; the storm recorded
# three `crashed` and a hard block, and the delegating agent reported the
# delegation's status as its answer. The remaining guardrail-exit edits make the
# worker block its own card first, `kind=transient` with the provider's 429
# text as the reason: at the two sites a failed 429 result reaches on its way
# out (cli.py's exit-code block and hermes_cli/cli_chat_turn_mixin.py's
# post-turn render) and, through the finalize_turn backstop fed by a stash in
# agent/turn_api_error.py, for a retry loop that ends with no response at all.
# billing keeps the stock exit. transient counts in upstream's
# unblock-loop breaker like every truly-blocked kind: a card blocked this way,
# unblocked, and blocked this way again lands in triage, not blocked. The second half,
# rate_limit_retry_delay, makes the retries land where they can succeed: the
# loop (agent/turn_recovery.py) honours a Retry-After header and a `retry_after`
# body field, and Google sends its ~54s window in the message text as
# google.rpc.RetryInfo.retryDelay, so the three retries fell 2-6s apart. The
# retryDelay fallback shares the header path's 600s cap and leaves the retry
# count alone. rate_limit_backoff_floor, applied after it, covers the 429 that
# names no window at all: Vertex's dynamic-shared-quota 429 carries no
# header, no field and no RetryInfo, so the three retries still fell 2-6s apart
# inside a quota minute that was still closed and the rep was lost as
# hermes-rate-limited (gke-labs/kube-agents#4238). It waits a jittered 30-60s
# instead, only when nothing else named a wait. All three files ride this
# block's COPYs and RUN because
# the image is three layers under the ceiling check_image_layers.py enforces.
# See the module docstrings in deploy/docker/patches/kanban_guardrail_exit.py,
# deploy/docker/patches/rate_limit_retry_delay.py and
# deploy/docker/patches/rate_limit_backoff_floor.py.
#
# state_db_synchronous_full rides the same COPY and RUN for the same reason and
# shares no line with either: it gives hermes_state_wal.py's
# _enforce_macos_synchronous_full a Linux branch beside its Darwin-only
# _darwin_pragma delegation, so a WAL-mode state.db
# or kanban.db that a caller left at synchronous=NORMAL is put back to FULL on
# every open. That is the function's own defence against the checkpoint race
# that half-writes btree pages, and #610 met that corruption on a gVisor gofer
# mount. The operator's fix for that mount is the DELETE pin (renderConfigYAML)
# and the entrypoint's step 1.7; this is the belt for any database that stays
# in WAL. Ordered before kanban_guardrail_exit and the two rate-limit patches
# only because it is independent of them.
# See the module docstring in deploy/docker/patches/apply_state_db_synchronous_full.py.
#
# mcp_toolset_names rides the same COPY and RUN too, one statement in cli.py
# that shares nothing with the patches above: the CLI's pre-discovery toolset check
# excludes configured MCP servers by their bare name while a profile lists
# them by their registry alias (mcp-<server>), so every MCP toolset printed as
# unknown on stdout ahead of the answer, which under `hermes chat -Q` is the
# answer the Hermes bridge publishes (#2035). Upstream
# NousResearch/hermes-agent#78102; this patch goes when a Hermes bump carries
# the fix. See the module docstring in deploy/docker/patches/apply_mcp_toolset_names.py.
#
# quiet_rate_limit_exit rides it too, one condition in cli.py's one-shot exit
# block: a kanban worker whose turn gave up on a rate limit exits 75 so the
# dispatcher does not count it a failure, and a plain `hermes chat -Q` run (the
# Hermes bridge's invocation) exited 1 for the same turn and was graded as the
# persona's failure (#2036). The patch drops the kanban requirement; the
# bridge names exit 75 `hermes-rate-limited`. Applied after kanban_guardrail_exit
# because that patch inserts above this block and leaves the anchor alone. See
# the module docstring in deploy/docker/patches/apply_quiet_rate_limit_exit.py.
#
# api_failure_reason_header is that patch's twin for the bridge's API executor:
# a failed API-server turn answers with failed/partial and the error text but
# not the failure_reason Hermes classified, so the bridge could not tell a turn
# that gave up on a rate limit from the persona failing. One insertion after the
# chat-completions handler builds its response headers adds
# X-Hermes-Failure-Reason. See the module docstring in
# deploy/docker/patches/apply_api_failure_reason_header.py.
#
# api_error_header_ctrl rides it too, one substitution in the same handler: a
# turn that failed but produced text answers 200 with the error text in
# X-Hermes-Error, which keeps its newlines, and a provider's multi-line error
# (LiteLLM's 500 for a Vertex INTERNAL) made aiohttp refuse the header, so the
# connection dropped and the bridge saw EOF (#9785). The header value now has
# its control characters folded to spaces. Upstream
# NousResearch/hermes-agent#133872; this patch goes when a Hermes bump carries
# the fix. See the module docstring in
# deploy/docker/patches/apply_api_error_header_ctrl.py.
#
# api_inbound_count rides it too (#10207): the API server's turns never reach
# pre_gateway_dispatch, where chat_metrics counts inbound messages, so an
# install driven only through the agent API read as idle and the idle policy
# hibernated its scheduled audits. One insertion in connect() wraps the
# /v1/chat/completions, /v1/responses and /v1/runs handlers to count an
# answered turn on the chat_metrics registry unless a relay, wake or eval-run
# marker header rides it. See the module docstring in
# deploy/docker/patches/apply_api_inbound_count.py.
#
# permission_refusal_stop rides it too (#1946, #1943): a worker refused a write
# by the command policy kept trying the change another way until its step
# budget ran out; the stock loop guardrails count identical retries and reset on
# any success, so they never fired. ToolCallGuardrailController.after_call is
# wrapped (the stock method keeps running first, under a new name) and the
# wrapper classifies every tool result by the lines the credential-proxy shim
# printed into it (two word tests over the command's text remain for exit-0
# calls; the module states them): a definitive policy
# refusal (kubernetes.read-only, the action boundary notice, a `policy verb:`
# line naming a mutating kubectl verb, no `policy render: local` line) is
# counted across the turn and halts on the configured one
# (tool_loop_guardrails.permission_refusal_halt_after, default 1, read by a
# second insert in ToolCallGuardrailConfig.from_mapping; below it a refusal
# only appends guidance). The halt leaves through kanban_guardrail_exit's
# nudge, which names the refusal and the board call, and a third insert in
# run_agent.py makes it a chat turn's reply. An API 403, gcp.read-only's
# refusal, a local render or help read, and kubernetes.read-only's refusal of
# a read spelling (both rules are allowlists that refuse unlisted reads with
# the same notice) only warn, so an investigation goes on past a project it
# may not read or a spelling the list lacks. The verb and render lines come
# from command_policy.py through the proxy and the shim, so the proxy and
# sandbox images of the same tree are needed for the halt to fire. See
# the module docstring in deploy/docker/patches/permission_refusal_stop.py.
#
# ssh_shared_master rides it too (#2174): every working environment in the pod
# shares one ssh ControlMaster, and SSHEnvironment.cleanup() closed it when a
# worker process that had run a command exited normally, cutting any sibling's
# running command (exit 255, no output). cleanup() now leaves the shared master
# to ControlPersist, the client argv carries ServerAliveInterval 15 /
# ServerAliveCountMax 3 so a master whose peer died silently is dropped (the
# exit used to clear it), and a foreground ssh exit 255 without the cwd marker
# carries a hint when upstream attached none. See the module docstring in
# deploy/docker/patches/apply_ssh_shared_master.py.
#
# cluster_dns_not_local rides it too: is_local_endpoint() calls any host ending
# in .local an mDNS LAN box, so the agent's own model endpoint,
# inference-gateway.<ns>.svc.cluster.local, got local-server handling. That
# meant, wherever no timeouts are configured, a 900s stream stale detector, an
# 1800s read timeout and no non-stream stale detector, and always local-server
# probes the gateway 404s and an uncached /models fetch. Kubernetes service DNS
# (.svc, .cluster.local) now classifies as a cloud endpoint; a real .local host
# stays local. The configs' providers.custom block sets the timeouts. The
# patch's second edit stops the persistent context-length cache returning a
# window for service DNS: Hermes re-probes a cached window only for a local
# endpoint, so a window cached under the gateway alias outlived a switch of the
# install's model and kept workers from starting. See the module docstring in
# deploy/docker/patches/apply_cluster_dns_not_local.py.
#
# shutdown_diag_names rides it too: on a shutdown signal the gateway writes a
# process listing (ps auxf) to gateway-shutdown-diag.log and the parent's
# command line to its log files, all under $HERMES_HOME/logs on the data
# volume, so command lines persist on the data volume. The listing now prints
# process names, and the parent's summary carries its process name. See
# the module docstring in deploy/docker/patches/apply_shutdown_diag_names.py.
#
# cgroup_memory_sample rides it too: sample_memory() read the node's
# /proc/meminfo, so the kanban dispatcher's memory guard limited fan-out to one
# worker per tick whenever an Autopilot node sat under 15% available, while the
# agent's container used a few percent of its own limit. The sample now uses the
# container's cgroup v2 limit when one is set. See the module docstring in
# deploy/docker/patches/apply_cgroup_memory_sample.py.
#
# reasoning_not_reply rides it too: the chart's gateway asks a Gemini model for
# its thoughts, so they arrive as reasoning_content, and three Hermes fallbacks
# turn that channel into the reply when the reply is empty (a reasoning-only
# clean stop is promoted to the answer and persisted, the terminal empty reply
# quotes 500 characters of it, a content_filter refusal with no text gives it
# as the explanation). Each now takes the path a model without reasoning
# takes. The gateway's display of reasoning goes too: /reasoning show is
# refused, and the prepend of the last reasoning block to a reply never fires.
# Its verifier also fails the build on a new direct call of _extract_reasoning
# (or extract_reasoning) under agent/ or in run_agent.py, so a Hermes bump
# that adds a fourth such site gets read. See the module
# docstring in deploy/docker/patches/apply_reasoning_not_reply.py.
#
# content_filter_retry rides it too: a provider can answer a call with finish
# reason content_filter and no reply text, and Hermes ends the turn failed
# without a second try. A task card's worker is started again by the
# dispatcher; a cron run is not, so a first-run audit that hit one such call
# filed no report. The call is now sent once more, once per model call, when
# the answer has no text and no fallback provider is waiting; a second such
# answer fails the turn as before. A block by a guardrail the deployer
# configured, or a refusal with no text, reaches Hermes as the same finish and
# gets the same one retry: the same filter runs again, the cost is one extra
# call, and a second block shows the same failure. The rule is hermes_cli/content_filter_retry.py,
# copied in below. See the module docstrings in
# deploy/docker/patches/content_filter_retry.py and
# deploy/docker/patches/apply_content_filter_retry.py.
#
# unstructured_reasoning_replay rides it too (#3206): Gemini through LiteLLM
# sometimes writes its reasoning as plain assistant content under a first line
# `thought` or `thought:`, with reasoning_content empty, and once a session's
# history holds one such reply the model imitates it on later calls. One call
# is inserted in each place the main loop builds a model call's messages,
# agent/turn_context.py's build_api_messages (every turn) and
# agent/chat_completion_helpers.py's _iteration_summary_api_messages (the
# iteration-limit summary), and sends such a reply to the model as a fixed
# placeholder, its tool_calls kept so each still pairs with its result;
# state.db keeps the original. The rule is hermes_cli/unstructured_reasoning.py,
# copied in below. The Hermes bridge withholds such a reply from the user when
# it is the answer (a2a/hermes-bridge/reasoning_leak.go). See the module
# docstrings in deploy/docker/patches/apply_unstructured_reasoning_replay.py
# and deploy/docker/patches/unstructured_reasoning.py.
COPY --chmod=0644 deploy/docker/patches/kanban_guardrail_exit.py \
     deploy/docker/patches/rate_limit_retry_delay.py \
     deploy/docker/patches/rate_limit_backoff_floor.py \
     deploy/docker/patches/permission_refusal_stop.py \
     deploy/docker/patches/content_filter_retry.py \
     deploy/docker/patches/unstructured_reasoning.py \
     /opt/hermes/hermes_cli/
COPY deploy/docker/patches/apply_kanban_guardrail_exit.py \
     deploy/docker/patches/verify_kanban_guardrail_exit.py \
     deploy/docker/patches/apply_rate_limit_retry_delay.py \
     deploy/docker/patches/verify_rate_limit_retry_delay.py \
     deploy/docker/patches/apply_rate_limit_backoff_floor.py \
     deploy/docker/patches/verify_rate_limit_backoff_floor.py \
     deploy/docker/patches/apply_state_db_synchronous_full.py \
     deploy/docker/patches/verify_state_db_synchronous_full.py \
     deploy/docker/patches/apply_mcp_toolset_names.py \
     deploy/docker/patches/verify_mcp_toolset_names.py \
     deploy/docker/patches/apply_quiet_rate_limit_exit.py \
     deploy/docker/patches/verify_quiet_rate_limit_exit.py \
     deploy/docker/patches/apply_api_failure_reason_header.py \
     deploy/docker/patches/verify_api_failure_reason_header.py \
     deploy/docker/patches/apply_api_error_header_ctrl.py \
     deploy/docker/patches/verify_api_error_header_ctrl.py \
     deploy/docker/patches/apply_api_inbound_count.py \
     deploy/docker/patches/verify_api_inbound_count.py \
     deploy/docker/patches/apply_ssh_shared_master.py \
     deploy/docker/patches/verify_ssh_shared_master.py \
     deploy/docker/patches/apply_cluster_dns_not_local.py \
     deploy/docker/patches/verify_cluster_dns_not_local.py \
     deploy/docker/patches/apply_shutdown_diag_names.py \
     deploy/docker/patches/verify_shutdown_diag_names.py \
     deploy/docker/patches/apply_cgroup_memory_sample.py \
     deploy/docker/patches/verify_cgroup_memory_sample.py \
     deploy/docker/patches/verify_policy_refusal_hint.py \
     deploy/docker/patches/apply_permission_refusal_stop.py \
     deploy/docker/patches/verify_permission_refusal_stop.py \
     deploy/docker/patches/apply_reasoning_not_reply.py \
     deploy/docker/patches/verify_reasoning_not_reply.py \
     deploy/docker/patches/apply_content_filter_retry.py \
     deploy/docker/patches/verify_content_filter_retry.py \
     deploy/docker/patches/apply_unstructured_reasoning_replay.py \
     deploy/docker/patches/verify_unstructured_reasoning_replay.py \
     deploy/docker/patches/patchlib.py \
     /tmp/kanban-guardrail-exit/
RUN /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_state_db_synchronous_full.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_kanban_guardrail_exit.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_rate_limit_retry_delay.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_rate_limit_backoff_floor.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_mcp_toolset_names.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_quiet_rate_limit_exit.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_api_failure_reason_header.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_api_error_header_ctrl.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_api_inbound_count.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_ssh_shared_master.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_cluster_dns_not_local.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_shutdown_diag_names.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_cgroup_memory_sample.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_permission_refusal_stop.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_reasoning_not_reply.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_content_filter_retry.py /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/apply_unstructured_reasoning_replay.py /opt/hermes && \
    grep -q 'if sys.platform == "linux":  # kube-agents patch: state-db-synchronous-full' /opt/hermes/hermes_state_wal.py && \
    grep -q "if _kanban_halt_nudge:" /opt/hermes/agent/turn_tool_round.py && \
    grep -q "_kube_observe_refusal(" /opt/hermes/agent/tool_guardrails.py && \
    grep -q "kube_permission_refusal_halt_after" /opt/hermes/agent/tool_guardrails.py && \
    grep -q 'decision.code == "permission_refusal_halt"' /opt/hermes/run_agent.py && \
    grep -q "_kanban_should_record_missing(" /opt/hermes/agent/turn_finalizer.py && \
    grep -q "_kanban_persist_budget_handoff(" /opt/hermes/agent/turn_finalizer.py && \
    grep -q "agent._kube_last_api_failure = (" /opt/hermes/agent/turn_api_error.py && \
    grep -q "_kube_block_rate_limited(result)" /opt/hermes/cli.py && \
    grep -q "_kube_block_rate_limited_chat(turn.result)" /opt/hermes/hermes_cli/cli_chat_turn_mixin.py && \
    grep -q "_kube_retry_delay_from_error(api_error)" /opt/hermes/agent/turn_recovery.py && \
    grep -q "_kube_rate_limit_floor_seconds()" /opt/hermes/agent/turn_recovery.py && \
    grep -q 'mcp_names |= {f"mcp-{_kube_mcp_name}" for _kube_mcp_name in mcp_names}' /opt/hermes/cli.py && \
    grep -q 'kube-agents patch: quiet_rate_limit_exit' /opt/hermes/cli.py && \
    grep -q 'kube-agents patch: api_failure_reason_header' /opt/hermes/gateway/platforms/api_server_openai_routes.py && \
    grep -q 'kube-agents patch: api_error_header_ctrl' /opt/hermes/gateway/platforms/api_server_openai_routes.py && \
    grep -q 'kube-agents patch: api_inbound_count' /opt/hermes/gateway/platforms/api_server.py && \
    grep -q 'def close_master(self):' /opt/hermes/tools/environments/ssh.py && \
    grep -q '"ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"' /opt/hermes/tools/environments/ssh.py && \
    grep -q 'kube-agents patch: cluster-dns-not-local' /opt/hermes/agent/model_metadata.py && \
    grep -q 'kube-agents patch: cgroup-memory-sample' /opt/hermes/gateway/lifecycle_ledger.py && \
    grep -q 'kube-agents patch: reasoning_not_reply' /opt/hermes/agent/turn_final_response.py && \
    grep -q 'kube-agents patch: content_filter_retry' /opt/hermes/agent/turn_truncation.py && \
    grep -q 'kube-agents patch: content_filter_retry' /opt/hermes/agent/turn_response_check.py && \
    grep -q 'kube-agents patch: unstructured_reasoning_replay' /opt/hermes/agent/turn_context.py && \
    grep -q 'kube-agents patch: unstructured_reasoning_replay' /opt/hermes/agent/chat_completion_helpers.py && \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_state_db_synchronous_full.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_kanban_guardrail_exit.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_rate_limit_retry_delay.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_rate_limit_backoff_floor.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_mcp_toolset_names.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_quiet_rate_limit_exit.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_api_failure_reason_header.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_api_error_header_ctrl.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_api_inbound_count.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_ssh_shared_master.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_cluster_dns_not_local.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_shutdown_diag_names.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_cgroup_memory_sample.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_policy_refusal_hint.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_permission_refusal_stop.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_reasoning_not_reply.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_content_filter_retry.py && \
    /opt/hermes/.venv/bin/python3 /tmp/kanban-guardrail-exit/verify_unstructured_reasoning_replay.py && \
    rm -rf /tmp/kanban-guardrail-exit

# Perf: let a board mutation wake the kanban watchers instead of waiting out a
# poll. The dispatcher and notifier are pure polls -- 5s on the cluster, where
# agents/chat/config.yaml sets `dispatch_interval_seconds: 5` against upstream's
# 60s default -- so every hop of a task
# chain pays avg 2.5s (max 5s) for rows that were already committed: measured
# 2026-08-07, 4.9s coordinator claim wait + 2.2s synthesizer claim wait +
# notify delays on an 87s round trip. Workers are separate processes, so the
# nudge is a wake file derived from the board DB path (<db>.wake):
# create/complete/unblock bump its mtime after their commits, and each watcher
# loop swaps its fixed sleep for a wait sliced at <=0.25s that breaks early on
# the bump. Claims and heartbeats deliberately do not nudge -- a dispatcher
# that wakes on its own tick's writes is a busy loop. Everything fails towards
# upstream: an unwritable wake file means 5s polling again, and
# verify_kanban_wake_nudge.py proves that property (and the nudges, and the
# dispatcher's silence) against the real patched engine on a real board.
# Must stay AFTER the scheduling/breaker/guardrail blocks above: the anchors
# were derived from the fully-patched tree.
# See the module docstring in deploy/docker/patches/kanban_wake_nudge.py.
#
# Hotfix: a worker's child cards inherit the chat subscription of the card the
# worker is running. `_maybe_auto_subscribe` needs session context that exists
# only on inbound user messages, and upstream's create-time inheritance followed
# only explicit `parents=[...]` edges -- a worker's own card is neither, so
# the user's thread lost the fan-out at the first hop. Measured 2026-08-07
# 12:58: coordinator t_b9659077 was subscribed, the 4 cards it created as a
# WORKER were not, and the synthesizer's answer sat undelivered for 91.3s
# (gateway.log: zero Slack sends 12:59:02-13:02:15) until the user asked. The
# manual remedy, a propagate script the worker had to remember to run, did not
# get run; it has since been deleted. verify_kanban_auto_subscribe.py replays the
# incident through the real patched create handler on a real board.
# Since v2026.9.14 upstream's create_task inherits the creator card's
# subscriptions inside the creation transaction itself, so that verifier passes
# on the unpatched base except for the wiring check and an idempotent re-create
# edge; the step is kept green as a retirement candidate rather than dropped by
# a build break.
# See the module docstring in deploy/docker/patches/kanban_auto_subscribe.py.
#
# Hotfix: kanban_comment tells the caller what the card is doing. On 2026-08-08
# card t_a8f58a2a completed at 19:09:43 and its 6,191-char report reached the
# Slack thread at 19:09:44; at 19:11:30 the front door commented on that card and
# told the user "You'll see the results post here as soon as the agent
# completes." The user waited 9m46s for an answer already sitting above the
# question. The comment succeeded and said nothing: a comment does not respawn a
# done card, the subscription was already reaped, and `commented` is not one of
# the notifier's TERMINAL_KINDS -- so a comment never posts to chat on ANY card,
# only transitively via a worker that reads it and then completes. The handler now
# returns task_status, who will read the comment, and -- for open cards only --
# whether completing posts to chat. Terminal cards get an explicit note instead:
# the write always lands (annotating a finished audit is legitimate, and losing a
# comment is worse than the incident), but it can no longer read as pending.
# Order-independent w.r.t. the other kanban_tools.py patches -- it shares no line
# with any of them; it rides in this group only for the layer budget below.
# See the module docstring in deploy/docker/patches/kanban_comment_status.py.
#
# kanban_list's reply carries `total`, the cards matching its filters, and
# `by_status` with no status filter, ahead of `tasks`. Upstream's `count` is
# the page (200 rows at most), so a large board's count was unreadable, and a
# full page spills to a file the front door has no tool to open (#9361). Own
# COUNT with list_tasks' WHERE, on the handler's connection; order-independent
# w.r.t. the other kanban_tools.py patches. See
# deploy/docker/patches/kanban_list_total.py.
#
# kanban_list takes an optional `order`: `newest` (filed) or
# `recently-finished` (completed) first; the default stays upstream's priority
# then oldest first. Past 200 matching cards the newest were on no page (#9369).
# Passes order_by to list_tasks, adding a completed_at sort upstream lacks; its
# anchors (the list_tasks call, the `limit` parameter) share no line with the
# total patch's. See deploy/docker/patches/kanban_list_order.py.
#
# Hotfix: the notifier delivered at-MOST-once. `claim_unseen_events_for_sub`
# committed the subscription's cursor (now in `_Collector._claim_for_sub`,
# gateway/kanban_watchers_notifier.py) and only then, in `deliver()`, tried to
# send -- so anything that killed the process in between destroyed the
# notification permanently. On 2026-08-09 13:00:29 task
# t_a18254ca's `completed` event (id 971) was claimed, the cursor moved 958 ->
# 971, and the gateway took a fatal signal 162ms later at the `get_task` on the
# very next line. The 7,124-byte report was intact in tasks.result and no tick
# ever looked at it again; the user asked for the answer by hand. The crash is
# not the defect -- the per-subscription handler catches bare Exception and does
# NOT rewind, so an ordinary exception in that window loses the message just as
# completely. The claim becomes a pure read, the cursor is written once after
# delivery, and an in-process high-water map bounds the duplicates that
# at-least-once buys this with to one per process. Depends on the notifier being
# the single writer of these cursors, which it is. It must run AFTER
# apply_kanban_wake_nudge.py: the anchors were derived from the fully-patched
# tree, and although wake_nudge's own anchors are disjoint from all three here,
# deriving against a different tree than the build produces is how an anchor
# rots undetected. verify_kanban_notify_delivery.py replays the incident on a
# real board and -- the check the file exists for -- asserts upstream's
# unseen_events_for_sub is still a pure read, because the fix silently reverts
# to at-most-once if it ever grows a write.
# See the module docstring in deploy/docker/patches/kanban_notify_delivery.py.
#
# Hotfix: an event-triage card's subscription was addressed nowhere. A
# Kubernetes event reaches the agent over the REST API, and api_server.py's
# session-context chokepoint binds platform="api_server" with the session id as
# chat_id -- deliberately, as the structural guard against #10760. One layer
# down, `_resolve_notify_target` (split out of `_maybe_auto_subscribe`) copies
# those values into kanban_notify_subs and
# writes a well-formed row naming a platform no notifier can deliver to, so the
# card completes and the root-cause analysis reaches nobody (#630). On the
# install this was diagnosed against, 14 subscription rows were sitting in that
# state. The REST bridge already recorded the alert's real chat route under the
# session id, in session_kv.db's session_metadata, and the
# session id is the value sitting in the row's chat_id -- so the three
# destination values are rewritten as the row is written and everything
# downstream is untouched. Confirmed before the code was written by hand-editing
# one undelivered card's row to a real address and rewinding its cursor: the
# report was delivered, and with thread_id set it threaded under the alert it
# answered. Fails open everywhere -- kanban_tools also runs in CLI workers with
# no routing database, and a missing, unreadable or malformed one leaves today's
# behaviour exactly as it is. verify_kanban_event_routing.py drives the real
# patched create handler with an event session's context and checks every
# fall-through.
# See the module docstring in deploy/docker/patches/kanban_event_routing.py.
#
# Hotfix: a worker that fanned work out completed its own card on a dispatch
# receipt, and the receipt was delivered as the final answer (issue #1010: card
# t_470a97c5 closed "finished" with "Fanned out cluster investigation tasks ...
# Awaiting synthesis"; 49 of 156 scored repetitions of the same eval case show
# the identical shape). Completing IS the delivery, and nothing on the board
# connected the receipt to the work it dispatched: task_links is a predecessor
# edge and fan-out children are created parentless. So kanban_create now
# records which running card created which child (kanban_worker_children), and
# kanban_complete refuses — once, never wedging — to close a card whose
# recorded children are neither settled nor gated on it, telling the worker to
# wait and synthesize instead. kanban_block also refuses kind="dependency" on a
# card with nothing unfinished to wait on, which upstream re-queues to a fresh
# worker that can't see the first one's work (#2704's duplicate PR). And
# kanban_complete refuses, every time, a card whose declared `step <key>:` lines
# (in its body or comments) are not all `done` (#2935, #2939). Must run
# AFTER apply_kanban_result_required.py
# (earlier stage): its completion anchor is text that patch introduced,
# deliberately, because the site it needs only exists in the patched tree. The
# create hook anchors on upstream's own line, so apply_kanban_auto_subscribe.py
# can be retired without breaking it. kanban_result_required.py is copied
# here again solely so the applier can import the anchor constant; the module
# itself was installed by its own stage.
# See the module docstring in deploy/docker/patches/kanban_children_settled.py.
#
# kanban_audit_ledger: kanban_complete refuses — once, never wedging — to close
# a card whose worker ran `audit_report.py start` and got no `finish` result
# line after it, and the retry closes marked "Not published" (#2856). A
# published run's ledger URL is appended when the result does not name it. It
# reads the worker's own session in state.db, because the audit's files live in
# the sandbox pod. Same anchor as kanban_children_settled, so it also runs
# AFTER apply_kanban_result_required.py; the two stack in either order.
#
# kanban_wake_guard: a wake turn in a gateway conversation can't file a card.
# When a card finishes, Hermes runs a synthetic turn in the session that filed
# it (the wake self-post in gateway/wake.py), with every tool. On the next lane
# a front-door session's wake turn filed a card acting on the worker's proposed
# fix, and that card opened a pull request nobody asked for (#2610). The
# self-post now marks its request, the API server's chat-completions handler
# marks the turn for a front-door (a2a-ctx-*) session, _run_agent carries the
# mark onto the turn's executor thread, and kanban_create refuses on a marked
# turn, as does kanban_unblock (the person's answer can unblock). The wake
# turn can still answer.
# See the module docstring in deploy/docker/patches/kanban_wake_guard.py.
#
# api_session_stop: a Stop ends the turn running in Hermes, not only the
# bridge's wait for it. The bridge POSTs each turn without streaming, and
# upstream interrupts an agent only when a streaming client disconnects, so a
# turn the person stopped ran on and could still file a card after the card
# stop had looked for one (#3263). The chat-completions handler records each
# turn under its session id, _run_agent carries the record onto the turn's
# thread and binds the agent to it, and a new route,
# POST /v1/kube-agents/sessions/{id}/stop, gives every turn running in the
# session upstream's hard interrupt and process reap and waits for it to end.
# kanban_create refuses on a stopped turn. Applied AFTER kanban_wake_guard,
# whose rewritten lines are two of its anchors. See the module docstring in
# deploy/docker/patches/api_session_stop.py.
#
# kanban_link_running_guard: kanban_link refuses to gate a card that has
# already started. A link makes its child wait for the parent, so a worker that
# linked its own running fan-out child stranded that run: its completes were
# refused and the thread got two answers (#3248). Refused when the child is
# running, claimed, or has had any run, whoever the parent is. A never-started
# card and kanban_create's parents are untouched. Shares no line with the other
# kanban_tools.py appliers.
# See the module docstring in deploy/docker/patches/kanban_link_running_guard.py.
#
# kanban_fanout_reaper: a per-cluster card a platform worker fanned out (to a
# Cluster Agent, with no parents, in one burst with a sibling) that has run 30 minutes
# is stopped and settled with a result saying it didn't finish on its cluster, so
# a child waiting on a workload its cluster doesn't have can't hold a worker
# slot for hours (#2978). Heartbeats don't matter; cards a person filed are
# never touched. It hooks the dispatcher's reclaim phase right after
# enforce_max_runtime, which is anchored on upstream's line, after the
# kanban-scheduling stage's edits to the same file.
# See the module docstring in deploy/docker/patches/kanban_fanout_reaper.py.
#
# kanban_worker_toolsets: the dispatcher resolves each worker's toolset pin in a
# short-lived child process instead of inside the gateway. Done in the gateway,
# each profile got a plugin manager the process kept forever, with that profile's
# plugins registered there (hermes_otel's span and metric threads among them):
# about 2.9 MiB and two threads per profile ever dispatched to (#3937). The
# result is cached per profile while its config, .env, plugins and the managed
# scope are unchanged. Its verifier needs a real profile layout, so it runs in
# the hermes-otel step below, against a copy of /opt/defaults.
# See the module docstring in deploy/docker/patches/kanban_worker_toolsets.py.
#
# kanban_priority: user cards ahead of background
# triage. The dispatcher half (one slot held for user cards, the saturation
# record, the `queued` events) is in the kanban-scheduling stage above, which
# also installs hermes_cli/kanban_priority.py. This applier wires the rest:
# kanban_create stamps a user card at priority >= 100 and clamps a background
# one (k8s-evt-/cron- sessions) below it, and says when the new card is queued;
# the dispatcher watcher logs "kanban dispatcher saturated: ..." instead of
# "stuck" when every slot is busy; the notifier claims `queued` (TERMINAL_KINDS,
# never _WAKE_KINDS) and delivers it as the first line of the card's rolling
# progress message. Runs after wake_nudge, whose two dispatcher anchors bracket
# the stuck counter this edits, and after the six kanban_tools.py appliers
# above, whose lines it does not share. The _WAKE_KINDS grep repeats the one in
# the kanban-progress stage: a queued notice must never cost an LLM turn.
# See the module docstring in deploy/docker/patches/kanban_priority.py.
#
# kanban_origin: every card carries the origin of the turn that filed it, for
# counting proposals by origin (docs/designs/proposal-origin.md §2.1). The
# stamp is a board side table, kanban_task_origins, written in the insert's
# own transaction by rebinding upstream's inherit_creator_origin, which both
# create_task and the auto-decompose inserter call there; a worker's child and
# a decomposed child inherit their creator's stamp. No create argument sets
# it: the bootstrap hand-off and the GitHub scan gate pass a one-time stamp
# ticket minted on the Session KV server, which the insert redeems; the drift
# backlog stamps the side table directly from the Session KV server after its
# create returns. The build checks four swaps: inherit_creator_origin in
# kanban_db_graph.py, create_task in kanban_db.py, and the CLI's
# _HANDLERS["create"] and _HANDLERS["swarm"] in kanban.py. Runs after kanban_priority, and before
# credential_redaction, whose create_task prologue lands inside the def this
# wraps. hermes_cli/ is the destination no chmod loop walks, hence install -m.
# See the module docstring in deploy/docker/patches/kanban_origin.py.
#
# eval_run_tag: which eval run, case and repetition a model request serves,
# for the replay proxy's log. hermes_cli/eval_run_tag.py is installed beside
# kanban_origin, which calls it from the same two wrappers to stamp a card's
# tag (side table kanban_task_eval_runs); apply_eval_run_tag.py makes the API
# server's chat-completions and responses handlers record an incoming
# X-Kube-Agents-Eval-Run for the turn's session in the Session KV server; the
# eval_run_tag plugin (agents/platform/plugins) adds it to each model
# request's headers. All of it is inert unless KUBEAGENTS_EVAL_RUN_TAGS is on.
# The build counts the two awaited calls; verify_eval_run_tag.py checks each
# follows every session_id assignment, the import is the real module, and the
# switch gates the header. See the module docstring in
# deploy/docker/patches/eval_run_tag.py.
#
# kanban_ended_run: a block from outside a card's run stops the run's worker,
# and a worker whose run is over is told so (#2947). Upstream's block_task ends
# the run but leaves the process running (archive_task stops it), and a refused
# kanban_complete reports the card's last_failure_error, an earlier run's text
# telling the worker to verify and complete again. On the rehearsal an operator
# blocked a card mid-run and its worker retried for 41 minutes. block_task is
# wrapped so a block with no expected_run_id on a running card stops its
# host-local worker the way archive does and comments on the card;
# kanban_complete and kanban_block answer an ended run with one latched,
# terminal refusal before any gate runs. Runs after children_settled, whose
# gates sit below the _worker_guard line this inserts after.
# See the module docstring in deploy/docker/patches/kanban_ended_run.py.
#
# kanban_self_copy: a Platform Agent worker can't file a card for `platform`
# that would run alongside it. On eval-next a platform card delegated
# "propose the manifest" to its own profile and then did it anyway, and the
# person got two pull requests (#3164). kanban_create refuses such a card
# unless the creator's own card is in its parents (platform SOUL section 0's
# queued follow-up, which runs after the creator finishes), and the
# kanban_scheduling repair never releases such a follow-up early.
# See the module docstring in deploy/docker/patches/kanban_self_copy.py.
#
# kanban_create_dedup: kanban_create deduplicates active cards per creator within a session.
# When a model loops on kanban_create for the same (session_id, creator_task_id,
# assignee, title) while an identical todo/ready/running card already exists, the
# handler returns the existing card id instead of inserting a duplicate that would
# saturate the dispatcher's worker pool. Calls with parents or idempotency_key
# bypass deduplication so follow-ups and explicit idempotency keys still reach
# kb.create_task.
# See the module docstring in deploy/docker/patches/kanban_create_dedup.py.
#
# kanban_spillover_guard: kanban_create refuses a card whose title or body
# names a saved tool result (`cache/spillover/` or a `<persisted-output>`
# block). The file exists only where the creator's tool ran, so the worker
# can't read it: a front door handed a worker its own saved board listing,
# and the card blocked asking the person for a task ID (#9314).
# See the module docstring in deploy/docker/patches/kanban_spillover_guard.py.
#
# kanban_spillover_refile: after that refusal, the next kanban_create in the
# same turn is refused once more unless it carries a task ID from the refused
# listing; a second re-file goes through. A front door that re-filed with only
# the request restated left its worker, which can't list the board, blocked
# (#9579). State is per turn: the API server's executor call runs the turn
# under turn_scoped, so this applier comes after the wake guard's and the
# session-stop patch's edits of that line, and after the spillover guard's.
# See the module docstring in deploy/docker/patches/kanban_spillover_refile.py.
#
# kanban_unknown_assignee: kanban_create refuses a card whose assignee is not
# a profile the dispatcher can run. No worker claims a card for a name that is
# no profile, so it waits in `ready` and the card that created it waits for
# it: on a dev install a platform card composed a Cluster Agent's name, and
# the run waited out the 1,800 s delegation timeout (#3786). A Cluster Agent
# profile whose scaffold did not finish is refused too: its worker stops at
# its preflight. The refusal lists the profiles that can take a card.
# See the module docstring in deploy/docker/patches/kanban_unknown_assignee.py.
#
# credential-redaction: a kanban worker that pasted a GCP access token into a
# curl left it in plaintext on the PVC (#603). Upstream already redacts
# agent.log and the terminal-output spill; the two sinks it did not cover are
# the worker transcript (<board>/logs/<task>.log, the file kanban_db_dispatch.py
# hands Popen as the worker's stdout) and the `💻 $` completion line, which renders
# the whole command. Registers the ya29. pattern through upstream's own plugin
# registry from a trailer on agent/redact.py, gives display.py's
# redact_tool_args_for_display a terminal/execute_code branch, and installs a
# line-redacting stdout/stderr wrapper as the first statement of the console
# entry point, live only when HERMES_KANBAN_TASK is set and stdout is not a
# TTY. Order-independent w.r.t. every other patch: no other applier edits
# agent/redact.py, agent/display.py or hermes_cli/main.py. The module lands in
# /opt/hermes/agent, which no chmod loop walks, so its mode is stated at the
# write site with install -m.
# See the module docstring in deploy/docker/patches/credential_redaction.py.
#
# Every patch in this block ships in ONE COPY + ONE RUN on purpose. This stage is the base
# for `platform`, and the block-per-patch layout these would normally get pushed
# that chain past Docker's layer-depth ceiling ("max depth exceeded" on build
# f9f1747c, 2026-08-07). The guarantees are unchanged — same appliers,
# same grep guards, same behavioural verifies — only the layer count differs.
# skill_manage_image_owned rides here for the same reason: it gates
# tools/skill_manager_tool.py::skill_manage, and the file tools' write guard in
# agent/file_safety.py, so a skill the image ships cannot be rewritten from
# inside the agent by either writer (gke-labs/kube-agents#1848). See the module
# docstring in deploy/docker/patches/skill_manage_image_owned.py.
COPY deploy/docker/patches/kanban_wake_nudge.py \
     deploy/docker/patches/apply_kanban_wake_nudge.py \
     deploy/docker/patches/verify_kanban_wake_nudge.py \
     deploy/docker/patches/kanban_auto_subscribe.py \
     deploy/docker/patches/apply_kanban_auto_subscribe.py \
     deploy/docker/patches/verify_kanban_auto_subscribe.py \
     deploy/docker/patches/kanban_comment_status.py \
     deploy/docker/patches/apply_kanban_comment_status.py \
     deploy/docker/patches/verify_kanban_comment_status.py \
     deploy/docker/patches/kanban_list_total.py \
     deploy/docker/patches/apply_kanban_list_total.py \
     deploy/docker/patches/verify_kanban_list_total.py \
     deploy/docker/patches/kanban_list_order.py \
     deploy/docker/patches/apply_kanban_list_order.py \
     deploy/docker/patches/verify_kanban_list_order.py \
     deploy/docker/patches/kanban_notify_delivery.py \
     deploy/docker/patches/apply_kanban_notify_delivery.py \
     deploy/docker/patches/verify_kanban_notify_delivery.py \
     deploy/docker/patches/kanban_event_routing.py \
     deploy/docker/patches/apply_kanban_event_routing.py \
     deploy/docker/patches/verify_kanban_event_routing.py \
     deploy/docker/patches/kanban_children_settled.py \
     deploy/docker/patches/apply_kanban_children_settled.py \
     deploy/docker/patches/verify_kanban_children_settled.py \
     deploy/docker/patches/kanban_audit_ledger.py \
     deploy/docker/patches/apply_kanban_audit_ledger.py \
     deploy/docker/patches/verify_kanban_audit_ledger.py \
     deploy/docker/patches/kanban_wake_guard.py \
     deploy/docker/patches/apply_kanban_wake_guard.py \
     deploy/docker/patches/verify_kanban_wake_guard.py \
     deploy/docker/patches/api_session_stop.py \
     deploy/docker/patches/apply_api_session_stop.py \
     deploy/docker/patches/verify_api_session_stop.py \
     deploy/docker/patches/kanban_link_running_guard.py \
     deploy/docker/patches/apply_kanban_link_running_guard.py \
     deploy/docker/patches/verify_kanban_link_running_guard.py \
     deploy/docker/patches/kanban_fanout_reaper.py \
     deploy/docker/patches/apply_kanban_fanout_reaper.py \
     deploy/docker/patches/verify_kanban_fanout_reaper.py \
     deploy/docker/patches/kanban_worker_toolsets.py \
     deploy/docker/patches/apply_kanban_worker_toolsets.py \
     deploy/docker/patches/verify_kanban_worker_toolsets.py \
     deploy/docker/patches/kanban_chat_notify.py \
     deploy/docker/patches/apply_kanban_chat_notify.py \
     deploy/docker/patches/verify_kanban_chat_notify.py \
     deploy/docker/patches/apply_kanban_priority.py \
     deploy/docker/patches/verify_kanban_priority.py \
     deploy/docker/patches/kanban_origin.py \
     deploy/docker/patches/apply_kanban_origin.py \
     deploy/docker/patches/verify_kanban_origin.py \
     deploy/docker/patches/eval_run_tag.py \
     deploy/docker/patches/apply_eval_run_tag.py \
     deploy/docker/patches/verify_eval_run_tag.py \
     deploy/docker/patches/kanban_ended_run.py \
     deploy/docker/patches/apply_kanban_ended_run.py \
     deploy/docker/patches/verify_kanban_ended_run.py \
     deploy/docker/patches/kanban_self_copy.py \
     deploy/docker/patches/apply_kanban_self_copy.py \
     deploy/docker/patches/verify_kanban_self_copy.py \
     deploy/docker/patches/kanban_create_dedup.py \
     deploy/docker/patches/apply_kanban_create_dedup.py \
     deploy/docker/patches/verify_kanban_create_dedup.py \
     deploy/docker/patches/kanban_spillover_guard.py \
     deploy/docker/patches/apply_kanban_spillover_guard.py \
     deploy/docker/patches/verify_kanban_spillover_guard.py \
     deploy/docker/patches/kanban_spillover_refile.py \
     deploy/docker/patches/apply_kanban_spillover_refile.py \
     deploy/docker/patches/verify_kanban_spillover_refile.py \
     deploy/docker/patches/kanban_unknown_assignee.py \
     deploy/docker/patches/apply_kanban_unknown_assignee.py \
     deploy/docker/patches/verify_kanban_unknown_assignee.py \
     deploy/docker/patches/kanban_result_required.py \
     deploy/docker/patches/credential_redaction.py \
     deploy/docker/patches/apply_credential_redaction.py \
     deploy/docker/patches/verify_credential_redaction.py \
     agents/chat/defaults/plugins/common/redactor.py \
     deploy/docker/patches/skill_manage_image_owned.py \
     deploy/docker/patches/apply_skill_manage_image_owned.py \
     deploy/docker/patches/verify_skill_manage_image_owned.py \
     deploy/docker/patches/patchlib.py \
     /tmp/latency-patches/
# `install -m 0644`, not `cp`, for the first line. `cp` gives a newly created
# destination the source's mode masked by the umask in force, and the source
# here is whatever the build context held: git tracks one permission bit, so a
# tree checked out under `umask 077` carries 0600 throughout and `cp`
# propagates it rather than repairing it. The agent runs as uid 10000 and
# cannot read the result. Same failure agentplugins/lib/plugin_image.sh:798
# stages against for the plugin image, same cause.
#
# The other six land in /opt/hermes/tools and /opt/hermes/gateway, which the
# `platform` stage normalizes; /opt/hermes/hermes_cli is the one patch
# destination no loop walks, so it is stated here at the write site.
RUN install -m 0644 /tmp/latency-patches/kanban_wake_nudge.py /opt/hermes/hermes_cli/kanban_wake_nudge.py && \
    cp /tmp/latency-patches/kanban_auto_subscribe.py /opt/hermes/tools/kanban_auto_subscribe.py && \
    cp /tmp/latency-patches/kanban_comment_status.py /opt/hermes/tools/kanban_comment_status.py && \
    cp /tmp/latency-patches/kanban_list_total.py /opt/hermes/tools/kanban_list_total.py && \
    cp /tmp/latency-patches/kanban_list_order.py /opt/hermes/tools/kanban_list_order.py && \
    cp /tmp/latency-patches/kanban_notify_delivery.py /opt/hermes/gateway/kanban_notify_delivery.py && \
    cp /tmp/latency-patches/kanban_chat_notify.py /opt/hermes/gateway/kanban_chat_notify.py && \
    cp /tmp/latency-patches/kanban_event_routing.py /opt/hermes/tools/kanban_event_routing.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_wake_nudge.py /opt/hermes && \
    test "$(grep -c '_kanban_record_wake(conn)' /opt/hermes/hermes_cli/kanban_db.py)" = "3" && \
    test "$(grep -c '_wake_monitor = _KanbanWakeMonitor(_kb.kanban_db_path)' /opt/hermes/gateway/kanban_watchers.py)" = "2" && \
    test "$(grep -c 'await _kanban_wait_interval(' /opt/hermes/gateway/kanban_watchers.py)" = "2" && \
    ! grep -q 'await self._sleep_between_ticks(interval)' /opt/hermes/gateway/kanban_watchers.py && \
    grep -q 'async def _sleep_between_ticks' /opt/hermes/gateway/kanban_watchers.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_notify_delivery.py /opt/hermes && \
    ! grep -q 'claim_unseen_events_for_sub(' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    ! grep -q '"rewind_notify_cursor"' /opt/hermes/gateway/kanban_watchers.py && \
    grep -qF 'old_cursor, cursor, events = _kanban_read_unclaimed(' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF 'watcher=self.runner,' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    test "$(grep -cF '_kanban_mark_delivered(self.runner, self.sub, self.d["cursor"])' /opt/hermes/gateway/kanban_watchers_notifier.py)" = "1" && \
    test "$(grep -c 'await self.advance()' /opt/hermes/gateway/kanban_watchers_notifier.py)" = "1" && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_chat_notify.py /opt/hermes && \
    grep -qF 'self.active_platforms = _kage_chat_notify_active(' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF '_kage_upstream_adapter_for_subscription = _adapter_for_subscription' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_auto_subscribe.py /opt/hermes && \
    grep -q "_kanban_inherit_worker_subs(conn, new_tid)" /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_auto_subscribe import" /opt/hermes/tools/kanban_tools.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_comment_status.py /opt/hermes && \
    grep -qF '**_comment_delivery_fields(kb, conn, tid)' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_comment_status import" /opt/hermes/tools/kanban_tools.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_list_total.py /opt/hermes && \
    grep -qF '**_kanban_list_totals(' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_list_total import" /opt/hermes/tools/kanban_tools.py && \
    grep -qF 'read `total`.' /opt/hermes/tools/kanban_tools_schemas.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_list_order.py /opt/hermes && \
    grep -qF 'order_by=_kanban_list_order_by(' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_list_order import" /opt/hermes/tools/kanban_tools.py && \
    grep -qF '"enum": ["priority", "newest", "recently-finished"]' /opt/hermes/tools/kanban_tools_schemas.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_event_routing.py /opt/hermes && \
    grep -qF 'platform, chat_id, thread_id = _kanban_event_route(' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_event_routing import" /opt/hermes/tools/kanban_tools.py && \
    cp /tmp/latency-patches/kanban_children_settled.py /opt/hermes/tools/kanban_children_settled.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_children_settled.py /opt/hermes && \
    grep -qF '_kanban_record_worker_child(conn, new_tid)' /opt/hermes/tools/kanban_tools.py && \
    grep -qF 'tid, _kanban_children_connect, result' /opt/hermes/tools/kanban_tools.py && \
    grep -qF '_steps_err = _require_steps_settled(' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_children_settled import" /opt/hermes/tools/kanban_tools.py && \
    cp /tmp/latency-patches/kanban_audit_ledger.py /opt/hermes/tools/kanban_audit_ledger.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_audit_ledger.py /opt/hermes && \
    grep -qF '_audit_err, result = _require_audit_ledger(' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_audit_ledger import" /opt/hermes/tools/kanban_tools.py && \
    cp /tmp/latency-patches/kanban_wake_guard.py /opt/hermes/tools/kanban_wake_guard.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_wake_guard.py /opt/hermes && \
    grep -qF '_kanban_refuse_create_on_wake()' /opt/hermes/tools/kanban_tools.py && \
    grep -qF '_kanban_refuse_unblock_on_wake()' /opt/hermes/tools/kanban_tools.py && \
    grep -qF 'headers[_KANBAN_WAKE_HEADER]' /opt/hermes/gateway/wake.py && \
    grep -qF '_kanban_wake_marked(OpenAICompatRoutesMixin._handle_chat_completions)' /opt/hermes/gateway/platforms/api_server.py && \
    cp /tmp/latency-patches/api_session_stop.py /opt/hermes/tools/api_session_stop.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_api_session_stop.py /opt/hermes && \
    grep -qF 'run_in_executor(None, _kanban_wake_carry(_kube_session_stop.carry(self, _run)))' /opt/hermes/gateway/platforms/api_server.py && \
    grep -qF '_kube_session_stop.track(OpenAICompatRoutesMixin._handle_chat_completions)' /opt/hermes/gateway/platforms/api_server.py && \
    grep -qF '_stop_err = _kube_refuse_create_on_stop()' /opt/hermes/tools/kanban_tools.py && \
    cp /tmp/latency-patches/kanban_link_running_guard.py /opt/hermes/tools/kanban_link_running_guard.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_link_running_guard.py /opt/hermes && \
    grep -qF '_link_err = _kanban_refuse_started_child_link(kb, conn, parent_id, child_id)' /opt/hermes/tools/kanban_tools.py && \
    grep -q "from tools.kanban_link_running_guard import" /opt/hermes/tools/kanban_tools.py && \
    cp /tmp/latency-patches/kanban_fanout_reaper.py /opt/hermes/tools/kanban_fanout_reaper.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_fanout_reaper.py /opt/hermes && \
    grep -qF '_kanban_reap_overdue_fanout(conn)' /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    cp /tmp/latency-patches/kanban_worker_toolsets.py /opt/hermes/tools/kanban_worker_toolsets.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_worker_toolsets.py /opt/hermes && \
    grep -qF '_kanban_worker_toolsets.resolve_worker_toolsets(hermes_home)' /opt/hermes/hermes_cli/kanban_db_dispatch.py && \
    cp /tmp/latency-patches/verify_kanban_worker_toolsets.py /tmp/verify_kanban_worker_toolsets.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_priority.py /opt/hermes && \
    grep -qF 'priority=_kanban_stamp_priority(_opt_int(args.get("priority"), 0), self_task, self_tid),' /opt/hermes/tools/kanban_tools.py && \
    grep -qF '**_kanban_queue_fields(conn, new_tid, args.get("board")),' /opt/hermes/tools/kanban_tools.py && \
    test "$(grep -c 'from hermes_cli.kanban_priority import' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    test "$(grep -c '_kanban_saturation_tick(' /opt/hermes/gateway/kanban_watchers.py)" = "1" && \
    grep -q 'kanban dispatcher stuck: ready queue non-empty' /opt/hermes/gateway/kanban_watchers.py && \
    grep -qF '+ ("heartbeat", "pr_opened") + ("queued",)' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -qF '_EVENT_FORMATTERS["queued"] = _kanban_format_queued' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    grep -q '^_WAKE_KINDS = ("completed", "gave_up", "crashed", "timed_out", "blocked", "review_requested", "changes_requested", "block_loop_detected")' /opt/hermes/gateway/kanban_watchers_notifier.py && \
    install -m 0644 /tmp/latency-patches/kanban_origin.py /opt/hermes/hermes_cli/kanban_origin.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_origin.py /opt/hermes && \
    grep -qF 'inherit_creator_origin = _kanban_origin_wrap_inherit(inherit_creator_origin)' /opt/hermes/hermes_cli/kanban_db_graph.py && \
    grep -qF 'create_task = _kanban_origin_wrap_create_task(create_task)' /opt/hermes/hermes_cli/kanban_db.py && \
    grep -qF '_HANDLERS["create"] = _cmd_create' /opt/hermes/hermes_cli/kanban.py && \
    grep -qF '_HANDLERS["swarm"] = _cmd_swarm' /opt/hermes/hermes_cli/kanban.py && \
    install -m 0644 /tmp/latency-patches/eval_run_tag.py /opt/hermes/hermes_cli/eval_run_tag.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_eval_run_tag.py /opt/hermes && \
    test "$(grep -c 'await _kube_agents_eval_run_record(request, session_id)  # kube-agents patch: eval_run_tag' /opt/hermes/gateway/platforms/api_server_openai_routes.py)" = "2" && \
    cp /tmp/latency-patches/kanban_ended_run.py /opt/hermes/tools/kanban_ended_run.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_ended_run.py /opt/hermes && \
    test "$(grep -c '_kanban_refuse_ended_run(tid, _kanban_ended_run_connect)' /opt/hermes/tools/kanban_tools.py)" = "2" && \
    test "$(grep -c '_kanban_ended_run_refusal(tid, conn) or' /opt/hermes/tools/kanban_tools.py)" = "2" && \
    test "$(grep -c '_kanban_waiting_parent_refusal(tid, conn) or' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    grep -qF 'block_task = _kanban_stop_worker_on_external_block(' /opt/hermes/hermes_cli/kanban_db.py && \
    grep -qF 'lines.extend(_kanban_saved_result_banner(conn, task_id))' /opt/hermes/hermes_cli/kanban_db.py && \
    cp /tmp/latency-patches/kanban_self_copy.py /opt/hermes/tools/kanban_self_copy.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_self_copy.py /opt/hermes && \
    test "$(grep -c '_kanban_refuse_self_copy(self_task, assignee, parents)' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    cp /tmp/latency-patches/kanban_create_dedup.py /opt/hermes/tools/kanban_create_dedup.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_create_dedup.py /opt/hermes && \
    test "$(grep -c '_kanban_dedup_active_card(conn, session_id, assignee, args.get("title"), creator_task_id=self_tid, parents=parents, idempotency_key=args.get("idempotency_key"))' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    cp /tmp/latency-patches/kanban_spillover_guard.py /opt/hermes/tools/kanban_spillover_guard.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_spillover_guard.py /opt/hermes && \
    test "$(grep -c '_kanban_refuse_spillover_reference(title, args.get("body"))' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    cp /tmp/latency-patches/kanban_spillover_refile.py /opt/hermes/tools/kanban_spillover_refile.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_spillover_refile.py /opt/hermes && \
    test "$(grep -c '_kanban_spill_refuse_refile(title, args.get("body"), assignee)' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    test "$(grep -c '_run = _kanban_spill_turn(_run)' /opt/hermes/gateway/platforms/api_server.py)" = "1" && \
    cp /tmp/latency-patches/kanban_unknown_assignee.py /opt/hermes/tools/kanban_unknown_assignee.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_kanban_unknown_assignee.py /opt/hermes && \
    test "$(grep -c '_kanban_refuse_unknown_assignee(assignee)' /opt/hermes/tools/kanban_tools.py)" = "1" && \
    install -m 0644 /tmp/latency-patches/credential_redaction.py /opt/hermes/agent/credential_redaction.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_credential_redaction.py /opt/hermes && \
    test "$(grep -c '_kube_agents_register_patterns()' /opt/hermes/agent/redact.py)" = "1" && \
    test "$(grep -c '_kube_agents_redact_tool_argument' /opt/hermes/agent/display.py)" = "2" && \
    test "$(grep -c '_kube_agents_install_transcript_redaction()' /opt/hermes/hermes_cli/main.py)" = "1" && \
    test "$(grep -c '_kube_agents_install_operator_rules(' /opt/hermes/agent/redact.py)" = "1" && \
    test "$(grep -c '_kube_agents_redact_message_for_store(' /opt/hermes/hermes_state_messages.py)" = "1" && \
    test "$(grep -c '_kube_agents_redact_store_text(' /opt/hermes/hermes_cli/kanban_db.py)" = "8" && \
    cp /tmp/latency-patches/skill_manage_image_owned.py /opt/hermes/tools/skill_manage_image_owned.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/apply_skill_manage_image_owned.py /opt/hermes && \
    test "$(grep -c 'from tools.skill_manage_image_owned import image_owned_batch_refusal, image_owned_refusal' /opt/hermes/tools/skill_manager_tool.py)" = "1" && \
    test "$(grep -c 'image_owned_batch_refusal(operations, name or None)' /opt/hermes/tools/skill_manager_tool.py)" = "1" && \
    grep -q 'return tool_error(_image_owned, success=False)' /opt/hermes/tools/skill_manager_tool.py && \
    test "$(grep -c 'from tools.skill_manage_image_owned import image_managed_tree' /opt/hermes/agent/file_safety.py)" = "2" && \
    grep -q 'return "image_managed"' /opt/hermes/agent/file_safety.py && \
    cd /opt/hermes && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_wake_nudge.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_auto_subscribe.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_comment_status.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_list_total.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_list_order.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_notify_delivery.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_chat_notify.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_event_routing.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_children_settled.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_audit_ledger.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_wake_guard.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_api_session_stop.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_link_running_guard.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_fanout_reaper.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_priority.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_origin.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_eval_run_tag.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_ended_run.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_self_copy.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_create_dedup.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_spillover_guard.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_spillover_refile.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_kanban_unknown_assignee.py && \
    KUBE_AGENTS_REDACTOR_MODULE=/tmp/latency-patches/redactor.py \
      /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_credential_redaction.py && \
    /opt/hermes/.venv/bin/python3 /tmp/latency-patches/verify_skill_manage_image_owned.py && \
    rm -rf /tmp/latency-patches


# 3. The mcp-remote proxy, built in the mcp-remote-builder stage above with
# npm, which agent-base never holds; this copies in only the built tree.
#
# The source is a fork, and deliberately so: it is the only build that speaks
# Google ADC. Its commits ahead of upstream add `google-auth-library`, mint a
# fresh bearer token per call (handling expiry), and attach the
# `X-Goog-User-Project` header. Upstream geelen/mcp-remote has none of that, so
# switching the clone URL to the official repository would break every GKE and
# developer_knowledge MCP call. Do not "clean this up" without replacing the
# auth path first.
#
# The SDK is pinned explicitly because the git SHA alone does not pin it. The
# fork commits only a `pnpm-lock.yaml`, which `npm install` ignores, and
# declares `^1.23.0`; with tsup's `external: []` the SDK is bundled into the
# shipped chunk. Without this line the transport baked into the image is
# whatever was latest on build day, so two builds of this same Dockerfile can
# ship different error semantics (1.24.0 changed the thrown class).
#
# The second patch points the auth path at the credential proxy: with
# MCP_REMOTE_BEARER_FILE set (every config here sets it), the bearer is the
# gateway's projected ServiceAccount token and the Google ADC path above is not
# reached. The agent configs send these servers to the proxy's MCP relay, which
# holds the credential and the tool allowlist; the patch says why. Its marker is
# grepped in the bundle like the first one's, so a pin advance that drops it
# fails the build rather than shipping a child that would try ADC. Both greps
# run in mcp-remote-builder.
COPY --from=mcp-remote-builder /opt/mcp-remote /opt/mcp-remote
COPY --from=mcp-remote-builder /out/npm-notices/ /usr/share/licenses/npm-packages/

# 5. Create base defaults directory and copy shared defaults
RUN apt-get update && apt-get install -y --no-install-recommends git && \
    mkdir -p /opt/defaults && chown hermes:hermes /opt/defaults
COPY --chown=hermes:hermes deploy/shared/defaults/ /opt/defaults/


# 5.5. Install and enable hermes-otel plugin in /opt/defaults.
# Pinned to the plugin's last manifest_version-1 commit (1.6.2, 2026-09-19).
# The tip moved to manifest_version 2 in 1.7.0, which this Hermes cannot
# install (`requires manifest_version 2, but this installer only supports up
# to 1`), and an unpinned tip broke every cache-cold build (#1817). Bumping
# the ref means checking the installer's supported manifest version first.
ARG HERMES_OTEL_REF=b7ece46a5c883a619686b6c698b0316d9fd50962
# root_span_ttl_ms is the plugin's orphan sweep: a turn whose root span is
# still open past it is closed as `timed_out` and its later spans lose their
# parent. The plugin's 10-minute default sat under a fleet audit's length, so
# Cloud Trace showed live runs "cut" at 600 s (#3220). Nothing bounds a turn's
# wall clock in this pod, so 4 h is a chosen ceiling, far above the longest
# turn observed (1552 s), not a limit derived from anything; it keeps the sweep
# off live runs while still closing a span whose turn never ends.
# otel_config.py carries this file into every profile's copy at start.
ARG HERMES_OTEL_ROOT_SPAN_TTL_MS=14400000
RUN HOME=/opt/defaults HERMES_HOME=/opt/defaults /opt/hermes/.venv/bin/hermes plugins install --ref "${HERMES_OTEL_REF}" briancaffey/hermes-otel/hermes_otel && \
    HOME=/opt/defaults HERMES_HOME=/opt/defaults /opt/hermes/.venv/bin/hermes plugins enable hermes_otel && \
    /opt/hermes/.venv/bin/python3 -c "import yaml, pathlib; p = pathlib.Path('/opt/defaults/plugins/hermes_otel/config.yaml'); c = yaml.safe_load(p.read_text()) or {} if p.exists() else {}; c['backends'] = [{'name': 'gke-managed-otel', 'type': 'otlp', 'endpoint': 'http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4318/v1/traces'}]; c['root_span_ttl_ms'] = int('${HERMES_OTEL_ROOT_SPAN_TTL_MS}'); p.write_text(yaml.safe_dump(c))" && \
    grep -q "^root_span_ttl_ms: ${HERMES_OTEL_ROOT_SPAN_TTL_MS}$" /opt/defaults/plugins/hermes_otel/config.yaml && \
    /opt/hermes/.venv/bin/python3 /tmp/verify_kanban_worker_toolsets.py /opt/defaults && \
    rm -f /tmp/verify_kanban_worker_toolsets.py

# The two files that name the speaking profile to the shell sandbox on every
# connection Hermes' backend opens: the ssh client drop-in, and the wrapper that
# puts the variable it sends into the client's environment. Each says what it
# does and why it is baked here rather than written at start. Staged in one COPY
# and installed by the RUN below, which is one layer rather than two against
# the budget at the top; the same arrangement the patch appliers use.
COPY deploy/docker/ssh_config.d/10-sandbox-profile-home.conf \
     deploy/docker/ssh-wrapper.sh \
     /tmp/sandbox-profile-home/

# Remove the build-only clone dependency after all plugin installation is done.
#
# npm and npx are build-only too, and never reach this stage: hermes-pruned
# leaves them out and mcp-remote-builder builds mcp-remote with them. This RUN
# checks they are still absent. mcp-remote runs under `node` (the `command:` of
# its mcp_servers entries), which stays. No shipped profile starts an MCP server
# through npx, and Hermes' other npm users are off here: LSP auto-install runs
# only on a local terminal backend (the backend is pinned to the ssh sandbox),
# the browser toolset is disabled, and the TUI and WhatsApp setup are not used.
# npm's bundled tar was the image's fixable High findings with no npm release
# carrying a fixed tar (gke-labs#8423). The checks fail the layer if npm or npx
# is still on PATH, and prove node still runs. The search for an npm tree left
# anywhere is in the `platform` stage's guard, which runs last: a `find /` here
# would put `/` in a RUN that also runs `install -m`, which
# test_script_root_ownership.py refuses.
#
# The loop is what step 2 above defers to. git is native up to the purge on the
# line above and nothing by the other six names is ever installed here — they all
# left with #737 — so a hit is a step someone added rather than a leftover. This
# catches a real binary only; the symlink case is the `platform` stage's guard,
# which runs last and so sees everything both stages wrote.
#
# Then the two files staged above go to their places -- the drop-in, root-owned
# 0644, into the directory the base image's /etc/ssh/ssh_config includes; the
# wrapper to /usr/local/bin/ssh, which PATH reaches before /usr/bin -- and four
# checks follow, in this layer rather than one of their own. `command -v` proves
# the wrapper is what `ssh` resolves to and that the client it execs is there.
# `ssh -G` parses the config for a host and prints what it resolved, so the
# first -G line fails when the base image's ssh_config stops including the
# directory, when the drop-in no longer parses on the image's OpenSSH, or when
# the host pattern misses the operator's naming; the second fails when the
# pattern widens to a host that is not a sandbox. None of them can prove the
# server accepts the variable or that a multiplexed session carries the
# caller's value; sections 4e and 4f of the sandbox smoke test do that.
RUN apt-get purge -y git && apt-get autoremove -y && \
	rm -rf /var/lib/apt/lists/* && \
	! command -v npm >/dev/null 2>&1 && ! command -v npx >/dev/null 2>&1 && \
	node --version >/dev/null && \
	for binary in gcloud kubectl gh git helm k9s yq; do \
		if command -v "${binary}" >/dev/null 2>&1; then \
			echo "unexpected cluster CLI in the agent image: ${binary}" >&2; \
			exit 1; \
		fi; \
	done && \
	install -m 0644 /tmp/sandbox-profile-home/10-sandbox-profile-home.conf /etc/ssh/ssh_config.d/ && \
	install -m 0755 /tmp/sandbox-profile-home/ssh-wrapper.sh /usr/local/bin/ssh && \
	rm -rf /tmp/sandbox-profile-home && \
	[ "$(command -v ssh)" = /usr/local/bin/ssh ] && [ -x /usr/bin/ssh ] && \
	ssh -G agent@probe-shell-0.probe-shell.probe.svc.cluster.local \
		| grep -qx 'sendenv HERMES_PROFILE_HOME' && \
	! ssh -G agent@probe.example.invalid | grep -q '^sendenv HERMES_PROFILE_HOME'

# 5.7. Precompile the Python tree to bytecode.
#
# Every kanban worker is a fresh `hermes -p <profile> --cli chat -q` process, and
# the base image sets PYTHONDONTWRITEBYTECODE=1 while /opt/hermes is read-only to
# the runtime user — so the interpreter recompiled ~1,400 modules from source on
# EVERY worker start and could never keep the result. The shipped image held
# exactly one .pyc. Measured on the live deployment by pointing
# PYTHONPYCACHEPREFIX at a writable directory: a worker's pre-first-token startup
# went from 12.5s to 6.0s. That ~6s is paid per delegated card, which is a large
# part of why a delegated task feels slower than doing the work in the thread.
# `import run_agent` alone, base image vs this one, both read-only: 3.0s → 1.0s.
# The bytecode costs ~170MB of image.
#
# This must run AFTER everything this stage writes into /opt/hermes — the patches
# above and the bundled `chat` platform plugin alike: compileall stamps each .pyc
# with its source's mtime and size, so bytecode written before the write would
# simply be discarded at import and we would be back to compiling on every start. Python that later stages add is not covered here, and the two
# cases go different ways. `agents/platform/plugins/` lands in /opt/hermes/plugins
# in the `platform` stage, which runs a second pass of its own over the same tree
# — everything compiled here is already up to date and skipped, so that pass costs
# only the handful of files it introduced. What the entrypoint syncs into
# $HERMES_HOME on the writable PVC is out of reach of both, for the reason the
# platform stage's own comment gives.
#
# compileall exits non-zero if ANY file fails to parse, and site-packages ships
# deliberately-unparseable test fixtures, so its status is not a useful signal —
# the three checks after it are. The stdlib is compiled too: 199 of the modules a
# worker loads live there and Debian's python3-minimal ships them uncompiled.
# The stdlib path is asked of the interpreter rather than written out, so a base
# image on a new Python still gets compiled instead of quietly skipped — and
# because `|| true` would swallow a bad path just as happily as a bad fixture,
# the directory is checked before the run and its .pyc counted after it (602 in
# the image today). Without that, a sysconfig change would silently cost every
# worker the stdlib half of this win.
RUN STDLIB="$(/opt/hermes/.venv/bin/python3 -c 'import sysconfig; print(sysconfig.get_paths()["stdlib"])')" && \
    [ -d "$STDLIB" ] && \
    { /opt/hermes/.venv/bin/python3 -m compileall -q -j 0 /opt/hermes "$STDLIB" || true; } && \
    ls /opt/hermes/__pycache__/run_agent.*.pyc >/dev/null && \
    [ "$(find /opt/hermes -name '*.pyc' | head -5000 | wc -l)" -ge 5000 ] && \
    [ "$(find "$STDLIB" -name '*.pyc' | head -500 | wc -l)" -ge 500 ]

# Below 5.5-5.7 on purpose: those steps never read these files, and above
# them every docs edit re-ran the plugin install, purge and bytecode pass.
COPY --chown=hermes:hermes agents/platform/docs/glossary.md \
     agents/platform/docs/gcp-console-links.md \
     /opt/defaults/docs/

# 5.8. Copy custom agent startup script
# --chmod on the COPY rather than a chmod in the RUN below: same result, and the
# three destinations differ so these cannot be folded into one COPY. The layer
# budget is why the modes are not a fourth instruction — see the note at the top.
COPY --chmod=0755 deploy/shared/docker-entrypoint.sh /usr/local/bin/agent-entrypoint

# No credential-proxy shims here, and no /opt/credential-proxy at all. There
# were four — kubectl, gcloud, gh, git — each a symlink to a client that posted
# the command to the sidecar. #737 moved every caller of all four out of this
# container: the model's shell runs in the sandbox, and the agent-pod code that
# invoked one directly (the platform MCP server, gke_endpoint.py, forge.py,
# resolver.py) calls agents/platform/scripts/sandbox_exec.py and runs it over
# SSH. The sandbox image carries the shims, credential-proxy-exec and
# credential-proxy-path.sh instead; deploy/sandbox/Dockerfile is where they live
# now. The guard at the end of the `platform` stage fails the build if any of it
# reappears here.
#
# Their absence is what makes the sandbox load-bearing rather than optional. A
# `git` or `gh` issued in this container gets "command not found", which is the
# honest answer for an install that turned the sandbox off. That is a known cost
# of taking the credential out of reach of the container the model's code used
# to run in.

# The event watcher and the drift detector, from the same builder stage and in one
# layer: agent-base -> platform is the deepest chain against the ceiling in
# scripts/check_image_layers.py, so a second COPY next to an identical one is a
# layer spent for nothing.
#
# The detector ships in every image and starts in none of them unless
# DRIFT_DETECTOR_ENABLED says so: the subscription it reads exists only where the
# drift-pubsub Terraform module was applied, so shipping it started by default
# would give an install without one a process retrying a failing pull for the life
# of the pod, on a pod that stays Ready while it does.
COPY --from=watcher-builder --chmod=0755 /workspace/k8s-event-watcher /workspace/drift-detector /usr/local/bin/
COPY --from=watcher-builder /workspace/licenses/ /usr/share/licenses/kube-agents/k8s-operator/

# The a2a and curator CLIs, ungated (see the a2a-builder stage for why that is
# safe).
COPY --from=a2a-builder --chmod=0755 /workspace/bin/a2a /workspace/bin/curator /usr/local/bin/
COPY --from=a2a-builder /workspace/licenses/ /usr/share/licenses/kube-agents/a2a/

# The license files of the software from outside Debian that is not built from
# this repository. Node's are in /usr/share/licenses/node (hermes-cleaned) and
# mcp-remote's npm packages' in /usr/share/licenses/npm-packages (above).
# hermes-cleaned writes Node's only when it replaces Hermes' binary, so the
# check here fails the build on a Hermes whose own Node meets the NODE_VERSION
# floor: that binary would ship with no license file. Move NODE_VERSION and
# its digests past it.
#
# The Python packages of the Hermes venv go to
# /usr/share/licenses/python-packages (hack/licenses/python_notices.py): the
# files each installed distribution carries, or, for the few that carry none,
# the text hack/licenses/python-notice-exceptions.txt names. The build fails on
# a distribution with neither, and (`--strict`) on a line of that list for a
# distribution or a version the venv no longer has. It runs here, after this stage's last install
# into the venv; `platform` installs nothing, which
# tests/test_image_python_notices.py holds.
#
# uv's two license files and Cargo.lock are fetched at the release tag of its
# repository, each checked against a digest here. The tag is the version of the
# uv that ships, read from the binary: UV_VERSION in hermes-cleaned is a floor,
# and a Hermes with a newer uv keeps its own. A release that changes either text
# or Cargo.lock fails the check until the digest moves. hack/licenses/cargo_notices.py
# resolves every external crates.io dependency reachable from `uv` against its
# Cargo.lock SHA-256 checksum, writes crate license notices under
# /usr/share/licenses/uv/third_party/, and bundles the verified .crate source
# archives of MPL-2.0 crates under /usr/share/src/uv/. Third-party licenses
# embedded in reachable `uv` workspace crates are fetched and verified from
# hack/licenses/uv-workspace-licenses.txt into /usr/share/licenses/uv/workspace/.
# Temporary files are removed in the same RUN so no lockfile ships in any layer.
#
# Three more are where their projects put them, and the checks hold them
# there: Hermes' own license, mcp-remote's, and the hermes-otel plugin's.
#
# The script comes from a mount on /mnt, a directory the image already has, so
# nothing of it is in the layer. The `chmod` names uv's directory only: the
# script sets the modes of what it writes, and a `chmod` of the whole of
# /usr/share/licenses would copy the notices of the earlier layers into this
# one.
ARG UV_LICENSE_APACHE_SHA256=c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4
ARG UV_LICENSE_MIT_SHA256=1cc45f0d9906624c92d834f7890c75f1f6fc6e5216743a8a26cb089dd0ca72b3
ARG UV_CARGO_LOCK_SHA256=584b9d6ded530b10fc11d48fe2fe12de5c97b170feec08044a6614dcd91e4713
RUN --mount=type=bind,source=hack/licenses,target=/mnt \
    /opt/hermes/.venv/bin/python3 -B /mnt/python_notices.py save /usr/share/licenses/python-packages --exceptions /mnt/python-notice-exceptions.txt --strict && \
    uv_version="$(/usr/local/bin/uv --version | cut -d' ' -f2)" && \
    install -d -m 0755 /usr/share/licenses/uv /usr/share/src /usr/share/src/uv && \
    curl -fsSL --retry 8 --retry-all-errors -o /usr/share/licenses/uv/LICENSE-APACHE "https://raw.githubusercontent.com/astral-sh/uv/${uv_version}/LICENSE-APACHE" && \
    echo "${UV_LICENSE_APACHE_SHA256}  /usr/share/licenses/uv/LICENSE-APACHE" | sha256sum -c - && \
    curl -fsSL --retry 8 --retry-all-errors -o /usr/share/licenses/uv/LICENSE-MIT "https://raw.githubusercontent.com/astral-sh/uv/${uv_version}/LICENSE-MIT" && \
    echo "${UV_LICENSE_MIT_SHA256}  /usr/share/licenses/uv/LICENSE-MIT" | sha256sum -c - && \
    curl -fsSL --retry 8 --retry-all-errors -o /tmp/uv-Cargo.lock "https://raw.githubusercontent.com/astral-sh/uv/${uv_version}/Cargo.lock" && \
    echo "${UV_CARGO_LOCK_SHA256}  /tmp/uv-Cargo.lock" | sha256sum -c - && \
    /opt/hermes/.venv/bin/python3 -B /mnt/cargo_notices.py save /tmp/uv-Cargo.lock /usr/share/licenses/uv --root-package uv --exceptions /mnt/cargo-notice-exceptions.txt --strict --reciprocal-src-dir /usr/share/src/uv --workspace-licenses /mnt/uv-workspace-licenses.txt --workspace-base-url "https://raw.githubusercontent.com/astral-sh/uv/${uv_version}" && \
    rm -f /tmp/uv-Cargo.lock && \
    chmod -R u=rwX,go=rX /usr/share/licenses/uv && \
    chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/uv && \
    test -s /usr/share/licenses/uv/LICENSE-APACHE && test -s /usr/share/licenses/uv/LICENSE-MIT && \
    test -d /usr/share/licenses/uv/third_party && test -s /usr/share/licenses/uv/README && \
    test -s /usr/share/src/uv/README && test ! -e /tmp/uv-Cargo.lock && \
    su -s /bin/sh hermes -c 'test -r /usr/share/licenses/uv/README && test -r /usr/share/licenses/uv/workspace/uv-netrc/LICENSE && test -r /usr/share/src/uv/README' && \
    test -s /usr/share/licenses/node/LICENSE && \
    test -s /usr/share/licenses/npm-packages/README && test -s /usr/share/licenses/python-packages/README && \
    test -s /opt/hermes/LICENSE && test -s /opt/mcp-remote/LICENSE && test -s /opt/defaults/plugins/hermes_otel/LICENSE

# 6. Expose ports shared by all agent gateways
EXPOSE 8642
EXPOSE 9119

# 7. Execution lifecycle
ENTRYPOINT ["/usr/local/bin/agent-entrypoint"]
CMD ["hermes", "gateway", "run"]



# --- AGENT GATEWAY TARGET ---
# One image, one pod, multiple co-located Hermes profiles sharing one PVC:
#   - `default`   = Chat Agent (the front door; receives chat ingress) — synced
#                   from /opt/defaults into $HERMES_HOME at startup, except for
#                   its config.yaml, which is rebuilt from /opt/chat-template
#                   (see docker-entrypoint.sh step 2d).
#   - `platform`  = Platform Agent specialist — scaffolded at startup from
#                   /opt/platform-template (see docker-entrypoint.sh).
#   - `cluster-*` = per-cluster read-only agents — scaffolded at runtime from
#                   /opt/cluster-template (see scripts/cluster_agent_profile.py).
FROM agent-base AS platform

# Base trees this stage never writes to normalize first — including the
# plugin tree's root-ownership barrier — so the ~150MB copy-up layer caches
# across template edits; the staged repo plugins arrive root-owned via the
# final RUN's cp -a. Skills stay in the final RUN with their provenance
# manifest. Not in agent-base: only this stage carries them.
#
# /opt/hermes/hermes_cli is deliberately not on the list. The only files in it
# whose mode is ever in question are the three modules the patch layers write,
# and those state their mode on the instruction that writes them, back in
# agent-base -- where the mode is wrong, and in the one image this stage is not
# a part of. Cost is not the reason either way: a find/chmod over a tree whose
# modes are already correct exports a ~4kB layer, since BuildKit diffs the
# result rather than the syscall.
RUN set -eu; \
    for d in /opt/hermes/plugins /opt/hermes/gateway /opt/hermes/tools; do \
        find "$d" -type d -exec chmod 755 {} + ; \
        find "$d" -type f -exec chmod 644 {} + ; \
    done; \
    chown -R root:root /opt/hermes/plugins; \
    ! command -v tirith

# --- Chat Agent (the `default` profile) ---
# Chat ingress plugins/hooks (session_store, session_otel_bridge, tool_call_audit,
# chat_message_audit) live with the front door that handles ingress.
COPY --chown=hermes:hermes agents/chat/defaults/ /opt/defaults/
COPY agents/chat/SOUL.md agents/chat/AGENTS.md /opt/defaults/
# Self-contained Chat Agent config: it replaces (NOT merges with) the shared-defaults
# config, so the front door stays minimal — router tools only, no cloud/write tools.
#
# It goes to /opt/chat-template rather than /opt/defaults, and the shared-defaults copy
# is removed, so that NOTHING under /opt/defaults is called config.yaml. Entrypoint step
# 2 bulk-copies /opt/defaults onto the PVC with `cp -ru`, and this is the one file there
# the running agent writes to — `/sethome`'s home channel, the monitoring install id,
# saved slash-command preferences. An mtime-driven copy racing an image roll would
# discard all of it. Step 2d copies this template onto a FRESH volume only, and thereafter
# only back-fills keys the live file has lost; the running agent is otherwise the file's
# sole writer, and the operator's settings reach it as a read-only managed-scope overlay
# at /etc/hermes rather than by rewriting it.
COPY --chown=hermes:hermes agents/chat/config.yaml /opt/chat-template/config.yaml
# The second test pins the runtime path of the shared redactor the agent image
# reads with the switch on (DEFAULT_REDACTOR_MODULE); the build-time verifier
# in the agent-base stage ran against a copy, because /opt/defaults did not
# exist there yet. See deploy/docker/patches/credential_redaction.py.
RUN rm -f /opt/defaults/config.yaml && \
    cd /opt/hermes && \
    /opt/hermes/.venv/bin/python3 -c 'import os, sys; from agent import credential_redaction as c; sys.exit(0 if os.path.isfile(c.DEFAULT_REDACTOR_MODULE) else 1)'

# --- Shared scripts (reachable by every profile at $HERMES_HOME/scripts) ---
# Executable scripts are shared, not per-profile: the router (Chat Agent) and the
# platform/cluster tooling all resolve under $HERMES_HOME/scripts.
# One COPY for the two, for the same destination-sharing reason as the three
# below. The bench's shell reader rides in it, because worker_transcript.py
# loads it from its own folder; bench/kube_agents_bench/ stays its one source.
COPY agents/chat/scripts/ agents/platform/scripts/ bench/kube_agents_bench/shell_words.py /opt/defaults/scripts/
# One COPY for the three, not three: this is the chain the layer budget is measured
# against, and it is bounded at 128 — see the layer-budget note at the top of the
# file. They share a destination anyway.
#
#   profile_overlay.py         merges the operator's per-profile config overlays at
#                              startup (entrypoint step 2.7). Shipped as a file rather
#                              than inlined in the entrypoint so it can be unit tested —
#                              see tests/test_profile_overlay.py.
#   profile_plugins.py         links profile-targeted plugin image volumes into their
#                              profile homes (entrypoint step 2.65, and
#                              cluster_agent_profile.py for profiles scaffolded later) —
#                              see tests/test_profile_plugins.py.
#   otel_config.py             points the hermes_otel plugin at the collector the operator
#                              resolved (entrypoint step 4, and cluster_agent_profile.py
#                              for profiles scaffolded later). The plugin does not read
#                              OTEL_EXPORTER_OTLP_ENDPOINT, so without this the endpoint
#                              baked above is the only one that ever takes effect — see
#                              tests/test_otel_config.py.
#   sandbox_mirror.py          pushes the profile directory layout into the shell sandbox
#                              and moves the model's existing files across once (entrypoint
#                              step 5.7, and cluster_agent_profile.py for profiles
#                              scaffolded later). Runs here rather than in the sandbox
#                              because the profile list and the SSH key are both on this
#                              side — see tests/test_sandbox_mirror.py.
#   sqlite_journal_migrate.py  converts the databases Hermes opens through
#                              apply_wal_with_fallback (state.db, kanban.db, the cron,
#                              project, evidence, response, memory and Discord stores),
#                              and the Session KV store the entrypoint names with
#                              --database, out of WAL once the operator pins
#                              database.journal_mode: delete (entrypoint step 1.7 in the
#                              owner, --check in the non-owner's wait). Hermes never
#                              downgrades a database that is already WAL, so without
#                              this the pin reaches only databases created after it —
#                              see tests/test_sqlite_journal_migrate.py.
#   terminal_env_pin.py        copies the managed terminal settings into every profile's
#                              .env and checks with Hermes that scheduled runs resolve the
#                              ssh backend (entrypoint step 4b, fatal; cluster_agent_profile.py
#                              for profiles scaffolded later; --build-check at the end of
#                              this stage). The terminal scope a cron job runs under ignores
#                              the managed config, so without it cron jobs use Hermes'
#                              default local backend — see tests/test_terminal_env_pin.py.
COPY deploy/shared/profile_overlay.py \
     deploy/shared/profile_plugins.py \
     deploy/shared/otel_config.py \
     deploy/shared/sandbox_mirror.py \
     deploy/shared/sqlite_journal_migrate.py \
     deploy/shared/terminal_env_pin.py \
     /opt/defaults/scripts/

# --- Platform Agent specialist profile TEMPLATE (scaffolded at startup) ---
COPY --chown=hermes:hermes agents/platform/SOUL.md \
     agents/platform/AGENTS.md \
     agents/platform/CAPABILITIES.md \
     /opt/platform-template/
COPY --chown=hermes:hermes agents/platform/skills/ /opt/platform-template/skills/

# --- A2A persona content, kept OUTSIDE /opt/platform-template ---
# The bus persona is maintained in a2a/persona/ (a2a/persona/README.md), so
# its skill ships as its own template rather than inside the Platform Agent's,
# and docker-entrypoint.sh step 2.6a-bis overlays it into the platform profile
# on every boot. Step 2.6a's replace-from-image is also why the PVC is not a
# place a skill can live: this template is the only route.
COPY --chown=hermes:hermes a2a/persona/platform/skills/ /opt/a2a-template/skills/

COPY --chown=hermes:hermes agents/platform/cron/ /opt/platform-template/cron/
COPY --chown=hermes:hermes agents/platform/governance/ /opt/platform-template/governance/
# A prompt of the roster may hold a placeholder where its SOP's line count and
# checks-section line range go (agents/platform/cron/README.md, "Hard-coded
# line numbers in prompts"). Write the numbers from the SOPs copied above, so
# the prompt states the geography of the SOP that this image ships. The script
# exits non-zero, and the build stops, if a placeholder would stay.
COPY scripts/generate_sop_geography.py /tmp/generate_sop_geography.py
RUN /opt/hermes/.venv/bin/python3 /tmp/generate_sop_geography.py --fill \
        --roster /opt/platform-template/cron/jobs.json \
        --sop-dir /opt/platform-template/governance && \
    rm /tmp/generate_sop_geography.py
# The specialist's Hindsight connection file. Profile-scoped: a kanban worker
# runs with HERMES_HOME pointed at profiles/platform, and the plugin resolves
# $HERMES_HOME/hindsight/config.json, so the default profile's copy is not
# visible from here. Image-owned and force-synced by the entrypoint, for the
# reason in step 2a.
COPY --chown=hermes:hermes agents/platform/hindsight/ /opt/platform-template/hindsight/

# Copy the Cluster Agent profile TEMPLATE (SOUL, AGENTS, CAPABILITIES, config,
# skills), scaffolded into per-cluster Hermes profiles at runtime by
# scripts/cluster_agent_profile.py. Kept to the Hermes template items so
# agents/cluster/persona/ (shipped in its own persona-cluster image by
# a2a/Dockerfile.persona-cluster) stays out of this image and its build cache.
COPY --chown=hermes:hermes agents/cluster/SOUL.md \
     agents/cluster/AGENTS.md \
     agents/cluster/CAPABILITIES.md \
     agents/cluster/config.yaml \
     /opt/cluster-template/
COPY --chown=hermes:hermes agents/cluster/skills/ /opt/cluster-template/skills/

# Copy the GKE Support Agent (tse) profile TEMPLATE (SOUL, AGENTS,
# CAPABILITIES, config, skills), scaffolded into the optional `tse` Hermes
# profile at runtime when enabled. Kept to the Hermes template items so
# agents/tse/persona/ (shipped in its own persona-tse image by
# a2a/Dockerfile.persona-tse) stays out of this image and its build cache.
COPY --chown=hermes:hermes agents/tse/SOUL.md \
     agents/tse/AGENTS.md \
     agents/tse/CAPABILITIES.md \
     agents/tse/config.yaml \
     /opt/tse-template/
COPY --chown=hermes:hermes agents/tse/skills/ /opt/tse-template/skills/

# Platform config is self-contained (scaffold does not merge again): build it by
# merging the shared defaults base with the platform overrides and bake it into
# the template. This reproduces the exact config the platform ran with as the
# former default profile.
#
# The two ceilings the platform overlay raises are asserted here rather than
# eyeballed, because a merge that dropped either fails silently: the agent falls
# back to the stock default and the only symptom is a run that dies early. They
# are read back the way the agent reads them -- through `load_config_readonly`,
# which deep-merges DEFAULT_CONFIG *under* the file -- so this also proves the
# overlay did not clobber its untouched siblings.
#
# Two COPYs rather than three: the base has to be renamed on the way in (both
# sources are called config.yaml), but the overlay and the merger can share one
# COPY into the staging directory. Layers are budgeted here — see the note at
# the top of the file.
#
# verify_slack_relay_registry_contract.py rides along in that second COPY, and
# runs from the same RUN, for the layer budget alone — it has nothing to do
# with the platform config. It checks the relay patches copied to
# /opt/defaults/scripts above against the Hermes tree they monkeypatch, which
# is why it cannot run in CI: this is the `platform` chain that
# `scripts/check_image_layers.py` measures, so a COPY/RUN pair of its own spends
# two of the layers that check allows. See the
# module docstring for what a failure here means.
#
# verify_card_stop.py rides along too, for the same layer budget, and runs here
# rather than beside verify_kanban_event_routing.py in the agent-base stage
# because it imports session_kv_server.py, which reaches the image only with
# the COPY of /opt/defaults/scripts above. It drives the card stop route
# (POST /v1/sessions/{id}/cards/stop, #3263) against Hermes' real archive_task
# and recompute_ready on a board built with create_task and claim_task, and a
# real worker process started as the dispatcher starts one; see its module
# docstring.
#
# verify_scheduler_failure_line.py rides along for the same two reasons: the
# layer budget, and session_kv_server.py. It is the half of
# verify_chat_relay.py's check 11 that needs the relay and the image's cron
# roster as well as the scheduler: each failure line the scheduler writes still
# carries the words the relay matches, and the roster still reads as daily.
#
# The grep on the roster rides along too: the step after the COPY of the roster
# writes the SOP numbers over the placeholders of a prompt, and this fails the
# build if the roster that the image ships still holds one, so an edit that
# drops that step, or copies the roster again after it, does not ship a prompt
# with a placeholder in it.
#
# The inline import of worker_transcript.py rides along for the layer budget
# too. The module loads the bench's shell reader when it is imported, and the
# assert fails the build when that reader is not the copy in
# /opt/defaults/scripts.
#
# The masked_log.py run rides along for the layer budget too. It starts a
# child the way the entrypoint starts the session store's server, and fails the
# build if the child's output reaches the log without the real redactor's
# masking, or does not reach it at all.
COPY deploy/shared/defaults/config.yaml /tmp/platform-config/base.yaml
COPY agents/platform/config.yaml \
     deploy/docker/merge_configs.py \
     deploy/docker/patches/verify_slack_relay_registry_contract.py \
     deploy/docker/patches/verify_card_stop.py \
     deploy/docker/plugins/verify_scheduler_failure_line.py \
     /tmp/platform-config/
RUN /opt/hermes/.venv/bin/python3 /tmp/platform-config/merge_configs.py /tmp/platform-config/base.yaml /tmp/platform-config/config.yaml && \
    cp /tmp/platform-config/base.yaml /opt/platform-template/config.yaml && \
    cd /opt/hermes && HERMES_HOME=/opt/platform-template /opt/hermes/.venv/bin/python3 -c "\
from hermes_cli.config import load_config_readonly; \
from agent.tool_guardrails import ToolCallGuardrailConfig; \
cfg = load_config_readonly(); \
caps = ToolCallGuardrailConfig.from_mapping(cfg.get('tool_loop_guardrails', {})).loop_caps; \
assert caps.max_web_searches == 200, 'per-card web_search budget lost: %r' % caps.max_web_searches; \
assert caps.max_subagents == 50, 'overlay clobbered max_subagents: %r' % caps.max_subagents; \
assert cfg.get('agent', {}).get('max_turns') == 150, 'worker iteration budget lost: %r' % cfg.get('agent', {}).get('max_turns')" && \
    cd /opt/hermes && PYTHONPATH=/opt/defaults/scripts /opt/hermes/.venv/bin/python3 /tmp/platform-config/verify_slack_relay_registry_contract.py && \
    cd /opt/hermes && PYTHONPATH=/opt/defaults/scripts /opt/hermes/.venv/bin/python3 /tmp/platform-config/verify_card_stop.py && \
    cd /opt/hermes && PYTHONPATH=/opt/defaults/scripts /opt/hermes/.venv/bin/python3 /tmp/platform-config/verify_scheduler_failure_line.py && \
    ! grep -n -F -e '{sop-line-count}' -e '{section-line-range}' /opt/platform-template/cron/jobs.json && \
    cd /opt/hermes && PYTHONPATH=/opt/defaults/scripts /opt/hermes/.venv/bin/python3 -c "\
import worker_transcript as w; \
assert w.SHELL_READER_PATH == '/opt/defaults/scripts/shell_words.py', 'shell reader loaded from %r' % w.SHELL_READER_PATH" && \
    cd /opt/hermes && PYTHONPATH=/opt/defaults/scripts /opt/hermes/.venv/bin/python3 /opt/defaults/scripts/masked_log.py /tmp/platform-config/masked.log -- \
        /opt/hermes/.venv/bin/python3 -c "print('token ya29.' + 'A' * 40 + ' masked-log-check')" && \
    grep -q 'masked-log-check' /tmp/platform-config/masked.log && \
    ! grep -qE 'ya29\.[A-Za-z0-9_.-]{20,}' /tmp/platform-config/masked.log && \
    rm -rf /tmp/platform-config

# Plugins land in the shared plugin root regardless of which profile owns them —
# /opt/hermes/plugins is the only path Hermes resolves them from. The source
# directory records ownership: kube_agents_memory needs the user identity that
# only chat ingress carries, so it lives with the Chat Agent.
# One COPY for the two: they share a destination, and the chain is bounded at
# 128 layers — see the layer-budget note at the top of the file.
# Staged, not copied straight into /opt/hermes/plugins: the late RUN installs
# from here so the base's ~130MB plugin tree stays out of the layer every
# agents/ edit rewrites. `cp -a` merges exactly as the direct COPY did.
COPY agents/platform/plugins/ agents/chat/plugins/ /tmp/repo-plugins/

# NOTE: the platform overlay is no longer merged into /opt/defaults/config.yaml.
# /opt/defaults now belongs to the Chat Agent (`default` profile) and its config
# is copied verbatim above; the platform overlay is merged into
# /opt/platform-template/config.yaml instead (see the RUN block above).

# Normalize what THIS stage added, and install the staged repo plugins —
# normalized before `cp -a` merges them, so they land with the same ownership
# and modes the old combined pass produced. This RUN re-runs on every agents/
# change; the base trees stay in the stage's first RUN, where they cache.
#
# `set -eu` rather than an `&&` chain ending in `|| true`: that trailing `|| true`
# bound to the WHOLE chain, so a failure in any early command short-circuited
# every later chmod and still exited 0 — a build that silently shipped
# unnormalized permissions. Each command must now fail the build loudly.
# Every path below is guaranteed to exist at this point: /opt/hermes/skills and
# /opt/hermes/plugins come from the base image, the rest are COPYed above.
#
# The last steps close out the baked prompt material, and do two things rather
# than one because neither is sufficient alone.
#
# `chown -R root:root` is the barrier. The pod runs the sandbox as uid 10000
# (RunAsUser in the operator's buildDeployment), so up to this line the material
# the agent reads was owned by the uid reading it: /opt/platform-template/skills/*/SKILL.md
# — the agent's own instructions — was writable by the agent, and the entrypoint
# would then propagate a rewrite to every profile on the next boot. It is the layer
# BENEATH the container's read-only root filesystem rather than the only thing
# standing there: hardenedSecurityContext in the operator sets
# readOnlyRootFilesystem on every container it builds, which already turns that
# write into EROFS. What ownership adds is everything that flag does not reach —
# the image run outside this operator, a container someone gives a writable rootfs,
# and the build itself. Root-owned 0644/0755 leaves all of it readable and
# executable by the runtime user and writable by nobody it can reach. The MODE is
# deliberately left as the loops above set it: `cp -a` in the entrypoint's
# sync_profile_skills preserves mode but cannot preserve ownership as non-root, so
# a 0444/0555 tree here would arrive on the PVC read-only and break both the
# profile overlay and the swap's own `rm -rf` of the previous copy. Ownership does
# not travel; mode does. That asymmetry is the whole reason this is a chown.
#
# What it covers is wider than the skill trees, because each of these reaches the
# agent's prompt or its process and none of them is written at runtime:
#
#   - the two template ROOTS, not just their skills/ subdirectories. SOUL.md,
#     AGENTS.md, CAPABILITIES.md, governance/, cron/ and config.yaml sit beside
#     skills/ and are force-synced into the platform profile on every boot by
#     entrypoint step 2.6, and the cluster template's personas are re-copied into
#     every cluster-* profile by its continuation, which also back-fills every
#     key its config.yaml adds. A rewritten SOUL.md is more load-bearing than any
#     single SKILL.md.
#   - /opt/hermes/plugins (barriered by the stage's first RUN; listed for
#     what it covers). It is the only path Hermes resolves plugins from, holding
#     Python imported into the agent's own process — a strictly stronger capability
#     than a SKILL.md. Precompiling does not protect it: a rewritten .py has a
#     newer mtime, so the cached .pyc is invalidated and the modified source is
#     what the next gateway start, MCP child or kanban worker imports.
#   - /opt/defaults/scripts, which holds the shared scripts the entrypoint invokes
#     by absolute path, the sitecustomize.py the operator puts on PYTHONPATH, and
#     verify_skills_provenance.py — the checker for the manifest below. A checker
#     that the checked party can rewrite reports whatever it is told to.
#   - /opt/chat-template, the Chat Agent's config.yaml. It is the template the
#     entrypoint seeds $TARGET_DIR/config.yaml from on a fresh or pristine-upstream
#     volume, and back-fills every ABSENT key from on every boot thereafter (step
#     2d). A key added to the image copy therefore installs itself into the live
#     default-profile config on the next restart and persists — the same
#     rewrite-the-image-copy-and-let-the-entrypoint-propagate-it route the two
#     templates above are covered against, over a file that holds toolsets,
#     plugins.enabled and mcp_servers.
#
# /opt/defaults itself stays hermes-owned, scripts/ aside. It is the Chat Agent's
# own default profile, and while the entrypoint copies it onto the PVC at boot, the
# image copy is still read back afterwards (cron/jobs.json as --image-jobs, plugins/
# by profile scaffolding and by otel_config.py, onboarding/ by the
# bootstrap_onboarding plugin). Root-owned 0644 would still be readable, so the
# exclusion is caution about a directory with several live readers rather than a
# requirement; that residue is recorded in the security reference as not covered
# rather than papered over, and the read-only root filesystem is what closes it in
# a pod.
#
# Nothing at runtime writes to any path in the chown — the entrypoint,
# profile_scaffold.py and cluster_agent_profile.py only ever read from the
# templates, every /opt/defaults/scripts reference in the tree is a read or a
# copy OUT of it into $HERMES_HOME, and every CHAT_TEMPLATE_CONFIG reference is a
# plain `cp` or a read to back-fill from. A plain `cp` gives the destination to
# the copying uid, so the PVC copies stay writable — so root ownership costs
# nothing.
#
# The hermes chown that opens this RUN therefore names only what STAYS
# hermes-owned. The five roots below are COPYed --chown=hermes:hermes already and
# end up root:root regardless, so listing them there too would be extra recursive
# walks per build and two contradictory lines for the next reader.
# /opt/defaults is the exception that has to appear in both: the directory stays
# hermes-owned and only its scripts/ subtree is taken back.
#
# What this does NOT reach, and the security reference records the same way: the
# rest of /opt/hermes — gateway/, tools/ and the venv interpreter this RUN invokes
# — whose ownership comes from the Hermes base image and which nothing here
# asserts. Those are a wider argument than this change, not an oversight it
# covered.
#
# The manifest is the detection half, for what ownership cannot cover — a
# corrupted layer, a bad build, or a code path that ran before the barrier did.
# verify_skills_provenance.py checks it at boot, before anything is copied onto
# the PVC (entrypoint step 1.55). It covers the three skill trees, which are the
# part that grows a file per skill and is rewritten by contributors weekly; the
# personas, plugins and shared scripts get the barrier but not the hash.
#
# A missing tree fails the build rather than being skipped. The boot check refuses
# to start a pod whose tree exists with no manifest inside it, so skipping one here
# would turn a silent ordering slip in this file — a later instruction that recreates
# or restores one of these paths, in this stage or in one built FROM it — into a
# green build and a fleet-wide crash-loop. Everything this loop names
# is COPYed above or comes from the base image, so the failure branch is unreachable
# today and exists to stay that way.
#
# The manifest keeps the 0644 the loops above give every other file, and must: it
# sits INSIDE the tree it describes, so both mechanisms that put a tree on a profile
# copy it too, and both preserve mode — `cp -a` in sync_profile_skills and
# shutil.copytree/copy2 in profile_scaffold.overlay_template. A 0444 manifest
# therefore lands on the PVC owned by uid 10000 with no write bit, and the NEXT
# overlay of that profile reopens it for writing, raising shutil.Error out of
# overlay_template and abandoning every item after `skills` — governance, hindsight
# and the cron merge — behind a WARN. Ownership does not travel; mode does, and
# read-only is the one mode this file must not have.
#
# Generated here rather than in a RUN of its own: agent-base -> platform is the
# deepest chain that ships and it is bounded at 128 layers — see the layer-budget
# note at the top of the file.
#
# Bytecode is INSIDE the manifest, and that is why the second compileall pass runs
# a few lines above it rather than in the RUN it used to have of its own. CPython's
# default invalidation is timestamp-based — source mtime plus size — not a content
# hash, and nothing here passes `--invalidation-mode checked-hash` or sets
# SOURCE_DATE_EPOCH. A .pyc is therefore an independent artifact rather than a
# derivative of the .py beside it: rewrite one while keeping the source's size and
# mtime and the interpreter runs the rewritten bytecode.
# test_an_existing_cache_is_read_even_when_writes_are_suppressed in
# deploy/docker/test_image_startup_contract.py demonstrates that on the host
# interpreter running the suite, not inside this image — it is the CPython
# premise that is pinned there, not this build. Excluding __pycache__ would have
# left a hole in the middle of what the manifest claims to cover, so the order
# is: compile everything, then hash everything.
#
# The entry count is asserted because the generating pipeline's exit status is
# `sort`'s, not `find`'s, and no POSIX sh has pipefail: a find that failed
# half-way would otherwise ship a short manifest and a build that exited 0.
#
# Symlinks abort the build rather than being recorded. `find -type f` tests the
# link, not its target, so a symlink is never in the manifest; the boot check
# treats that asymmetry as tamper evidence and refuses any symlink it finds,
# because a link pointing at matching content hashes identically while what the
# tree loads has moved somewhere the manifest says nothing about. Either the two
# sides agree that a symlink is an anomaly or the check is defeated by one, so a
# base image that starts shipping links has to be discovered here — in a red
# build with the paths printed — rather than in a pod that will not start. No path
# is carved out of that probe, for the same reason nothing is carved out of the
# manifest: an exclusion is a name a link can be given.
#
# --- the compileall pass, folded in above ---
#
# Step 5.7 in `agent-base` compiled /opt/hermes and the stdlib, and states why that
# has to happen at build time at all. It cannot cover what comes after it:
# `agents/platform/plugins/` lands in /opt/hermes/plugins here, so without a second
# pass those modules are the one part of the runtime still re-parsed from source by
# every gateway start, every MCP child and every kanban worker. Everything already
# compiled above is up to date and skipped, so the marginal cost is the handful of
# files this stage introduced. No speedup figure is claimed for the pass on its
# own; the 12.5s -> 6.0s in step 5.7 is the whole tree.
#
# Use the venv's own interpreter — the one that will import these modules. A .pyc
# is only loaded by an interpreter whose magic tag matches the writer's.
#
# No `-o`: the runtime sets neither PYTHONOPTIMIZE nor -O, so it looks for the
# plain `.cpython-NNN.pyc` that a bare compileall writes, not an `.opt-N` one.
# Setting PYTHONOPTIMIZE in the pod later without adding a matching `-o` here would
# quietly put the runtime back to compiling from source. Likewise assumes
# PYTHONPYCACHEPREFIX stays unset (it is), since that would redirect the lookup
# away from the in-tree __pycache__ this writes.
#
# Deliberately NOT extended to /opt/defaults, /opt/platform-template or
# /opt/cluster-template. The entrypoint copies all three onto the PVC at startup,
# and `cp` rewrites the destination mtime, which invalidates a timestamp-validated
# .pyc anyway — it would ship bytes that are guaranteed to be ignored.
#
# It sits after the chmod loops so the generated __pycache__ directories are not
# swept up by the `*/scripts/*` chmod 755, and before the manifest loop so its
# output is hashed. They land root-owned 0644/0755 from the build umask, which is
# what the rest of /opt/hermes already is and is readable by the runtime uid.
#
# Its failure branch reports rather than aborting, which is not the `|| true` this
# block warns against above: that one masked failures of unrelated commands in the
# same chain. This is one command whose only effect is a cache. A module that will
# not precompile — a py2 relic or a conditionally-invalid file, which large
# vendored trees routinely carry — simply compiles at import as it does today.
# `set -eu` still governs everything else. A file it fails to compile is a file the
# manifest then records as source-only, which is correct: there is no bytecode to
# account for.
RUN set -eu; \
    chown -R hermes:hermes /opt/defaults; \
    for d in /opt/defaults /opt/hermes/skills /opt/cluster-template /opt/tse-template /opt/platform-template /opt/chat-template /opt/a2a-template /tmp/repo-plugins; do \
        find "$d" -type d -exec chmod 755 {} + ; \
        find "$d" -type f -exec chmod 644 {} + ; \
    done; \
    find /opt/defaults/scripts -type f -exec chmod 755 {} + ; \
    for d in /opt/hermes/skills /opt/platform-template /opt/cluster-template /opt/tse-template; do \
        find "$d" -path '*/scripts/*' -type f -exec chmod 755 {} + ; \
    done; \
    cp -a /tmp/repo-plugins/. /opt/hermes/plugins/; \
    rm -rf /tmp/repo-plugins; \
    /opt/hermes/.venv/bin/python3 -m compileall -q /opt/hermes \
      || echo "WARN: some modules under /opt/hermes did not precompile; they will compile at import, as they do without this step" >&2; \
    for d in /opt/hermes/skills /opt/platform-template/skills /opt/cluster-template/skills /opt/tse-template/skills /opt/a2a-template/skills; do \
        [ -d "$d" ] \
            || { echo "$d does not exist at manifest generation; the boot check refuses to start a pod whose skill tree has no manifest inside it, so shipping this image would crash-loop the fleet" >&2; exit 1; }; \
        [ -z "$(find "$d" -type l -print -quit)" ] \
            || { echo "$d contains a symlink; the manifest records -type f only and the boot check refuses any symlink it finds, so this would fail every pod: $(find "$d" -type l | head -n 3)" >&2; exit 1; }; \
        n="$(cd "$d" && find . -type f ! -name skills_manifest.sha256 | wc -l)"; \
        ( cd "$d" && find . -type f ! -name skills_manifest.sha256 \
            -exec sha256sum {} + | LC_ALL=C sort -k 2 > skills_manifest.sha256 ); \
        [ "$(wc -l < "$d/skills_manifest.sha256")" -eq "$n" ] \
            || { echo "manifest for $d has $(wc -l < "$d/skills_manifest.sha256") entries, expected $n" >&2; exit 1; }; \
        chmod 644 "$d/skills_manifest.sha256"; \
    done; \
    chown -R root:root /opt/hermes/skills /opt/platform-template /opt/cluster-template /opt/tse-template /opt/chat-template /opt/a2a-template /opt/defaults/scripts; \
    cd /opt/hermes && /opt/hermes/.venv/bin/python3 -m tools.skill_manage_image_owned --check-roots

# Guard: nothing that carries a cluster credential may come back into this image.
#
# It rides at the end of the stage that produces the shipped agent image, so it
# sees everything `agent-base` and `platform` wrote between them. `agent-base`'s
# own loop catches a real binary at the point git is purged; this one catches the
# other way cluster tooling comes back, which is a credential-proxy symlink.
#
# Worth a guard because reinstating one is a two-word diff with no visible
# effect, and what it produces is a credentialed command running in the pod that
# holds the Workload Identity — succeeding, silently, in the container #737
# exists to take that capability away from. Nothing else in the build or the
# test suite would report it.
#
# The same RUN asks the Hermes this image ships whether terminal_env_pin.py's .env
# copy still sends a profile's scheduled runs to the ssh sandbox, including over a
# backend the profile's config.yaml still sets. It is in this RUN rather
# than its own because the chain is at the layer ceiling. It fails the build when
# the copy stops working, and only warns when Hermes resolves ssh without the copy,
# because the copy still agrees then and a failure would block the Hermes bump.
#
# It also asks that Hermes for the context-file cap each profile's shipped
# config.yaml gives it, on the unknown-window path (no context_length), and fails
# the build if that profile's SOUL.md is longer. Hermes keeps only the head and
# tail of a file over the cap, so a persona that outgrows it, or a renamed or
# ignored context_file_max_chars, would otherwise drop the middle of the prompt
# with nothing but a log line. Each check runs in a scratch HERMES_HOME holding a
# copy of the template's config.yaml, so Hermes writes nothing into the template.
#
# The RUN also fails the build if npm, npx or corepack is back on PATH or an npm
# tree is back anywhere: hermes-pruned leaves them out of the copy agent-base
# starts from, and a later install could bring them back.
#
# It fails the build if python3-venv or one of the two wheel packages it brings
# is installed again, or /usr/share/python-wheels is there: hermes-cleaned
# purges them, and a later `apt-get install` could bring them back.
#
# It fails the build on a lockfile anywhere in the image, and on a test under
# /opt outside the venv, mcp-remote's packages and the document skills' suites,
# which stay. The comment above hermes-cleaned says why neither ships and where
# each is left out; this is the check that sees this repository's own trees,
# where a pattern dropped from .dockerignore would show. It does not look for
# this repository's `testdata` directories, which .dockerignore also leaves
# out: only tests/test_images_ship_no_tests_or_lockfiles.py holds that
# pattern. A `fixtures` directory is not a test here: its files ship.
#
# The same --build-check also reads the terminal tool's default call timeout out
# of this Hermes (TERMINAL_TIMEOUT in tools/terminal_tool.py) and fails the build
# when /opt/defaults/scripts/cluster_preflight.sh's mirror of it disagrees: the
# preflight budgets its brokered calls under that default, and a Hermes bump that
# moves it has to move the mirror with it rather than leave the preflight to be
# killed by the tool before it prints its JSON.
RUN set -eu; \
    for program in ffmpeg ffprobe gcc cc g++ c++ cpp make cmake ld as docker Xvfb; do \
      if command -v "${program}" >/dev/null 2>&1; then echo "purged in hermes-cleaned and back in the image: ${program}" >&2; exit 1; fi; \
    done; \
    for program in dig nslookup host; do \
      if command -v "${program}" >/dev/null 2>&1; then echo "dnsutils was dropped from agent-base and is back in the image: ${program}" >&2; exit 1; fi; \
    done; \
    for package in bind9-libs liblmdb0 libxml2; do \
      if dpkg-query -W -f='${db:Status-Abbrev}' "${package}" 2>/dev/null | grep -q '^ii'; then echo "a package brought ${package} back; it came only with dnsutils" >&2; exit 1; fi; \
    done; \
    test ! -e /opt/hermes/.playwright; \
    for package in python3-venv python3-pip-whl python3-setuptools-whl; do \
      if dpkg-query -W -f='${db:Status-Abbrev}' "${package}" 2>/dev/null | grep -q '^.i'; then echo "purged in hermes-cleaned and back in the image: ${package}" >&2; exit 1; fi; \
    done; \
    test ! -e /usr/share/python-wheels; \
    test ! -e /root/.cache; test ! -e /root/.npm; \
    for program in npm npx corepack; do \
      if command -v "${program}" >/dev/null 2>&1; then echo "left out of agent-base and back in the image: ${program}" >&2; exit 1; fi; \
    done; \
    test -z "$(find / -xdev -path /proc -prune -o -type d -name npm -path '*/node_modules/npm' -print -quit)"; \
    leftover="$(find / -xdev \( -name uv.lock -o -name package-lock.json -o -name .package-lock.json -o -name npm-shrinkwrap.json -o -name pnpm-lock.yaml -o -name yarn.lock -o -path /opt/hermes/pyproject.toml \) -print | head -n 5)"; \
    test -z "${leftover}" || { echo "a lockfile or Hermes' project file is in the image: ${leftover}" >&2; exit 1; }; \
    leftover="$(find /opt \( -path /opt/hermes/.venv -o -path /opt/mcp-remote/node_modules -o -path '/opt/hermes/skills/productivity/*/tests' \) -prune -o \( -type d \( -name tests -o -name __tests__ -o -name tests-js \) -o -type f \( -name 'test_*.py' -o -name conftest.py -o -name '*.test.*' \) \) -print | head -n 5)"; \
    test -z "${leftover}" || { echo "a test is in the image: ${leftover}" >&2; exit 1; }; \
    test -z "$(find / -xdev \( -iname 'python_telegram_bot*' -o -iname 'python-telegram-bot*' -o -path '*/telegram/ext/_application.py' \) -print -quit)"; \
    /opt/hermes/.venv/bin/python3 -c "import importlib.util; assert importlib.util.find_spec('telegram') is None, 'python-telegram-bot is importable'"; \
    test -z "$(find / -xdev \( -iname '*pillow_heif*' -o -iname '*pillow-heif*' -o -name 'libx265*' -o -name 'libheif*' -o -name 'libde265*' \) -print -quit)"; \
    /opt/hermes/.venv/bin/python3 -c "import importlib.util; assert importlib.util.find_spec('pillow_heif') is None, 'pillow-heif is importable'"; \
    if [ -e /opt/credential-proxy ]; then \
      echo "credential-proxy shims are back in the agent image: /opt/credential-proxy exists" >&2; \
      exit 1; \
    fi; \
    for binary in gcloud kubectl gh git helm k9s yq leeway; do \
      if command -v "${binary}" >/dev/null 2>&1; then \
        echo "cluster tooling is back in the agent image: ${binary}" >&2; \
        exit 1; \
      fi; \
    done; \
    /opt/hermes/.venv/bin/python3 /opt/defaults/scripts/terminal_env_pin.py --build-check; \
    for profile in /opt/chat-template:/opt/defaults /opt/platform-template:/opt/platform-template /opt/cluster-template:/opt/cluster-template /opt/tse-template:/opt/tse-template; do \
      config_dir="${profile%%:*}"; soul="${profile#*:}/SOUL.md"; \
      scratch="$(mktemp -d)"; \
      cp "${config_dir}/config.yaml" "${scratch}/config.yaml"; \
      HERMES_HOME="${scratch}" /opt/hermes/.venv/bin/python3 -c "\
import pathlib, sys; \
from agent.prompt_builder import _get_context_file_max_chars; \
from agent.title_generator import _auto_title_enabled; \
soul, config = sys.argv[1], sys.argv[2]; \
size = len(pathlib.Path(soul).read_text(encoding='utf-8').strip()); \
cap = _get_context_file_max_chars(); \
assert size <= cap, '%s is %d chars, over the %d-char context-file cap Hermes takes from %s, so the prompt would carry it truncated' % (soul, size, cap, config); \
assert not _auto_title_enabled(), '%s leaves Hermes auto-titling enabled, risking 400 on Vertex minimal thinking (#2523)' % config" \
        "${soul}" "${config_dir}/config.yaml"; \
      rm -rf "${scratch}"; \
    done

USER 10000:10000

# The build this image came from, for the `User-Agent` that remote MCP calls
# carry. Hermes resolves `${KUBE_AGENTS_VERSION}` in an `mcp_servers` entry's
# `args` from the agent process environment, so the value has to be on the
# container rather than only in the config -- see the `--header` argument on the
# mcp-remote entries in deploy/shared/defaults/config.yaml.
#
# Last instruction in the stage, not beside the ARGs at the top: the value
# changes on every commit, and an ENV that early would invalidate the whole
# `platform` chain's cache on every build. ENV writes no filesystem diff, so it
# costs nothing against the layer budget.
#
# `dev` is the default (declared with the other build args above) because an
# unset build arg must still produce a well-formed header. The publish workflows
# pass the commit SHA the image is tagged with, so a User-Agent on the wire
# names the exact image.
ARG KUBE_AGENTS_VERSION
ENV KUBE_AGENTS_VERSION=${KUBE_AGENTS_VERSION}

# --- CREDENTIAL PROXY TOOLING ---
# Everything the credential proxy needs that is not agent source: an
# interpreter and its pinned packages, the credential-aware CLIs, the Envoy
# binary and its config, the two Go binaries start-services supervises, and the
# container's entrypoint.
#
# FROM the Ubuntu base, not FROM agent-base. This is the one image that holds
# real credentials, and nothing it runs is Hermes: start-services launches
# Python scripts from /opt/defaults/scripts, Envoy and two static Go
# binaries, and the scripts' only reference to a Hermes module is a guarded
# import the broker never reaches. Built on agent-base it carried the whole
# Hermes filesystem anyway -- Node, a browser, compilers, kernel headers, about
# 150 Python distributions at whatever versions Hermes' resolver picked -- and
# every one of those was in reach of a process holding the install's tokens.
# Here the package set is declared: the apt list below, the pinned CLIs, and
# deploy/docker/credential-proxy-requirements.txt.
#
# The base is the Ubuntu 26.04 LTS image pinned in images.json (restricted to
# main and universe components). gcloud does not use the system Python: the
# google-cloud-cli package carries its own interpreter.
#
# What the stage keeps from the image it replaces, because something outside
# the image depends on it:
#   - uid 10000 `hermes` and gid 10000 `hermes`, with the passwd entry the
#     Hermes image gave them. The operator runs every container of this image
#     as uid 10000, and the broker pod sets no runAsGroup, so the primary group
#     comes from this entry.
#   - /opt/hermes/.venv/bin/python3, as a symlink to the interpreter. Nothing
#     in the image uses it (start-services names /usr/local/bin/python3). The
#     end-to-end tests, scripts/exec_tunnel.py and the bench tools `kubectl
#     exec` that path in a running container, on installs of either lineage.
#     The operator names it as the command of the scope publisher's Job, which
#     runs from this image.
#   - procps: start-services signals its supervisors' children with pkill.
#     curl is not kept: the build downloads with it, and the last RUN of
#     this stage removes it. feedback_summary.py reads the broker's /metrics
#     with python3 through `kubectl exec`.
#   - /usr/local/bin/a2a, the A2A bus CLI. The image carried it by inheritance,
#     and start-services is where a broker-side process that runs it starts.
# What it drops: the agent entrypoint, the curator binary, the Hermes ENV and
# WORKDIR, `VOLUME /opt/data`, and every other file of the Hermes image.
#
# Order within this stage is cache order, not reading order: the CLI install is
# first because it is the most expensive and the least likely to change, the
# Python packages follow, and the COPYs come last in the order they churn.
# /etc/envoy and the other directories are made in the RUNs rather than by a
# COPY, because a `--chmod`ed COPY propagates its file mode to the parents it
# creates and 0644 on a directory is not traversable by the runtime uid.
FROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION} AS proxy-tools

# The two the Hermes image set and the processes here ran under: unbuffered
# output, so a log line reaches the container log when it is written, and no
# bytecode writes, which the read-only root filesystem would refuse anyway.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# The credential-aware CLIs, each at a stated version. Dependabot maintains the
# Python lock below and has no view of an ARG: gcloud and kubectl stay a bump by
# hand in this block, while gh's pins (global GH_VERSION, GH_MODULE_SUM in
# gh-builder, and GH_LICENSE_SHA256 below) are reported weekly by
# scripts/tool_pin_report.py.
#
# gcloud and its GKE auth plugin come from Google's apt repository at one
# version; apt verifies them against the repository key, which is fetched as
# the armoured file apt reads directly, so no gnupg is installed to convert it.
#
# kubectl is the upstream release binary at the shell sandbox's pin and
# checksums (deploy/sandbox/Dockerfile owns the reasoning for the version;
# tests/test_credential_proxy_requirements.py holds the two pins equal). The
# apt `kubectl` package this replaces is a dispatcher that ships a client for
# every supported minor, about 400MB installed, at whatever version the day's
# build resolved.
#
# gh is compiled from its pinned Go module in gh-builder and copied to
# /usr/bin/gh below. The broker passes `gh api` one flag an older gh rejects,
# on the read of a pull request's diff (`cli_raw_read_args` on the forge in
# agents/platform/scripts/providers/github/forge.py says why). The code and the
# binary ship in this one image, so the check after the COPY is what keeps a
# pin moved back below that flag from shipping: the build fails instead of
# every diff read.
#
# gsutil's tests come out of Google's package in the layer that installs it, so
# no layer holds them: the tests of gsutil and of each library it vendors, about
# 1,600 files and 30MB, where a secret scanner reports the sample credentials.
# gsutil imports every module of gslib/commands when it starts, and the `test`
# command there imports gslib.tests, so that one command goes with them;
# without it gsutil still starts, which the two commands after the removal
# prove, the second for `gcloud storage`. Only gsutil's tree is touched:
# elsewhere in the SDK a directory named `test` is a command group
# (`gcloud firebase test`). What goes is each directory and file that carries
# a test name, plus vendored `requirements*.txt` manifests that scanners report
# against unused legacy pins (`boto` `requests`/`rsa`, `pyasn1-modules`). A
# vendored library's single module named `test.py` (chardet, crcmod, fasteners)
# stays, because no name here is `test.py`.
ARG GCLOUD_VERSION=595.0.0
ARG KUBECTL_VERSION=1.38.0
ARG KUBECTL_SHA256_AMD64=1926169e7cc6b4db41157ea544fb523ef2bf610602d2685839e5628fea9c6cdd
ARG KUBECTL_SHA256_ARM64=221b7e17e75568a6b65f8c73e8c2db5392784c0083328b83e9c80e603817eee0
ARG GH_VERSION
# The license files of the software here that no OS package brings, under
# /usr/share/licenses/<name>. kubectl's are the LICENSES tree of
# kubernetes.tar.gz, the small archive of the same release on dl.k8s.io, as in
# the shell sandbox (tests/test_image_tool_notices.py holds the images' digests
# equal). gh is copied from gh-builder and the envoy image has no license
# file, so each project's own files come from its release tag checked against a
# digest here (gh's LICENSE, Envoy's LICENSE and NOTICE). Transitive notices for
# gh's Go modules (and the verified MPL-2.0 source zip for hashicorp/go-version)
# are built in gh-builder; transitive notices for Envoy's compiled-in C++,
# API proto, and Rust standard library dependencies are generated by
# hack/licenses/envoy_notices.py, committed under hack/licenses/envoy/, and
# verified against ENVOY_VERSION and /usr/local/bin/envoy below. Rust crates
# for Envoy's builtin dynamic-module extensions are fetched from Envoy's pinned
# Cargo.lock into /usr/share/licenses/envoy/rust/ via cargo_notices.py.
# google-cloud-cli is a .deb package with its own copyright file, and carries
# the license files of what it bundles inside /usr/lib/google-cloud-sdk.
# ENVOY_VERSION pins the image by tag and digest (v1.2.3@sha256:...); the tag
# half is the release the two files are read from.
ARG ENVOY_VERSION
ARG KUBERNETES_TAR_SHA256=b6ce0b9ed3e26ef809c057b5397e43370cf163d0d2f042d5e0790042d3a98b76
ARG GH_LICENSE_SHA256=6da4adc42392c8485e40b4251c7e332fc3352df1947c9ffade71dd60b14a7a4f
ARG ENVOY_LICENSE_SHA256=cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30
ARG ENVOY_NOTICE_SHA256=329d90738f1ee3633da8e7439ea6f9624ec6274a9cbd72437aafa0e8df9de32e
ARG ENVOY_CARGO_LOCK_SHA256=5d56bce0f6c04ebf961e2b23405b61920b778a1e1ac5413be2c733e5fb75aac1
# `apt-get upgrade` because `install` leaves a package the Ubuntu base already
# holds at the base's version, even when Ubuntu has published a security
# update for it (openssl, for one). It runs on the same `apt-get update` as the
# install, so both take the newest version the restricted `main` and `universe`
# Ubuntu sources (resolute, resolute-updates and resolute-security) offer when
# the layer is built.
# `upgrade` installs no new package, so it says nothing about an update that
# needs one and leaves it out: the commands after it fail the build if a
# package is on hold or kept back, as hermes-cleaned does. The simulation is
# captured first, so that one which fails stops the RUN and is not read as
# "nothing kept back".
#
# The layer reads the live archive, not the DEBIAN_SNAPSHOT day. The ARG is
# declared so that a build which reuses layers from a cache runs this one
# again when the date moves: the edit that takes newer security fixes into
# the agent image takes them into this image too. The first command only
# puts the date in the build log.
ARG DEBIAN_SNAPSHOT
# The Ubuntu base image carries /usr/bin/pebble, a Go binary that no package
# owns and that nothing in this image starts. The first commands remove it and
# its state directory, so a scan of the image's file system reports none of
# its findings. The base layer keeps the bytes, so the image is no smaller.
# The build fails if a later base has a package that owns the file, which
# needs a purge and not a file removal, or if a `pebble` is still on PATH.
RUN : "Ubuntu packages as the archive has them, layer rebuilt when DEBIAN_SNAPSHOT (${DEBIAN_SNAPSHOT}) moves" && \
    ! dpkg -S /usr/bin/pebble >/dev/null 2>&1 && \
    rm -f /usr/bin/pebble && \
    rm -rf /var/lib/pebble && \
    ! command -v pebble && \
    sed -i 's|^Components: .*|Components: main universe|' /etc/apt/sources.list.d/ubuntu.sources && \
    ! grep -Eq '^Components:.*\b(restricted|multiverse)\b' /etc/apt/sources.list.d/ubuntu.sources && \
    apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends && \
    test -z "$(apt-mark showhold)" && \
    simulated="$(apt-get -s dist-upgrade)" && \
    if printf '%s\n' "${simulated}" | grep -q '^Inst'; then echo "the upgrade kept a package back" >&2; exit 1; fi && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      git \
      procps \
      python3 && \
    ln -sf /usr/bin/python3 /usr/local/bin/python3 && \
    curl -fsSL --retry 8 --retry-all-errors -o /usr/share/keyrings/cloud.google.asc https://packages.cloud.google.com/apt/doc/apt-key.gpg && \
    echo "deb [signed-by=/usr/share/keyrings/cloud.google.asc] https://packages.cloud.google.com/apt cloud-sdk main" > /etc/apt/sources.list.d/google-cloud-sdk.list && \
    apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      "google-cloud-cli=${GCLOUD_VERSION}-0" \
      "google-cloud-cli-gke-gcloud-auth-plugin=${GCLOUD_VERSION}-0" && \
    GSUTIL=/usr/lib/google-cloud-sdk/platform/gsutil && \
    test -f "${GSUTIL}/gslib/commands/test.py" && test -d "${GSUTIL}/gslib/tests" && \
    find "${GSUTIL}" -type d \( -name tests -o -name test -o -name tests_async -o -name system_tests -o -name testdata \) -prune -exec rm -rf {} + && \
    find "${GSUTIL}" -type f \( -name 'test_*.py' -o -name '*_test.py' -o -name conftest.py -o -name 'test_*.pyc' -o -name '*_test.*.pyc' -o -name 'requirements*.txt' \) -delete && \
    rm -f "${GSUTIL}/gslib/commands/test.py" "${GSUTIL}"/gslib/commands/__pycache__/test.*.pyc && \
    scratch="$(mktemp -d)" && \
    HOME="${scratch}" CLOUDSDK_CONFIG="${scratch}/gcloud" gsutil version -l >/dev/null && \
    HOME="${scratch}" CLOUDSDK_CONFIG="${scratch}/gcloud" gcloud storage ls --help >/dev/null && \
    rm -rf "${scratch}" && \
    ARCH=$(dpkg --print-architecture) && \
    case "${ARCH}" in \
      amd64) KUBECTL_SHA256="${KUBECTL_SHA256_AMD64}" ;; \
      arm64) KUBECTL_SHA256="${KUBECTL_SHA256_ARM64}" ;; \
      *) echo "no kubectl checksum pinned for ${ARCH}" >&2; exit 1 ;; \
    esac && \
    curl -fsSL --retry 8 --retry-all-errors -o /usr/local/bin/kubectl "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/${ARCH}/kubectl" && \
    echo "${KUBECTL_SHA256}  /usr/local/bin/kubectl" | sha256sum -c - && \
    chmod 0755 /usr/local/bin/kubectl && \
    install -d -m 0755 /usr/share/licenses/kubectl /usr/share/licenses/gh /usr/share/licenses/envoy /usr/share/src /usr/share/src/gh && \
    curl -fsSL --retry 8 --retry-all-errors -o /tmp/kubernetes.tar.gz "https://dl.k8s.io/v${KUBECTL_VERSION}/kubernetes.tar.gz" && \
    echo "${KUBERNETES_TAR_SHA256}  /tmp/kubernetes.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/kubernetes.tar.gz --no-same-owner --strip-components=2 -C /usr/share/licenses/kubectl kubernetes/LICENSES && \
    rm -f /tmp/kubernetes.tar.gz /usr/share/licenses/kubectl/OWNERS && \
    curl -fsSL --retry 8 --retry-all-errors -o /usr/share/licenses/gh/LICENSE "https://raw.githubusercontent.com/cli/cli/v${GH_VERSION}/LICENSE" && \
    echo "${GH_LICENSE_SHA256}  /usr/share/licenses/gh/LICENSE" | sha256sum -c - && \
    curl -fsSL --retry 8 --retry-all-errors -o /usr/share/licenses/envoy/LICENSE "https://raw.githubusercontent.com/envoyproxy/envoy/${ENVOY_VERSION%%@*}/LICENSE" && \
    echo "${ENVOY_LICENSE_SHA256}  /usr/share/licenses/envoy/LICENSE" | sha256sum -c - && \
    curl -fsSL --retry 8 --retry-all-errors -o /usr/share/licenses/envoy/NOTICE "https://raw.githubusercontent.com/envoyproxy/envoy/${ENVOY_VERSION%%@*}/NOTICE" && \
    echo "${ENVOY_NOTICE_SHA256}  /usr/share/licenses/envoy/NOTICE" | sha256sum -c - && \
    chmod -R u=rwX,go=rX /usr/share/licenses/kubectl /usr/share/licenses/gh /usr/share/licenses/envoy && \
    test -s /usr/share/licenses/kubectl/LICENSE && test -d /usr/share/licenses/kubectl/vendor && \
    test -s /usr/share/licenses/gh/LICENSE && \
    test -s /usr/share/licenses/envoy/LICENSE && test -s /usr/share/licenses/envoy/NOTICE && \
    rm -rf /var/lib/apt/lists/* && \
    mkdir -p /etc/envoy

# The Python packages, and nothing the lock does not name: --require-hashes
# refuses a requirement without a pinned version and a hash, and a dependency
# the lock leaves out is such a requirement, so an incomplete lock fails here.
#
# pysocks is for httplib2, the transport under google-api-python-client (the
# broker's Google Chat API client): without it httplib2 ignores HTTPS_PROXY and
# connects directly, so behind an outbound proxy (spec.proxy) the broker's Chat
# API calls never reach the proxy. The check after the install fails the build
# if httplib2 loses its proxy support.
#
# Then the bytecode. The base image ships none, PYTHONDONTWRITEBYTECODE is set
# and the root filesystem is read-only at run time, so without this pass every
# start of every process here would compile the standard library and the
# packages from source and keep nothing. The Hermes venv this replaces was
# precompiled for the same reason. compileall's status is ignored because one
# unparseable fixture in a package fails it; the two counts after it are the
# check, the standard library's own files first and the packages second.
#
# pip goes once it has checked what it installed: nothing here installs a
# package at run time, and the installer and the libraries it vendors are not
# something the credential container needs to hold. python3-pip is installed
# transiently in this RUN and purged right after `pip check` with
# `apt-get purge -y --auto-remove` so no pip files remain in an earlier layer;
# Ubuntu's apt python3 ships no ensurepip bundle. The checks after the purge
# fail the build if a pip wheel is left under /usr (outside google-cloud-sdk),
# if pip imports, or if ensurepip can still install one. That is this interpreter
# only: the google-cloud-cli package ships an interpreter of its own under
# /usr/lib/google-cloud-sdk/platform, with its own pip, and this stage leaves
# that as Google ships it.
#
# Last, the package the Hermes copy leaves out for its licence (see the
# no-telegram block in agent-base) is not here either.
#
# Between the two, the license files of each distribution the lock installed
# go to /usr/share/licenses/python-packages (hack/licenses/python_notices.py),
# and the build fails on a distribution that carries none. It runs once pip is
# gone, so the directory lists what ships. The script comes from a mount on
# /mnt, a directory the base image has, so nothing of it is in the layer.
COPY deploy/docker/credential-proxy-requirements.txt /tmp/credential-proxy-requirements.txt
RUN --mount=type=bind,source=hack/licenses,target=/mnt \
    DEBIAN_FRONTEND=noninteractive apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3-pip && \
    python3 -m pip install --break-system-packages --no-cache-dir --disable-pip-version-check --require-hashes --only-binary :all: \
      -r /tmp/credential-proxy-requirements.txt && \
    rm -f /tmp/credential-proxy-requirements.txt && \
    python3 -m pip check && \
    DEBIAN_FRONTEND=noninteractive apt-get purge -y --auto-remove python3-pip && \
    rm -rf /var/lib/apt/lists/* && \
    test -z "$(find /usr -xdev -path /usr/lib/google-cloud-sdk -prune -o -iname 'pip-*.whl' -print -quit)" && \
    ! python3 -c "import pip" 2>/dev/null && \
    ! python3 -m ensurepip >/dev/null 2>&1 && \
    python3 -B /mnt/python_notices.py save /usr/share/licenses/python-packages && \
    python3 -c "import httplib2; \
assert httplib2.socks is not None, 'httplib2 has no proxy support: PySocks is not importable'; \
assert httplib2.ProxyInfo(httplib2.socks.PROXY_TYPE_HTTP, 'proxy.invalid', 3128).isgood(), 'httplib2 would ignore a configured proxy'" && \
    STDLIB="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["stdlib"])')" && \
    PURELIB="$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" && \
    [ -d "$STDLIB" ] && [ -d "$PURELIB" ] && \
    { python3 -m compileall -q -j 0 "$STDLIB" "$PURELIB" || true; } && \
    [ "$(find "$STDLIB" -name '*.pyc' -not -path "$PURELIB/*" | head -500 | wc -l)" -ge 500 ] && \
    [ "$(find "$PURELIB" -name '*.pyc' | head -1000 | wc -l)" -ge 1000 ] && \
    test -z "$(find / -xdev \( -iname 'python_telegram_bot*' -o -iname 'python-telegram-bot*' -o -path '*/telegram/ext/_application.py' \) -print -quit)" && \
    python3 -c "import importlib.util; assert importlib.util.find_spec('telegram') is None, 'python-telegram-bot is importable'"

# The users, and the directories no COPY may create.
#
# uid 10000 is the one every container of this image runs as; the name, group,
# home and shell are the Hermes image's, which this image used to inherit. An
# unknown uid is a passwd lookup that fails, and gcloud, gh and git all do one.
# uid 10001 `credential-proxy` is the uid earlier operators ran the proxy as
# beside the agent; it keeps its name for an install that still does. Its group
# is hermes (gid 10000) too, the fsGroup of every volume these pods mount.
#
# /opt/defaults is 0755, not narrower: placed beside the shell sandbox this
# container has run as uid 1000, the sandbox login, and a directory `other`
# cannot traverse makes every script under it unreachable for such a uid.
# Nothing below it is a secret: it is the same scripts the agent image ships.
#
# The symlink is the compatibility path this stage's header describes; the last
# line proves it resolves to the interpreter that holds the packages.
RUN groupadd --gid 10000 hermes && \
    useradd --no-log-init --no-create-home --uid 10000 --gid 10000 \
      --home-dir /opt/data --shell /bin/sh hermes && \
    useradd --no-log-init --no-create-home --uid 10001 --gid 10000 \
      --home-dir /tmp/credential-proxy --shell /usr/sbin/nologin credential-proxy && \
    mkdir -p -m 0755 /opt/defaults /usr/local/share/kube-agents /opt/hermes/.venv/bin && \
    chmod 0755 /opt/defaults && \
    ln -s /usr/local/bin/python3 /opt/hermes/.venv/bin/python3 && \
    /opt/hermes/.venv/bin/python3 -c "import sys, yaml; assert sys.prefix == '/usr', sys.prefix"

COPY --from=envoy-bin --chmod=0755 /usr/local/bin/envoy /usr/local/bin/envoy
# The event watcher and the drift detector, which start-services supervises in
# the gateway pod's agent-api-auth container. Static binaries; the agent image
# carries the same two from the same builder stage.
COPY --from=watcher-builder --chmod=0755 /workspace/k8s-event-watcher /workspace/drift-detector /usr/local/bin/
COPY --from=watcher-builder /workspace/licenses/ /usr/share/licenses/kube-agents/k8s-operator/
# The a2a CLI, from the stage that builds it for the agent image: the broker's
# side of the A2A bus runs it from start-services. A static binary. Not
# curator, which nothing here runs.
# tests/test_credential_proxy_requirements.py holds every /usr/local/bin
# program start-services runs to an instruction in these stages.
# Each builder's license notices come with its binaries, to the paths the agent
# image has them at. The a2a stage collects a set for a2a alone, which is the
# one here: its README names the one binary this image has.
COPY --from=a2a-builder --chmod=0755 /workspace/bin/a2a /usr/local/bin/a2a
COPY --from=a2a-builder /workspace/licenses-a2a/ /usr/share/licenses/kube-agents/a2a/
COPY --from=gh-builder --chmod=0755 /out/gh /usr/bin/gh
COPY --from=gh-builder /out/licenses/ /usr/share/licenses/gh/
COPY --from=gh-builder /out/src/ /usr/share/src/gh/
COPY hack/licenses/envoy/third_party/ /usr/share/licenses/envoy/third_party/
COPY hack/licenses/envoy/README /usr/share/licenses/envoy/README
RUN --mount=type=bind,source=hack/licenses,target=/mnt \
    gh api --help | grep -q -- --allow-escape-sequences && \
    curl -fsSL --retry 8 --retry-all-errors -o /tmp/envoy-Cargo.lock "https://raw.githubusercontent.com/envoyproxy/envoy/${ENVOY_VERSION%%@*}/Cargo.lock" && \
    echo "${ENVOY_CARGO_LOCK_SHA256}  /tmp/envoy-Cargo.lock" | sha256sum -c - && \
    python3 -B /mnt/cargo_notices.py save /tmp/envoy-Cargo.lock /usr/share/licenses/envoy/rust --root-package envoy-dynamic-modules-builtin-extensions --exceptions /mnt/envoy-cargo-notice-exceptions.txt --strict --reciprocal-src-dir /usr/share/src/envoy && \
    rm -f /tmp/envoy-Cargo.lock && \
    python3 -B /mnt/envoy_notices.py check --envoy-version "${ENVOY_VERSION}" --dir /mnt/envoy --binary /usr/local/bin/envoy --rust-notices-dir /usr/share/licenses/envoy/rust && \
    chmod 0755 /usr/share/licenses /usr/share/src /usr/share/src/gh /usr/share/src/envoy && \
    chmod -R u=rwX,go=rX /usr/share/licenses/gh /usr/share/licenses/envoy /usr/share/src/gh /usr/share/src/envoy && \
    test ! -e /tmp/envoy-Cargo.lock && \
    su -s /bin/sh hermes -c 'test -r /usr/share/licenses/gh/LICENSE && test -r /usr/share/licenses/gh/README && test -r /usr/share/licenses/gh/third_party/go/LICENSE && test -r /usr/share/src/gh/README && test -r /usr/share/licenses/envoy/LICENSE && test -r /usr/share/licenses/envoy/NOTICE && test -r /usr/share/licenses/envoy/README && test -r /usr/share/licenses/envoy/third_party/boringssl/LICENSE && test -r /usr/share/licenses/envoy/third_party/liburing/LICENSE && test -r /usr/share/licenses/envoy/third_party/tclap/COPYING && test -r /usr/share/licenses/envoy/third_party/rust_stdlib/COPYRIGHT && test -r /usr/share/licenses/envoy/rust/README && test -r /usr/share/src/envoy/README' && \
    python3 -c 'import glob, zipfile; bad = [z for z in sorted(glob.glob("/usr/share/src/gh/*.zip")) if zipfile.ZipFile(z).testzip() is not None]; assert not bad, bad'
# curl goes after the last download above. Nothing in the image runs it:
# start-services waits on /dev/tcp, and feedback_summary.py reads the broker's
# /metrics with python3. libcurl4t64 is the library that only curl uses; git
# has its own (libcurl3t64-gnutls). apt removes each package that depends on
# one it removes, without a question, so the simulation first fails the build
# if the removal would take a third package. The checks after the removal
# fail the build if git or its HTTPS transport lost a library with it. The
# files stay in the layers above; the image's filesystem and its package list
# do not have them, which is what a scanner and a process in the container
# read. The last RUN of the credential-proxy stage looks again, on the
# filesystem that ships.
RUN removed="$(apt-get -s purge curl libcurl4t64 | sed -n 's/^Purg \([^ ]*\).*/\1/p' | sort | tr '\n' ' ')" && \
    if [ "${removed}" != "curl libcurl4t64 " ]; then \
        echo "the removal of curl would remove: ${removed}" >&2; exit 1; \
    fi && \
    apt-get purge -y curl libcurl4t64 && \
    if command -v curl >/dev/null 2>&1 || dpkg-query -W -f='${Status}\n' curl libcurl4t64 2>/dev/null | grep -q 'ok installed'; then \
        echo "curl is still in the credential-proxy image" >&2; exit 1; \
    fi && \
    git --version >/dev/null && \
    test -x /usr/lib/git-core/git-remote-https && \
    libraries="$(ldd /usr/lib/git-core/git-remote-https)" && \
    if printf '%s\n' "${libraries}" | grep 'not found' >&2; then \
        echo "the HTTPS transport of git lost a library with curl" >&2; exit 1; \
    fi
COPY --chmod=0644 deploy/shared/envoy-credential-proxy.yaml /etc/envoy/envoy-credential-proxy.yaml
COPY --chmod=0755 deploy/shared/start-services.sh /usr/local/bin/start-services
# The kubectl cost gate's classifier and table: the shell sandbox's own
# deploy/sandbox/kubectl-admit.py and kubectl-costs.json, which
# credential_proxy.py loads from here (KUBECTL_ADMIT_PATH,
# KUBECTL_COST_TABLE_PATH) to charge a brokered cluster-wide kubectl read its
# profiled peak. Read, never executed, so 0644; the directory is made above
# rather than by this COPY, whose --chmod would otherwise reach it and leave
# it untraversable for the runtime uid. A broker that cannot load either runs
# every command on the flat child reserve, as before the gate.
COPY --chmod=0644 deploy/sandbox/kubectl-admit.py deploy/sandbox/kubectl-costs.json /usr/local/share/kube-agents/

# --- CREDENTIAL PROXY TARGET ---
# Only this image contains the real credential-aware CLIs. The platform target
# contains none of them, and the sandbox image carries wrappers under the same
# names.
#
# One COPY, and it is the instruction that churns: an agent source edit costs
# this image that COPY, and the check after it, on top of a cached proxy-tools.
FROM proxy-tools AS credential-proxy

# The same set the `platform` stage lays down at /opt/defaults/scripts, with the
# same ownership and mode, so the directory is identical in both images. That
# used to be structural — the sidecar WAS the platform image — and is now two
# lists that have to agree, so
# scripts/test_check_prompt_assets.py::test_the_two_images_fill_opt_defaults_scripts_from_the_same_sources
# parses both stages and fails if they stop agreeing. Add a source to one list
# and that test tells you about the other.
#
# start-services.sh runs credential_proxy.py, wif_credentials.py,
# audit_report_store.py, findings_key.py and findings_listener.py from this
# path, and the broker runs
# github_token_refresh.py and git_credential_token_file.py from it and imports
# some three dozen modules from beside them. The operator's scope publisher
# Job runs scope_publisher.py from this path. The rest of the directory is not
# read here; the sidecar has always carried all of it and narrowing it is a
# separate argument from this one.
#
# --chmod=0755 reproduces the `find /opt/defaults/scripts -type f -exec chmod
# 755` the platform stage runs. The two helpers above are executed directly and
# are already 0755 in git, so this is about the two images agreeing.
#
# --chown=root:root reproduces the platform stage's closing barrier the same
# way, and the sidecar is where it matters most: this is the container holding
# the credentials, and credential_proxy.py, github_token_refresh.py and
# gke_endpoint.py all run out of this directory as uid 10000. Nothing in the
# tree writes here — every reference is a read or a copy out — so root
# ownership costs the runtime nothing.
COPY --chown=root:root --chmod=0755 \
     agents/chat/scripts/ \
     agents/platform/scripts/ \
     bench/kube_agents_bench/shell_words.py \
     deploy/shared/profile_overlay.py \
     deploy/shared/profile_plugins.py \
     deploy/shared/otel_config.py \
     deploy/shared/sandbox_mirror.py \
     deploy/shared/sqlite_journal_migrate.py \
     deploy/shared/terminal_env_pin.py \
     /opt/defaults/scripts/

# The command policy above knows each global flag of the kubectl proxy-tools
# installs. The broker reads every kubectl command line with the tables of
# command_policy.py: a global flag in none of them is one it cannot read, and
# one that changes where the request goes (`--proxy-url`, new in kubectl 1.37)
# would not be refused. deploy/sandbox/check_kubectl_global_flags.py runs
# `kubectl options` on the installed binary and fails the build, with the names
# of the flags, for one no table has, so a kubectl version change that brings a
# flag stops here. -B, so the check writes no bytecode into
# /opt/defaults/scripts; the script is mounted for the RUN and is in no layer,
# which the RUN leaves empty.
RUN --mount=type=bind,source=deploy/sandbox/check_kubectl_global_flags.py,target=/tmp/check_kubectl_global_flags.py \
    python3 -I -B /tmp/check_kubectl_global_flags.py /usr/local/bin/kubectl /opt/defaults/scripts/command_policy.py

# No lockfile ships, and no test of this repository or test/`requirements*.txt`
# of gsutil, as in the agent image (the comment above hermes-cleaned says why).
# .dockerignore keeps this repository's tests out of the COPY above, and
# proxy-tools removes gsutil's tests and vendored `requirements*.txt`; this
# fails the build if any are back. It writes nothing, so the layer is empty. The lockfile search is the whole filesystem. The test
# searches are the two trees, each with its own names, because a `test`
# directory elsewhere in the SDK or in the interpreter is not a test.
RUN leftover="$(find / -xdev \( -name uv.lock -o -name package-lock.json -o -name .package-lock.json -o -name npm-shrinkwrap.json -o -name pnpm-lock.yaml -o -name yarn.lock \) -print | head -n 5)" && \
    { test -z "${leftover}" || { echo "a lockfile is in the image: ${leftover}" >&2; exit 1; }; } && \
    leftover="$(find /opt/defaults \( -type d \( -name tests -o -name __tests__ \) -o -type f \( -name 'test_*.py' -o -name conftest.py \) \) -print | head -n 5)" && \
    { test -z "${leftover}" || { echo "a test of this repository is in the image: ${leftover}" >&2; exit 1; }; } && \
    leftover="$(find /usr/lib/google-cloud-sdk/platform/gsutil \( -type d \( -name tests -o -name test -o -name testdata -o -name tests_async -o -name system_tests \) -o -type f \( -name 'test_*.py' -o -name '*_test.py' -o -name conftest.py -o -name 'requirements*.txt' \) \) -print | head -n 5)" && \
    { test -z "${leftover}" || { echo "a test or requirements file of gsutil is in the image: ${leftover}" >&2; exit 1; }; } && \
    test ! -e /usr/lib/google-cloud-sdk/platform/gsutil/gslib/commands/test.py && \
    if command -v curl >/dev/null 2>&1 || dpkg-query -W -f='${db:Status-Abbrev}${Package}\n' | grep -E '^ii +(curl|libcurl4.*)$' >&2; then \
        echo "curl is in the credential-proxy image: proxy-tools removes it, and nothing in the container runs it" >&2; exit 1; \
    fi

USER 10000:10000

# The operator sets `command` to this path on every container it runs from the
# image, so the ENTRYPOINT is for a container started by hand.
ENTRYPOINT ["/usr/local/bin/start-services"]


# --- ENTRYPOINT GATE TEST TARGET ---
# Not shipped, and not a layer of anything that is. Built only by
# `--target entrypoint-gate-test`, where the RUN either passes or fails the build.
# `docker-build.yml` then loads the stage and runs the same check a second time as a
# container under `--read-only`, because a build layer is writable by definition and so
# the RUN cannot tell you whether the entrypoint needs the write.
#
# It exists because the unit tests structurally cannot cover this. They run the entrypoint
# on a developer host, where every step below the shared-state gate is guarded on
# /opt/defaults or /opt/hermes and therefore does nothing — so they pin which branch the
# gate takes, and nothing about what the branch does. Inside the image both halves are
# real, which is the only place the two can be checked against each other.
#
# Everything the check needs is already in the `platform` stage above, so this reuses its
# cache entirely: on a build that has just produced `platform`, the marginal cost is one
# COPY, one RUN, and a few seconds.
#
# Invariant: This stage depends on `platform` ending as non-root (USER 10000:10000) so that
# entrypoint step 1 (stage2-hook.sh) executes as hermes rather than root.
FROM platform AS entrypoint-gate-test

COPY --chmod=0755 deploy/shared/entrypoint_gate_check.sh /usr/local/bin/entrypoint-gate-check


RUN /usr/local/bin/entrypoint-gate-check
