# The mock Slack server image: a dev/test fixture, not a shipped install image.
#
# Build from this directory:
#   docker build --platform linux/amd64 -t <registry>/mock-slack:<tag> tests/mocks/slack
#
# Bases come from images.json, the repository's image inventory, spelled as
# a2a/Dockerfile.gateway spells them so `make images-check` covers them.
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5

FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS build
# Refuse to download a toolchain the pin above does not name (#1138).
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY *.go index.html ./
RUN CGO_ENABLED=0 go build -trimpath -o /out/mock-slack .

FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}
COPY --from=build /out/mock-slack /mock-slack
USER nonroot
EXPOSE 8080
ENTRYPOINT ["/mock-slack"]
