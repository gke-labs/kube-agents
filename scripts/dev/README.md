# Development Scripts

Local iteration tooling for this repository: rebuilding and redeploying agent images,
repeating a test under load, setting up Workload Identity Federation for CI, and tearing
down the dev Artifact Registry. They are repository tooling rather than operator code; the
shared helpers two of them source live in the sibling [`../installer/`](../installer/README.md).

| Script                                     | What it does                                                                            |
| ------------------------------------------ | --------------------------------------------------------------------------------------- |
| `audit_canary_compare.py`                  | Compares each recent canary run of a fleet audit with the live run beside it, read-only |
| `check_image_override.py`                  | Checks the images an agent image override or a sandbox pin needs exist (see below)      |
| `dev_rebuild_agent.sh`                     | Rebuilds the agent, its two sidecars and the shell sandbox, and redeploys (see below)   |
| `measure_kubectl_admission_overhead.sh`    | Times kubectl with and without its wrapper inside a pod; prints p50 and p95 (see below) |
| `profile_kubectl_costs.py`                 | Profiles each fleet-wide `kubectl get` and writes `deploy/sandbox/kubectl-costs.json`   |
| `profile_kubectl_costs_job.sh`             | Runs that profiler as a Job on a tier's reference cluster                               |
| `repeat_under_load.sh`                     | Runs a new or changed test several times under CPU load; prints the PR body's line      |
| `setup-gcp-github-wif.sh`                  | Workload Identity Federation for CI, documented below                                   |
| `teardown_dev_01_gcp_artifact_registry.sh` | Deletes the throwaway dev Artifact Registry this tooling created                        |
| `update_cluster_name.sh`                   | Patches the target GKE cluster name into the deployed `PlatformAgent` spec; run by hand |

`dev_rebuild_agent.sh` is what `make dev-rebuild-agent` runs. It builds four images under one
dev tag. Three go together because the operator takes two sidecar images from the agent image on
the `PlatformAgent` (the same registry path and tag): `platform-agent`, `credential-proxy` and
`hermes-bridge`, the last one the bridge binary alone under the same tag
([where the bridge runs](../../a2a/docs/hermes-bridge.md)). An operator that has
`A2A_BRIDGE_IMAGE` or `CREDENTIAL_PROXY_IMAGE` set keeps that image for the sidecar. The fourth,
`agent-sandbox`, the operator takes from its own release, so the script pins it with
`spec.harness.experimental.shellSandbox.image`, because the agent runs skill scripts in the sandbox
from that image's copy of the skills, and it waits until `<agent>-shell-0` runs that image, so an eval
run started after it finishes runs the branch's scripts. The pin outlives operator and agent upgrades, and the operator reports
`ShellSandboxPinned` while it differs from the operator's own image, so returning the install to a
release starts with `make dev-rebuild-agent ARGS="platform --clear-sandbox-pin"`, which removes every pin of the shape it writes (an `agent-sandbox` image at a `dev-` tag,
in any registry) from every `PlatformAgent`, warns about and leaves any other pin, waits for the
`<agent>-shell` StatefulSet to roll off the pinned image, and reads back the image its pod runs.
`kube-proxy` and the `a2a-*` images follow the operator's image, so a rebuild does not move them.
Before it patches the `PlatformAgent` it runs `check_image_override.py` and stops if a derived
image or the sandbox image is missing.

`check_image_override.py` is the same check for an override made any other way, such as
`helm upgrade --set platformAgent.deployment.image.tag=...` on a shared install. Run it first:

```bash
python3 scripts/dev/check_image_override.py --agent-image <repository>/platform-agent:<tag> \
  --release kube-agents --context <kube context>
```

It prints the credential broker and hermes-bridge images the operator will render for that agent
image, using the operator's own derivation, and exits 1 when one of them is missing from Artifact
Registry, with the shape of the `credentialProxy.image` or `hermesBridge.image` flags that pin one
that exists. Pass such pins as `--proxy-image` and `--bridge-image` to check them instead. A
sandbox pin goes in as `--sandbox-image`; a missing one also exits 1, naming the
`spec.harness.experimental.shellSandbox.image` field to point at one that exists. With
`--context` it reads `CREDENTIAL_PROXY_IMAGE` and `A2A_BRIDGE_IMAGE` off the operator first, since
either one replaces its derivation, and for a digest-pinned agent image it takes the CR's tag from
`--cr-tag`. An image it cannot ask about (another registry, or a failed `gcloud` call) is reported
as not checked rather than missing.
`helm --dry-run` cannot catch this, because the operator renders those images and the chart does
not. With `--release` it also reads the helm history and warns when an upgrade or rollback at helm's
default `--history-max` (10) would delete revisions, naming them, so a restore does not lose the
revision it rolls back to.

