---
name: install-kube-agents
description: Install, set up, or deploy kube-agents (the Kubernetes Agentic Harness) and its Platform Agent onto a GKE cluster in a GCP project, interactively or non-interactively. Use when asked to install, bootstrap, or onboard kube-agents, or to plan one with a dry run.
---

# `install-kube-agents` Skill

Install `kube-agents` for an operator: detect their environment and interview them for the choices
that shape the install, preview it with `--dry-run`, and apply only after they confirm. Follow
[Install workflow](#install-workflow).

## What `install.sh` actually does

It is a front-end, not a second provisioner. It loads `install.env` (the install's
hand-authored configuration), collects anything still missing, generates
`terraform/examples/full-install/terraform.tfvars` from the result, and then runs the composition's
`lifecycle.sh apply` — the Terraform root in
[`terraform/examples/full-install/`](../../../terraform/examples/full-install/README.md) owns every
GCP resource and installs the Helm chart (`charts/kube-agents`) that owns every Kubernetes one.
The chart installs the operator and the `PlatformAgent` into the `kubeagents-system` namespace
(`DEFAULT_NAMESPACE`; `--agent-namespace` overrides it).
Terraform state goes to a GCS bucket (`<project>-kube-agents-tfstate`, versioned, prefix
`kube-agents/<cluster>`), so `uninstall.sh` and `upgrade.sh` can find the install from a fresh
clone. The installer sources
[`scripts/installer/installer_common.sh`](../../../scripts/installer/README.md) before its
first prompt, so its defaults and accepted values are the ones defined there; that file is where a
default changes.

Order of operations: resolve the image/source ref → check CLI prerequisites (including
`terraform`, which it offers to install; `make` is not needed) → put the repository on disk and
verify it against that ref → load `install.env` → interview for what is missing → generate
`terraform.tfvars` → refuse a service account another install in the project owns
(`check_service_account_ownership`, before the summary and the dry-run exit) → run
`lifecycle.sh apply`. The source check happens **before** the interview, so a bad ref fails in
seconds rather than after a dozen answers. Some steps stay `gcloud` calls outside the apply — before
it, CMEK, the Workload Identity pool and NetworkPolicy enforcement on a pre-existing cluster; after
it, the managed-OTel scope on a cluster it created — and the GitHub App PEM import runs through
the Minty CLI so the key never enters Terraform state. Re-running the installer (or its `--menu`
Day-2 panel's Save & Apply) reconciles every change through one `terraform apply`.

## Install workflow

Run the three stages in order. Stages 1 and 2 create and change nothing in the project or cluster;
nothing is applied until the operator confirms in stage 3. Pass `--non-interactive` to every
`install.sh` call: a tool call has no terminal for the installer's `/dev/tty` prompts, so the
interview happens in chat instead.

After every `install.sh` call, read the exit code before `/tmp/kube-agents-install-report.json`.
Several exits (the service-account ownership check, input validation, a missing tool under
`--dry-run`, the GitHub App PEM import) write no report and leave an earlier run's in place.

Resolve the latest stable release tag from [GitHub Releases](https://github.com/gke-labs/kube-agents/releases)
(e.g. `0.4.0`; a GitLab install needs `0.9.0` or later, a Bitbucket install `0.29.0` or later) first, and substitute it for `<RELEASE_VERSION>` in every command you run or hand
over; never leave the placeholder unrendered.

### Stage 1: Detect and interview

Read the environment; change nothing:

```bash
gcloud config get-value project
gcloud config get-value compute/region
gcloud auth application-default print-access-token >/dev/null && echo "ADC: ok"
gcloud container clusters list --project <PROJECT_ID>
gcloud storage ls gs://<PROJECT_ID>-kube-agents-tfstate/kube-agents/
```

No `ADC: ok` means no Application Default Credentials. Stage 3 cannot run without them unless one
of the google provider's credential variables is set — `GOOGLE_OAUTH_ACCESS_TOKEN`,
`GOOGLE_CREDENTIALS`, `GOOGLE_CLOUD_KEYFILE_JSON` or `GCLOUD_KEYFILE_JSON`, which Terraform reads
before ADC (stage 2 says why). With none of them set, have the operator run
`gcloud auth application-default login` now.

A prefix in that bucket means an install already exists in the project, and so does an
`install.env` where the installer looks for one: `$KUBE_AGENTS_INSTALL_ENV`, beside `install.sh`,
the current directory, or `$HOME/kube-agents/` (where the `curl | bash` form clones). Ask whether
the operator wants [`upgrade-kube-agents`](../upgrade-kube-agents/SKILL.md) instead. A re-run reads
that `install.env`; [`scripts/installer/README.md`](../../../scripts/installer/README.md) owns the
precedence between it, flags and defaults.

Propose the detected value or the default for each decision below, and have the operator confirm or
change it. Never ask for a secret in chat: the installer reads each one from the environment it runs
in, where the operator sets it.

1. **Project and region** — `--gcp-project-id`, `--gcp-region`. Defaults: the active `gcloud`
   project, and its `compute/region` or, when that is unset, `DEFAULT_REGION`.
2. **Cluster** — create one (`--gke-cluster-name`, default `DEFAULT_CLUSTER_NAME`; Autopilot unless
   `--gke-cluster-mode=standard` or a zonal region) or install onto one from the list. An existing
   cluster can need changes; stage 2 lists them.
3. **Model provider** — `--model-provider`. `vertex_ai` authenticates through Workload Identity and
   needs no API key; `gemini`, `anthropic` and `openai` read `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`
   or `OPENAI_API_KEY`, and `gemini` also finds a key stored in Secret Manager. The default is
   `DEFAULT_MODEL_PROVIDER`; pass the flag for any other choice. `openai_compatible` points the
   gateway at the operator's own OpenAI-compatible server and has no defaults: ask for the served
   model name (`--model-default-name`), the base URL with `/v1` (`--openai-compatible-api-base`),
   and the server pod's port for an in-cluster Service (`--openai-compatible-target-port`) or the
   CIDRs of a private address (`--openai-compatible-egress-cidrs`). The key
   (`OPENAI_COMPATIBLE_API_KEY`) and a CA Secret for a private CA are optional. `sap` (SAP AI
   Core) and any other LiteLLM provider slug read their credentials from a Secret the operator
   creates in the agent's namespace and names with `--litellm-env-secret` (never ask for the
   service key itself); a slug outside the menu also needs `--model-default-name`. The same flag
   names the Secret holding an `openai_compatible` gateway's OAuth2 client credentials.
4. **How the operator reaches the agent** — a terminal when no chat flag is passed (see
   [Handing over a chat-less install](#handing-over-a-chat-less-install)), `--enable-google-chat`,
   or `--enable-slack` (tokens in `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN`).
   `--enable-web-console` adds a browser chat page for chat-less installs, reached by port-forward,
   and through the install's ingress gateway when the Helm values set `webConsole.gateway`
   ([Web console](../../../docs/site/src/content/docs/deploy/web-console.mdx)).
   `--enable-hermes-dashboard=true` adds the Hermes Web UI (reached via `kubectl port-forward` by
   default, or via the exec relay if `<agent>-gateway` itself is opted into gVisor; the
   [PlatformAgent reference](../../../docs/site/src/content/docs/operator/platformagent-crd.md)
   gives its access path).
5. **Where the GitOps repository lives**, only if the operator wants GitOps pull requests. Ask
   which forge holds it. On GitHub, pass `--gitops-org`, `--gitops-repo` and `--github-app-id`; see
   [GitOps Repository & GitHub Token Minter Configuration](references/gitops-forges.md#gitops-repository--github-token-minter-configuration).
   On GitLab (gitlab.com or a self-managed instance), pass `--gitops-forge=gitlab`, `--gitops-repo`
   and, for a self-managed instance, `--gitops-host`; see
   [GitOps Repository on GitLab](references/gitops-forges.md#gitops-repository-on-gitlab). Never combine the GitHub App flags
   with `--gitops-forge=gitlab`: the installer refuses them. On Bitbucket Cloud or a Bitbucket Data
   Center instance, pass `--gitops-forge=bitbucket` or `--gitops-forge=bitbucket-datacenter`,
   `--gitops-repo` and, for Data Center, `--gitops-host`; see
   [GitOps Repository on Bitbucket](references/gitops-forges.md#gitops-repository-on-bitbucket). On a GitHub Enterprise Server, pass the
   GitHub flags and `--gitops-host` (and `--gitops-ca-file` for a private CA); see
   [GitHub Enterprise Server](references/gitops-forges.md#github-enterprise-server).
6. **Whether scale-up failures get investigated** — `--enable-stockout-investigator` (non-interactive default
   `false`; interactive `./install.sh` prompts and defaults to yes when a Google Chat or Slack home
   channel is set, and no otherwise; turns on the Pub/Sub adapter too). Always offer it. On, the cluster autoscaler's
   `noScaleUp` logs for the install's own cluster reach the Platform Agent, which diagnoses the
   Pending workload (quota, ComputeClass fallbacks, capacity advice) and opens a remediation pull
   request when a GitOps repository is configured — or, when none is configured, runs read-only
   diagnostics and posts the remediation recommendation to chat instead. Off, an unschedulable pod is still triaged from its
   `FailedScheduling` events, but nothing reads the autoscaler's verdicts or proposes a fix. It adds a Log Router sink, a Pub/Sub
   topic and subscription, and grants (publisher for the sink, subscriber and viewer for the
   agent); setting `ENABLE_STOCKOUT_INVESTIGATOR=false` in `install.env` removes them on the next
   run. Both modes require an enabled chat integration (decision 4) with a home channel (`--google-chat-home-channel` or `--slack-home-channel`) for proactive alerts, while opening a pull request also requires the GitOps repository from decision 5: a proactive post
   with no home channel is refused and kept for a digest (or goes to Slack when both platforms are on); the gateway logs the refusal and the `PlatformAgent` carries
   `HomeChannelUnset`.

Leave `--permission-set` at `read-only` unless the operator asks for `custom`. The flags in
[Adopting a cluster the operator already owns](#adopting-a-cluster-the-operator-already-owns) are
the operator's decision, never a default you fill in.

### Stage 2: Dry run

Run the installer with the agreed flags and `--dry-run`. It validates the Terraform configuration
and, when Application Default Credentials exist, runs `terraform plan` against local state; it
creates nothing, the state bucket included:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --dry-run \
  --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only"
```

A dry run regenerates `terraform.tfvars`, so back up a real deployment's copy first. It writes no
`install.env`: a dry run provisions nothing, so it has no install to record, and an existing one is
never rewritten. It also installs no missing tool — a machine without any installer prerequisite
(`terraform`, `helm`, `gh`, `gke-gcloud-auth-plugin` and the rest) fails it with
`Dry-run validation will not install missing tools`, naming the tool; install it and re-run.

Go through the output with the operator:

- `DRY_RUN_SUCCESS` in `/tmp/kube-agents-install-report.json` does not clear an existing cluster.
  The dry run exits before the consent gates, so it never reports `REFUSED_*`.
- On an existing cluster, the `Existing Cluster Mutations (Adoption)` summary and any
  `Dry-run: skipping terraform plan because ...` warning are the questions to put to the operator,
  as [Adopting a cluster the operator already owns](#adopting-a-cluster-the-operator-already-owns)
  sets out.
- `No Application Default Credentials; skipping the resource preview` means no plan ran, and on an
  existing cluster the NetworkPolicy and node-pool checks were skipped too, so their warnings are
  missing. Have the operator run `gcloud auth application-default login` and repeat stage 2. Do not
  go to stage 3 without ADC or one of the provider's credential variables
  (`GOOGLE_OAUTH_ACCESS_TOKEN`, `GOOGLE_CREDENTIALS`, `GOOGLE_CLOUD_KEYFILE_JSON`,
  `GCLOUD_KEYFILE_JSON`): the apply's Terraform needs one, the installer's own auth check tests
  neither, and on an existing cluster the Workload Identity, CMEK and NetworkPolicy changes run
  before Terraform starts — the install fails after making them. A credential variable does not
  bring the preview back, since the dry run's plan gate checks ADC alone.
- `No ... API key was provided` is a warning, not a failure: the install would finish with an agent
  that cannot call its model. Resolve the key before stage 3.

When the operator would rather run the apply themselves, use [`--generate-only`](#generate-only-mode)
instead: it runs the consent gates and reports `REFUSED_*` itself.

### Stage 3: Confirm and apply

When the operator chooses an adoption flag in stage 2, re-run stage 2 with it: the flag changes both
the adoption summary and whether `terraform plan` runs at all, so the first preview no longer shows
what will run. Summarize the project, the cluster (new or existing, and each change the run makes to
an existing one), the namespace, the model provider and how the operator reaches the agent. Wait
for an explicit go-ahead. Then run the last stage 2 command without `--dry-run`:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only"
```

- Non-zero exit: the install did not finish. Relay the error the installer printed. A `REFUSED_*`
  status leaves the cluster unchanged — relay the options and stop.
- `SUCCESS`, or `SUCCESS_PENDING_ROLLOUT` (applied, but a deployment had not reported ready; relay
  the `kubectl rollout status` command the installer printed): relay how to reach the agent — the
  terminal commands in [Handing over a chat-less install](#handing-over-a-chat-less-install) (including
  the `kubectl port-forward` command for the web console when `--enable-web-console` was enabled),
  which also fetch credentials, or the chat platform the operator enabled — then confirm the pods with
  `kubectl get pods -n kubeagents-system`. Relay `network_policy_enforcement` when it is not
  `enforced` ([Machine-Readable Results](#machine-readable-results)).

The `kubectl` commands in this skill assume the default namespace; under `--agent-namespace`,
substitute its value.

### Local sources and pre-confirmed runs

The same invocation runs from the official release bundle (recommended) or a checkout pinned to the
release tag; add `--dry-run` for stage 2 exactly as above. Run an apply without stages 1 and 2 only
when the operator has already confirmed these exact flags, or in CI.

```bash
curl -fsSL https://github.com/gke-labs/kube-agents/releases/download/<RELEASE_VERSION>/kube-agents-<RELEASE_VERSION>.tar.gz | tar -xz
cd kube-agents-<RELEASE_VERSION>
./install.sh --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only"
```

If a Git checkout is required, clone pinned to the release tag:

```bash
git clone --branch <RELEASE_VERSION> https://github.com/gke-labs/kube-agents.git
cd kube-agents
./install.sh --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only"
```

Do not clone `main` to deploy an official release: manifests and CRD schemas on `main` evolve continuously and diverge from released container images. Running install scripts against a mismatched checkout will fail `verify_local_source_ref` to prevent deploying incompatible manifests.

## Generate-Only Mode

To generate configuration files (`install.env` and `terraform.tfvars`), run pre-apply validation checks, and hand off the apply to the operator without creating or mutating cloud resources, use `--generate-only`:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --generate-only \
  --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1"
```

In `--generate-only` mode, the installer:

1. Writes `install.env` (if absent) and `terraform/examples/full-install/terraform.tfvars`. One refusal lives inside this step rather than after it: if the cluster already exists, nothing stated a memory mode (no `--memory=`, no `MEMORY` in `install.env`), and the run cannot ask the cluster whether it is running the Hindsight memory store, the generator stops instead of defaulting to a value whose apply would delete the store's database. That applies under `--generate-only` and `--dry-run` as well, because both write the same real `terraform.tfvars` and `--generate-only` exists to hand it to `lifecycle.sh apply`. It exits 1 having written no `terraform.tfvars` at all — the opposite of the step-2 refusals below. Pass `--memory=hindsight|file|off`, record `MEMORY` in `install.env`, or restore access to the cluster.
2. Runs the same pre-apply validation checks a real run does: the GitOps organization check, the service-account ownership check, the scope container preflight when a folder or organisation is declared, which on this route, and on the interactive `g` answer, only warns (the apply it hands off may run as another identity; a run that applies, `-y` or the interactive `Y`, refuses, exit 1 with no report status like the ownership check, when the credentials Terraform applies with cannot set IAM policy on a container or an enforced organisation policy forbids the Cloud Asset API), the scope export sink preflight when the drift ingress is on and `SCOPE_PROJECTS` lists a project the drift sinks will cover, which warns and refuses on the same routes when those credentials cannot create a Log Router sink (`logging.sinks.create`) in one of them (a project whose sink the install's Terraform state already holds warns instead when the credentials can read it), and the existing-cluster node-pool and NetworkPolicy consent gates, but not the live-scope check, which needs the install's kubeconfig context and runs only on a run that will apply; the handoff says so. The interactive `g` answer is given after the pre-flight summary, by which point that check has run too, so the two routes differ in that one check. A cluster needing `--migrate-node-pools`, or one enforcing no NetworkPolicy that was given neither `--enable-network-policy` nor `--accept-no-network-policy` (or that combines `--enable-web-console` with `--accept-no-network-policy`), is refused (`REFUSED_MISSING_NODE_POOL_MIGRATION`, `REFUSED_MISSING_NETWORK_POLICY`, `REFUSED_WEB_CONSOLE_WITHOUT_NETWORK_POLICY`), as is one that cannot be described (`FAILED_PREFLIGHT_CLUSTER_UNREADABLE`). A `REFUSED_*` status is a question for the operator, not a flag to add: see [Adopting a cluster the operator already owns](#adopting-a-cluster-the-operator-already-owns). Step 1 has already written both files by then, so a refusal exits 1 leaving `install.env` and `terraform.tfvars` on disk — unvalidated, and with no handoff printed. Do not read the presence of `terraform.tfvars` as success; read the report status.
3. Prints a checklist of out-of-Terraform prerequisites (CMEK database encryption, Workload Identity, NetworkPolicy, GitHub App PEM import, OTel scope, and, with Google Chat or Slack on, the chat setup checklist commands to run after the apply) and the `lifecycle.sh apply` command with remote state variables (`KUBE_AGENTS_STATE_BUCKET` and `KUBE_AGENTS_STATE_PREFIX`).
4. Exits 0 with status `GENERATE_ONLY_SUCCESS` in `/tmp/kube-agents-install-report.json`, or exits 1 with the `REFUSED_*` / `FAILED_PREFLIGHT_*` status from step 2.

On a GitLab or Bitbucket install, step 2 skips the GitOps organization check: there is no GitHub
organization. Generate-only never creates the Secrets (the token Secret, and the CA Secret for a
private CA). On a first install it writes the forge keys into `install.env`. Over an existing
`install.env` it does not change them: have the operator set `GITOPS_FORGE`, `GITOPS_HOST`,
`GITOPS_REPO`, `GITLAB_TOKEN_SECRET`, for a private CA `GITOPS_CA_SECRET`, and for a Bitbucket
Cloud access token `GITOPS_IDENTITY` there before `lifecycle.sh apply`. Otherwise the next
`upgrade.sh` removes the GitLab or Bitbucket forge. After
`lifecycle.sh apply`, the person who runs the install creates the Secrets by hand (Terraform only
names them), as
[Dry run and generate-only](https://kubeagents.dev/install/gitlab/#dry-run-and-generate-only)
shows.

The interactive wizard also offers the same choice by answering `g` at the final confirmation step.

## Adopting a cluster the operator already owns

Installing onto a cluster somebody else made can require changing that cluster, and **modifying a
cluster the operator already owns is never a decision you make on your own.** The pre-flight
summary (`Existing Cluster Mutations (Adoption)`, also printed by `--dry-run`) lists every change
the run would make; on an agent-driven run there is no interactive prompt, so the flags are the
consent and you must obtain it before passing one. Present each pending change with its cost and ask:

- **Workload Identity pool** — enabled on the control plane without a flag when missing.
  Non-revertible. Say so before running a real install.
- **CMEK database encryption** — enabled without a flag when missing: a Cloud KMS key ring and key
  (permanent), the Cloud KMS API, and a control-plane update. `ALLOW_UNENCRYPTED_SECRETS=true`
  skips it. Say so before running a real install.
- **Legacy node pools** (`REFUSED_MISSING_NODE_POOL_MIGRATION`) — two answers: `--migrate-node-pools`
  recreates every node on those pools and restarts the workloads on them, kube-agents' or not; or
  stop. There is no install without Workload Identity.
- **No NetworkPolicy enforcement** (`REFUSED_MISSING_NETWORK_POLICY`) — three answers (or when
  `--enable-web-console` is enabled, `--enable-network-policy`, `--enable-web-console=false` paired
  with `--accept-no-network-policy`, or stop, since the web console requires NetworkPolicy enforcement
  and cannot be combined with `--accept-no-network-policy`), and you present the applicable ones:
  1. `--enable-network-policy` enables the legacy Calico addon: a control-plane update that may
     recreate node pools and restart workloads unrelated to kube-agents.
  2. `--accept-no-network-policy` installs without enforcement (unavailable when `--enable-web-console`
     is enabled unless `--enable-web-console=false` is also passed to turn the web console off). The cluster is not modified. Every
     NetworkPolicy kube-agents ships is inert: the agent pod's egress confinement, the shell
     sandbox's deny-all (the sandbox is where model-authored commands run), and the LiteLLM,
     minter and Hindsight policies. The confinement lost is kube-agents'
     own, not the operator's workloads'; "we trust the workloads in this cluster" does not answer
     it. Recorded in the report and on the `PlatformAgent`.
  3. Stop. The cluster is unchanged.
- **Web console without NetworkPolicy enforcement** (`REFUSED_WEB_CONSOLE_WITHOUT_NETWORK_POLICY`) —
  emitted when `--enable-web-console` (`WEB_CONSOLE_ENABLED=true`) is combined with
  `--accept-no-network-policy` (`ACCEPT_NO_NETWORK_POLICY=true`) against a cluster that still
  enforces no NetworkPolicy. Present the operator's choices: enable NetworkPolicy enforcement
  (`--enable-network-policy` and remove `ACCEPT_NO_NETWORK_POLICY=true` from `install.env`), disable
  the web console (`--enable-web-console=false` / `WEB_CONSOLE_ENABLED=false`), or stop.
- **gVisor node pool** — on an existing Standard cluster `--enable-gvisor=true` (the default) adds a
  billable `gvisor-pool` node pool for the model-executing pods (`<agent>-shell`, `AgentProfile`
  workers, and A2A session pods). Say so; `--enable-gvisor=false` runs them unsandboxed instead.

A refusal is not a failure to route around: a `REFUSED_*` status with an unchanged cluster is the
installer doing its job. Report it, relay the options above, and pass a flag only when the operator
has chosen. When they choose `--accept-no-network-policy` and an `install.env` already exists, tell
them to add `ACCEPT_NO_NETWORK_POLICY=true` to it (the installer prints the same instruction): the
next `upgrade.sh` regenerates from that file and is refused without the key. When they later
confine the cluster, tell them to remove the key again; the installer warns while it lingers.

A GitHub token minter that this install did not make (one from `make deploy-github`, by hand, or
from another Helm release) also stops a run, with exit 1 and no `REFUSED_*` status, in two cases.
The run names the GitOps repository with keys that do not match the `PlatformAgent` (it prints the
lines to set), or the run deploys the chart's own minter over the other one. In the second case,
ask the operator whether to remove the other minter or to keep it with `GITHUB_APP_ID` empty. See
"When an upgrade is refused" in the upgrade page.

## Source verification

Before provisioning, the installer requires the checkout holding the Terraform configuration and
chart to be at the same commit as `--image-tag` and to have no uncommitted changes — the install
sources and the container image must come from one revision. A dirty or mismatched checkout aborts with instructions.
`--allow-unverified-source` (or `ALLOW_UNVERIFIED_SOURCE=true`) downgrades that to a warning; use it
when iterating on the installer itself, not for a deployment you intend to keep. `--dry-run` is
lenient already.

## GCP IAM permission sets

`--permission-set` chooses which GCP IAM role bundle the composition grants the agent's GSA (its
`permission_set` variable; `custom` becomes a `project_roles` list). It does **not** affect
Kubernetes RBAC, which is read-only in every set, and it does not gate the GitOps pull-request
path, which works in every set. See the site's
[security and IAM reference](../../../docs/site/src/content/docs/reference/security-and-iam.md).

| Set         | Grants                                                                           |
| ----------- | -------------------------------------------------------------------------------- |
| `read-only` | Auditing and observability: read roles, no write to infrastructure. **Default.** |
| `custom`    | Exactly the roles passed in `--custom-roles`; no built-in bundle.                |

## Machine-Readable Results

Upon completion, `install.sh` generates a machine-readable JSON status report at `/tmp/kube-agents-install-report.json`:

```json
{
  "status": "SUCCESS",
  "dry_run": false,
  "generate_only": false,
  "non_interactive": true,
  "project_id": "YOUR_GCP_PROJECT_ID",
  "cluster_name": "platform-agent-host",
  "timestamp": "2026-08-05T03:35:00Z"
}
```

The full report also carries `gvisor_enabled`, `memory_mode`, and `network_policy_enforcement`. A
report written before the run decided them says so: `gvisor_enabled` is `null` before the interview,
and the other two are empty, rather than restating a default the run never applied. For
`network_policy_enforcement` that covers a run that failed early, a `--dry-run` (it never reaches the
cluster step; only with `--accept-no-network-policy` against a cluster that enforces nothing does it
report `absent-accepted`), and a `--generate-only` run under `--enable-network-policy`, which has
not enabled anything yet.
`network_policy_enforcement` is `enforced` (Dataplane V2 or Calico, or a cluster this run created),
`enabled-by-install` (this run turned Calico on, under `--enable-network-policy`), or
`absent-accepted` (installed without enforcement, under `--accept-no-network-policy`); the last is
also stamped onto the `PlatformAgent` as `kubeagents.x-k8s.io/network-policy-enforcement`, so it
outlives the report. Relay it to the operator in either of the last two cases.

## Handing over a chat-less install

Chat is opt-in and both platforms default off, and a non-interactive run with no
`--enable-google-chat` or `--enable-slack` selects "None" — so the common agent-driven install
has no chat and the operator has no way to reach the agent unless you give them one. The
`PlatformAgent` carries the `NoChatPlatform` condition, which says where the findings go instead. The installer prints the way in at the chat-configuration step and again when it finishes, under
`--- [Talking to the Agent from a Terminal] ---`, with the cluster, region, project and namespace
already substituted. Relay those two commands verbatim (plus the `Web Console` `kubectl port-forward`
command and `http://localhost:8080` URL when `--enable-web-console` was enabled):

```bash
gcloud container clusters get-credentials <CLUSTER_NAME> --location <REGION> --project <PROJECT_ID> --dns-endpoint
kubectl exec -it deployment/platform-agent-gateway -n kubeagents-system -c platform-agent -- hermes -p platform
```

- Take `--dns-endpoint` from what the installer printed rather than adding it: `gcloud` rejects it
  on a cluster publishing no externally reachable DNS endpoint, and the installer omits it there.
- `-p platform` reaches the Platform Agent. A bare `hermes` reaches the Planning Agent front door,
  which is where a chat message would have landed.
- If `<agent>-gateway` itself is opted into gVisor via `availability.runtimeClassName`, `kubectl
port-forward` cannot see loopback listeners inside the sandbox; use `kubectl exec` instead. (When
  `--enable-web-console` is enabled, the separate web console pod stays on the standard runtime and
  is reached via the `kubectl port-forward svc/kube-agents-web-console -n kubeagents-system
8080:8080` command the installer prints.)
- Say what the operator does not get until they enable a platform: scheduled reports and
  alert-driven triage reach chat only; meanwhile the audit reports stay in the report store on the
  data volume and the triage runs on the board (the `NoChatPlatform` condition says so), and the first-run inventory report waits a
  day for a human connecting over chat — read it meanwhile with
  `kubectl exec platform-agent-shell-0 -n kubeagents-system -c shell -- cat /opt/data/INVENTORY.md`
  (the report is on the shell sandbox pod, not the agent pod); a day after the sweep it is filed as
  an issue labelled `agent:onboarding` in the GitOps repository when that is on GitHub (else in the
  install's one managed GitHub repository), and a report
  that could not be filed is retired a week after the sweep (INSTALL.md, "What to Expect After
  Installation").

## GitOps Forge Configuration

Read [references/gitops-forges.md](references/gitops-forges.md) when configuring a GitOps repository on GitHub (App + Cloud KMS token minter, including GitHub Enterprise Server), GitLab (`gitlab.com` or self-managed), or Bitbucket (Cloud or Data Center).

## Supported Command-Line Flags

Read [references/cli-flags.md](references/cli-flags.md) for the complete `install.sh` flag reference (or run `./install.sh --help` for the authoritative list).
