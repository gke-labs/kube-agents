# Mock GitHub server

The mock GitHub server (`mocks/github`) is a standalone, PV-backed eval fixture that implements the subset of GitHub's REST API (`/api/v3` and root paths), GraphQL API (`/api/graphql`), git smart HTTP (`/<owner>/<repo>.git`), and Minty `/token` endpoints exercised by `kube-agents` benchmarks. It is not a product component, and production installs never deploy it.

## Why it exists

Sandboxed evaluation runners (such as `gke-labs/eval-runner`) run `kube-agents` benchmark cases without outbound `github.com` write credentials or shared upstream repositories. `mocks/github` persists bare git repositories and issue/pull-request JSON state on a local data directory (or PersistentVolume), seeds initial GitOps fixtures on startup, and exposes `/_mock/reset` and `/_mock/repos/<owner>/<repo>/seed` endpoints for deterministic between-case resets.

## Seed fixtures

By default, the container image copies `seed/` to `/seed` and sets `MOCK_GITHUB_SEED_DIR=/seed`. The seed tree includes:

- [`seed/README.md`](seed/README.md) — baseline repository README.
- `seed/clusters/seeded-a/seeded-reliability/checkout-gateway.yaml` — sample workload manifest for reliability benchmarks.
- [`seed/knowledge/notification-relay-no-pdb.md`](seed/knowledge/notification-relay-no-pdb.md) — declared-intent knowledge note used by PDB remediation eval cases.

## Configuration

Each flag reads its default from an environment variable:

| Flag                | Environment variable           | Default                  |
| ------------------- | ------------------------------ | ------------------------ |
| `-listen`           | `MOCK_GITHUB_LISTEN`           | `:8443`                  |
| `-minty-listen`     | `MOCK_GITHUB_MINTY_LISTEN`     | `:8080`                  |
| `-data-dir`         | `MOCK_GITHUB_DATA_DIR`         | `/data`                  |
| `-public-host`      | `MOCK_GITHUB_PUBLIC_HOST`      | `github.com`             |
| `-bot-login`        | `MOCK_GITHUB_BOT_LOGIN`        | `kube-agents-evals[bot]` |
| `-seed-repo`        | `MOCK_GITHUB_SEED_REPO`        | empty                    |
| `-seed-dir`         | `MOCK_GITHUB_SEED_DIR`         | empty                    |
| `-cert-file`        | `MOCK_GITHUB_CERT_FILE`        | empty (plain HTTP)       |
| `-key-file`         | `MOCK_GITHUB_KEY_FILE`         | empty (plain HTTP)       |
| `-git-http-backend` | `MOCK_GITHUB_GIT_HTTP_BACKEND` | auto-detected            |

## Testing

`mock-github-test.yml` runs `gofmt`, `go vet`, `gosec`, and `go test -race -count=1 ./...`; `make gosec` and `make verify` at the repository root run the same checks locally.
