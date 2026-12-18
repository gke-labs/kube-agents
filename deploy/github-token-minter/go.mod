// The module that builds the GitHub token minter image (Dockerfile in this
// directory). It has no Go source: its one tool is minty, the command of
// github.com/abcxyz/github-token-minter, and the requirements below are the
// modules that command links.
//
// The version of github.com/abcxyz/github-token-minter is the commit of the
// upstream tag that the Dockerfile names (MINTY_UPSTREAM_TAG), as a
// pseudo-version: upstream's module path has no /v2, so Go refuses the tag as
// a version. Move it by hand, with the ARG lines of the Dockerfile
// (tests/test_github_token_minter_from_source.py holds them equal).
//
// No other requirement is older than the one upstream's go.mod names at that
// tag, and most are newer: the image is built with the latest release of each
// module that compiles and passes upstream's tests, which the image build
// runs. Move them by hand with `go get -u tool && go mod tidy` in this
// directory, then put the holds below back. Every requirement is indirect,
// because the module has no source, and a Dependabot version update moves
// direct requirements only: `go list -m -u all` in this directory shows what
// is behind.
module github.com/gke-labs/kube-agents/deploy/github-token-minter

go 1.27.0

toolchain go1.27.5

tool github.com/abcxyz/github-token-minter/cmd/minty

require (
	cel.dev/expr v0.27.0 // indirect
	cloud.google.com/go v0.123.0 // indirect
	cloud.google.com/go/auth v0.24.7 // indirect
	cloud.google.com/go/auth/oauth2adapt v0.3.1 // indirect
	cloud.google.com/go/compute/metadata v0.10.0 // indirect
	cloud.google.com/go/iam v1.15.1 // indirect
	cloud.google.com/go/kms v1.37.0 // indirect
	cloud.google.com/go/longrunning v1.5.0 // indirect
	github.com/abcxyz/github-token-minter v0.0.25-0.20260408180611-dc0522c3787a // indirect
	github.com/abcxyz/pkg v1.5.4 // indirect
	github.com/antlr4-go/antlr/v4 v4.13.1 // indirect
	github.com/cespare/xxhash/v2 v2.3.0 // indirect
	github.com/decred/dcrd/dcrec/secp256k1/v4 v4.4.1 // indirect
	github.com/felixge/httpsnoop v1.1.0 // indirect
	github.com/go-logr/logr v1.4.4 // indirect
	github.com/go-logr/stdr v1.2.2 // indirect
	github.com/goccy/go-json v0.12.0 // indirect
	// Held at v0.31.0: from v0.32.0 the module declares the path cel.dev/cel-go,
	// which upstream's source does not import. Ends when upstream imports that path.
	github.com/google/cel-go v0.31.0 // indirect
	// The major version upstream's source imports; a newer one is another module
	// path. Ends when upstream imports it.
	github.com/google/go-github/v64 v64.0.0 // indirect
	github.com/google/go-querystring v1.2.0 // indirect
	github.com/google/s2a-go v0.1.11 // indirect
	// The last release of this module path: its successor is
	// github.com/tink-crypto/tink-go/v2, which upstream's source does not import.
	github.com/google/tink/go v1.7.0 // indirect
	github.com/googleapis/enterprise-certificate-proxy v0.3.26 // indirect
	github.com/googleapis/gax-go/v2 v2.27.1 // indirect
	github.com/kr/text v0.2.0 // indirect
	github.com/lestrrat-go/blackmagic v1.0.4 // indirect
	github.com/lestrrat-go/httpcc v1.0.1 // indirect
	github.com/lestrrat-go/httprc v1.0.6 // indirect
	github.com/lestrrat-go/iter v1.0.2 // indirect
	// The latest v2; v3 is another module path, which upstream's source does not
	// import.
	github.com/lestrrat-go/jwx/v2 v2.1.7 // indirect
	github.com/lestrrat-go/option v1.0.1 // indirect
	github.com/mattn/go-isatty v0.0.24 // indirect
	github.com/posener/complete/v2 v2.1.0 // indirect
	github.com/posener/script v1.2.0 // indirect
	github.com/segmentio/asm v1.2.1 // indirect
	github.com/sethvargo/go-gcpkms v0.3.0 // indirect
	// Held at v0.6.0: v0.7.0 has no retry.WithMaxDuration, which
	// github.com/abcxyz/pkg v1.5.4 (its latest release) calls, so minty does not
	// compile above this. Ends when abcxyz/pkg releases without that call.
	github.com/sethvargo/go-retry v0.6.0 // indirect
	go.opentelemetry.io/auto/sdk v1.2.2 // indirect
	go.opentelemetry.io/contrib/instrumentation/google.golang.org/grpc/otelgrpc v0.73.0 // indirect
	go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp v0.73.0 // indirect
	go.opentelemetry.io/otel v1.48.0 // indirect
	go.opentelemetry.io/otel/log v1.48.0 // indirect
	go.opentelemetry.io/otel/metric v1.48.0 // indirect
	go.opentelemetry.io/otel/trace v1.48.0 // indirect
	go.yaml.in/yaml/v3 v3.0.6 // indirect
	golang.org/x/crypto v0.61.0 // indirect
	golang.org/x/exp v0.0.0-20261214193729-c46b427933ef // indirect
	golang.org/x/net v0.65.0 // indirect
	golang.org/x/oauth2 v0.38.0 // indirect
	golang.org/x/sync v0.25.0 // indirect
	golang.org/x/sys v0.51.0 // indirect
	golang.org/x/text v0.45.0 // indirect
	golang.org/x/time v0.16.0 // indirect
	google.golang.org/api v0.319.0 // indirect
	google.golang.org/genproto v0.0.0-20261214173527-5f09e1c32006 // indirect
	google.golang.org/genproto/googleapis/api v0.0.0-20261214173527-5f09e1c32006 // indirect
	google.golang.org/genproto/googleapis/rpc v0.0.0-20261214173527-5f09e1c32006 // indirect
	google.golang.org/grpc v1.86.0 // indirect
	google.golang.org/protobuf v1.36.12 // indirect
	gopkg.in/yaml.v3 v3.0.1 // indirect
)
