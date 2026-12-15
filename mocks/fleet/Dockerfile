# Build from repository root:
#   docker build -f mocks/fleet/Dockerfile -t mock-fleet:local .
ARG GOLANG_IMAGE=golang
ARG GOLANG_VERSION=1.27.5-alpine
ARG DISTROLESS_IMAGE=gcr.io/distroless/static
ARG DISTROLESS_VERSION=nonroot

FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS builder
ENV GOTOOLCHAIN=local
WORKDIR /src
COPY k8s-operator/go.mod k8s-operator/go.sum k8s-operator/
COPY k8s-operator/pkg/fakeapiserver k8s-operator/pkg/fakeapiserver
COPY mocks/fleet/go.mod mocks/fleet/go.sum mocks/fleet/
WORKDIR /src/mocks/fleet
RUN go mod download
COPY mocks/fleet/*.go ./
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags="-s -w" -o /out/mock-fleet .

FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}
COPY --from=builder /out/mock-fleet /mock-fleet
EXPOSE 3128 8090
USER 65532:65532
ENTRYPOINT ["/mock-fleet"]