`measure_kubectl_admission_overhead.sh` times the admission on every command in the shell
sandbox. On a session pod the wrapper skips the admission for commands it never charges, and for
every command when the tier fits the pod's memory limit, except under gVisor, where it never
skips them all. To time the admission there, run in a pod
where the tier does not fit (`KUBEAGENTS_KUBECTL_COST_TIER=fleet` on a 2Gi pod, for example), or
call `/usr/local/libexec/kubectl-admit` directly.

`teardown_dev_01_gcp_artifact_registry.sh` asks before it deletes anything. `--no-confirm` (or
`-y`) answers yes for an unattended run and `--dry-run` shows the delete without making it; a
`CI=true` inherited from the environment is not a bypass.

## `setup-gcp-github-wif.sh`

### Purpose

The `setup-gcp-github-wif.sh` script automates the creation and configuration of Google Cloud Platform (GCP) Workload Identity Federation (WIF). It sets up secure, keyless authentication so that your GitHub Actions pipelines can deploy and manage resources in your GCP project (like pushing Docker images and deploying to GKE) without requiring long-lived service account keys.

### What it does

1. **Enables Required APIs**: Ensures fundamental APIs (`iamcredentials`, `cloudresourcemanager`, `container`, `storage`, `pubsub`, `gkebackup`, `logging`, `artifactregistry`) are enabled on your GCP project.
2. **Creates a Service Account**: Provisions a dedicated GCP Service Account for GitHub Actions to impersonate.
3. **Assigns IAM Roles**: Grants necessary permissions (`roles/cloudkms.admin`, `roles/container.admin`, `roles/compute.viewer`, etc.) to the new service account. When run with `--admin`, grants extended lifecycle administration roles (`roles/iam.serviceAccountAdmin`, `roles/resourcemanager.projectIamAdmin`, `roles/pubsub.admin`, `roles/gkebackup.admin`, `roles/storage.admin`, `roles/logging.configWriter`, `roles/artifactregistry.admin`) required for full install/uninstall cycles (`install.sh` / `uninstall.sh`) and automated E2E testing.
4. **Configures WIF**: Creates a Workload Identity Pool and an OIDC Provider linked to GitHub (`https://token.actions.githubusercontent.com`).
5. **Secures Access**: Configures attribute mapping and conditions so that _only_ your specific GitHub Repository is authorized to authenticate via this pool.
6. **Grants WIF Principal Role**: Grants the `roles/serviceusage.serviceUsageConsumer` role to the WIF principal to allow it to consume service quota.
7. **Outputs Variables**: Generates the exact variables you need to configure in GitHub.

### Usage

Before running the script, you must have the Google Cloud CLI (`gcloud`) installed and authenticated. You must also set three required environment variables:

- `PROJECT_ID`: Your target Google Cloud Project ID.
- `SA_NAME`: The desired name for the new Service Account (e.g., `github-actions-deploy-sa`).
- `GITHUB_REPO`: Your GitHub repository in `owner/repo` format (must be exact to allow access).

#### Options

- `--admin`: Grants extended IAM roles (`roles/iam.serviceAccountAdmin`, `roles/resourcemanager.projectIamAdmin`, `roles/pubsub.admin`, `roles/gkebackup.admin`, `roles/storage.admin`, `roles/logging.configWriter`, `roles/artifactregistry.admin`) for full autonomous install/uninstall lifecycle and E2E test operations.
- `ADMIN=true`: Environment variable alternative to `--admin`.

> **Note:** IAM role grants made with `--admin` are additive and remain assigned to the service account in your GCP project until manually revoked.

#### Example Execution

```bash
export PROJECT_ID="my-gcp-project-id"
export SA_NAME="github-actions-sa"
export GITHUB_REPO="your-github-username/your-repo-name"

cd scripts/dev/
chmod +x setup-gcp-github-wif.sh

# Standard roles for CI deployment
./setup-gcp-github-wif.sh

# Or with full lifecycle admin roles for autonomous provision/teardown cycles:
./setup-gcp-github-wif.sh --admin
```

When the script finishes, it will print three variables (`GCP_PROJECT_ID`, `GCP_SERVICE_ACCOUNT`, and `GCP_WORKLOAD_IDENTITY_PROVIDER`). To complete the setup, copy those three values and add them to your GitHub Repository > Settings > Environments as Environment Variables.
