# The mock fleet image: a scale-test fixture, not a product image. See README.md.
#
# Bases come from images.json, the repository's image inventory, spelled as
# a2a/Dockerfile.verifier spells them, so `make images-check` covers them.
#
# Build from repository root:
#   docker build -f mocks/fleet/Dockerfile -t mock-fleet:local .
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS builder
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY k8s-operator/go.mod k8s-operator/go.sum k8s-operator/
COPY k8s-operator/pkg/fakeapiserver k8s-operator/pkg/fakeapiserver
COPY mocks/fleet/go.mod mocks/fleet/go.sum mocks/fleet/
WORKDIR /src/mocks/fleet
RUN go mod download
COPY mocks/fleet/*.go ./
# No GOARCH: the binary is for the platform of the build, as the runtime
# stage is, so a build on or for arm64 gives an image that starts.
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/mock-fleet .

FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}
COPY --from=builder /out/mock-fleet /mock-fleet
EXPOSE 3128 8090
USER 65532:65532
ENTRYPOINT ["/mock-fleet"]
