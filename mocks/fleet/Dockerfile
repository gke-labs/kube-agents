# Build from repository root:
#   docker build -f mocks/fleet/Dockerfile -t mock-fleet:local .
FROM golang:1.27-alpine AS builder
WORKDIR /src
COPY k8s-operator/go.mod k8s-operator/go.sum k8s-operator/
COPY k8s-operator/api k8s-operator/api
COPY mocks/fleet/go.mod mocks/fleet/go.sum mocks/fleet/
WORKDIR /src/mocks/fleet
RUN go mod download
COPY mocks/fleet/*.go ./
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags="-s -w" -o /out/mock-fleet .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=builder /out/mock-fleet /mock-fleet
EXPOSE 3128 8090
USER 65532:65532
ENTRYPOINT ["/mock-fleet"]
