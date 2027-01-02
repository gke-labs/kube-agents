# Kubernetes Agentic Harness Installation & Setup Guide

This comprehensive, step-by-step guide explains how to install, configure, deploy, and verify the **Kubernetes Agentic Harness (`kube-agents`)** across different environments—from automated Google Cloud Platform (GCP) / GKE deployments to local development clusters and third-party multi-agent orchestrators.

> **What this file is.** A self-contained, executable procedure — runnable from a fresh clone with no
> network access to the documentation site, by a human or an AI agent. It deliberately carries the
> commands and nothing else.
>
> For the explanatory material — why each component exists, architecture, troubleshooting in depth,
> and the concept guides — see **<https://kubeagents.dev/>**. For the shared
> installer defaults and the `install.env` configuration model, see
> [`scripts/installer/README.md`](scripts/installer/README.md).

---

## Table of Contents

1. [Architecture & Overview](#architecture--overview)
2. [Prerequisites & Tooling Matrix](#prerequisites--tooling-matrix)
3. [Method 0: Zero-Friction One-Liner Installation (Fastest)](#method-0-zero-friction-one-liner-installation-fastest)
   - [Generate-Only Mode (Recommended for Existing Infrastructure)](#generate-only-mode-recommended-for-existing-infrastructure)
   - [Non-Interactive & AI Agent Execution Mode](#non-interactive--ai-agent-execution-mode)
     - [AI-Assisted Installation](#ai-assisted-installation)
4. [Method 1: The Install Engine — Terraform + Helm](#method-1-the-install-engine--terraform--helm)
   - [Step-by-Step Execution](#step-by-step-execution)
   - [GitHub Enterprise Server](#github-enterprise-server)
5. [The Shell Sandbox](#the-shell-sandbox)
6. [Method 2: Manual Kubernetes Cluster Deployment](#method-2-manual-kubernetes-cluster-deployment)
   - [Step 1: Install cert-manager](#step-1-install-cert-manager)
   - [Step 2: Create API Key & Access Secrets](#step-2-create-api-key--access-secrets)
   - [Step 3: Build & Push the Operator Image](#step-3-build--push-the-operator-image)
   - [Step 4: Deploy the Operator & CRDs](#step-4-deploy-the-operator--crds)
   - [Step 5: Deploy Integrations (LiteLLM & GitHub)](#step-5-deploy-integrations-litellm--github)
   - [Step 6: Apply Custom Resources](#step-6-apply-custom-resources)
7. [Method 3: Local Development & Fast Iteration](#method-3-local-development--fast-iteration)
8. [What to Expect After Installation](#what-to-expect-after-installation)
9. [Upgrading](#upgrading)
10. [Teardown & Cleanup](#teardown--cleanup)
11. [Troubleshooting & Common FAQ](#troubleshooting--common-faq)

---

## Method 0: Zero-Friction One-Liner Installation (Fastest)

Run the interactive one-liner installer directly in **Google Cloud Shell** or any authenticated bash terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash
```

_Substitute `<RELEASE_VERSION>` with the desired release tag from [GitHub Releases](https://github.com/gke-labs/kube-agents/releases) (for example, the latest one; a GitLab install needs `0.9.0` or later)._

For a GitOps repository on a GitHub Enterprise Server, add `--gitops-host` (and, for a private CA, `--gitops-ca-file`): see [GitHub Enterprise Server](#github-enterprise-server).

When running the official release installer (`<RELEASE_VERSION>/install.sh`) or executing inside an official release checkout or unpacked release archive, the release version is baked in and used automatically without prompting. A checkout of a release line (`release/<X.Y>`) that has moved past its latest release still carries that release's baked version but is not that release: run from that checkout, with the release's tag and full history fetched, `install.sh` defaults to the checkout's own commit, as a `main` checkout does, and says so; a clone that lacks the tag, or whose shallow history stops short of the release, is refused and told which fetch to run.

### What `install.sh` Automatically Handles:

- **`gcloud` Authentication**: Checks login state and launches auth flows if needed.
- **GCP Project & Region Selection**: Auto-detects the active project and prompts for confirmation; you can type a project ID that the discovered list does not show.
- **Install Sources**: Puts the Terraform configuration and chart on disk (this checkout, or a clone at the requested revision) and verifies they match the image ref _before_ the interview starts. A clone an earlier one-liner left at `$HOME/kube-agents` is moved to the requested release when it is clean (detached at the tag; a branch it was on stays where it was, and untracked files such as `install.env` are kept), and left alone when it has uncommitted changes, where verification then stops the run.
- **GKE Cluster Setup**: Provisions an Autopilot or Standard cluster (`--gke-cluster-mode`, Autopilot by default) or connects to an existing one. Autopilot is regional, so a zonal `--gcp-region` with no explicit `--gke-cluster-mode` builds Standard instead of failing; asking for `--gke-cluster-mode=autopilot` at a zone is still an error.
- **Chat Integrations**: Configures Google Chat and/or Slack when selected.
- **GitOps Repository**: Asks where the GitOps repository lives (GitHub, a GitHub Enterprise Server, or GitLab; for Bitbucket, pass `--gitops-forge` instead), or **Nowhere yet** to install without one; a later re-run of `install.sh` connects one. Without a repository the agent runs and the scheduled audits run, but an audit opens no ledger issue or pull request ([Each morning: the scheduled audits](#each-morning-the-scheduled-audits)).
- **AI Model Credentials**: Prompts for Gemini, OpenAI, or Anthropic credentials, selects Vertex AI (no key — Workload Identity), or points the gateway at an OpenAI-compatible server you run (model name, base URL, the egress it needs, and an optional key).
- **GKE Stockout Investigator**: Prompts on interactive runs to enable automated cluster-autoscaler `noScaleUp` diagnostics, defaulting to Yes when a Google Chat or Slack home channel is configured and No otherwise; non-interactive runs leave it off unless `--enable-stockout-investigator` or `ENABLE_STOCKOUT_INVESTIGATOR=true` is set. Also changeable from the Day-2 Control Panel (`./install.sh --menu`).
- **Long-Term Memory**: Asks whether the agents should remember anything between conversations, and if so which store (`--memory=file|hindsight|off`, default `file`). The default is **on**, and it is the store this repository shipped before the searchable one existed, so an upgrade that says nothing about memory keeps what it already has: per-user Markdown inside the pod (`multiuser_memory`), no extra services, suited to **small or personal** deployments — but the whole store is loaded into the model's context every turn, so it stops scaling past a few pages. Pick `hindsight` for **enterprise** deployments — ranked recall that stays affordable as the store grows, at the cost of an API server and a Postgres database in the cluster; it selects the `kube_agents_memory` provider. Pick `off` to retain nothing and run no database. The measurements behind that split, and how to change it later, are in [`docs/designs/memory.md`](docs/designs/memory.md).
- **Automated Engine Execution**: Generates `terraform/examples/full-install/terraform.tfvars` from the loaded configuration, records that configuration in `install.env` when a first install has none, and launches `lifecycle.sh apply` — a single `terraform apply` that provisions every GCP resource and installs the Helm chart, with the Terraform state kept in a versioned GCS bucket (`<project>-kube-agents-tfstate`).

The installer's engine is [Method 1](#method-1-the-install-engine--terraform--helm): the
[`terraform/examples/full-install`](terraform/examples/full-install/README.md) composition, which is
the canonical description of what gets created. When adopting a **pre-existing** cluster, four mutations
are checked out-of-band by `install.sh` before the apply: CMEK database encryption (a control-plane
update), Workload Identity pool enablement, node-pool migration to `GKE_METADATA` (recreates nodes;
requires `--migrate-node-pools` or `MIGRATE_NODE_POOLS=true`), and NetworkPolicy enforcement, where
the cluster's owner chooses between enabling the legacy Calico addon (`--enable-network-policy` or
`ENABLE_NETWORK_POLICY=true`; may recreate nodes) and installing without enforcement
(`--accept-no-network-policy` or `ACCEPT_NO_NETWORK_POLICY=true`; the cluster is left as it is and the
choice is recorded; unavailable when `--enable-web-console` / `WEB_CONSOLE_ENABLED=true` is enabled); see the site's
[cluster requirements](docs/site/src/content/docs/install/prerequisites.md#cluster-requirements).
On Standard clusters, Terraform also adds a `gvisor-pool` node pool unless `--enable-gvisor=false`.
Outside cluster adoption, two tasks stay outside Terraform: setting the managed-OTel collection scope
on freshly created clusters (no Terraform field exists) and the GitHub App private-key import into KMS
(the PEM must not enter Terraform state). A GitLab or Bitbucket install has no GitHub App, so it has no import. The installer sources
`scripts/installer/installer_common.sh`, which reads `install.defaults.env`, so its defaults
(region, cluster name, model provider, registry prefix) and its accepted values live in exactly
one place; see
[Shared defaults live in `installer_common.sh`](scripts/installer/README.md#shared-defaults-live-in-installer_commonsh).

Five behaviours worth knowing before the first run:

- **The image/source ref defaults to the release version (in release checkouts and bundles) or the checkout's `HEAD` commit SHA (on `main`)**, and must be a SemVer release tag or a full 40-character commit SHA. Provisioning refuses to start from a dirty or mismatched checkout so the scripts and the container image stay on one revision; pass `--allow-unverified-source` to override that while iterating on the installer itself. Do not install from a `main` checkout when targeting an official release: manifests and CRD schemas on `main` diverge from older releases, and `verify_local_source_ref` blocks mismatched revisions to prevent broken installations.
- **The agent's GCP IAM permission set defaults to `read-only`**, matching the provisioner. It
  controls cloud-plane writes only — Kubernetes RBAC is read-only in every set, and the GitOps
  pull-request path works in every set. See the site's
  [security and IAM reference](docs/site/src/content/docs/reference/security-and-iam.md).
- **Model-executing pods run sandboxed under gVisor** (`<agent>-shell`, `AgentProfile` workers, and
  A2A session pods, via `platformAgent.harness.experimental.shellSandbox.runtimeClassName`),
  because they execute model-authored commands that would otherwise share the node kernel. The
  gateway pod (`<agent>-gateway`) stays on the standard container runtime by default so its SQLite
  databases are not served over gVisor's gofer mount. Autopilot, the shape a fresh install creates,
  ships the RuntimeClass and needs no node pool, from GKE `1.27.4-gke.800` on — so the sandbox
  costs nothing there. On a Standard cluster it provisions a `gvisor-pool` node pool of one
  `e2-standard-4` per zone, autoscaling to two. The module's
  [sizing inputs](terraform/modules/gke-cluster/README.md#sizing-the-node-pools) resize it;
  `install.sh` writes none of the explicit `standard_*` or `gvisor_*` inputs, and sets or offers
  `TF_VAR_sizing_profile=fleet` on a fresh Standard install with 25 or more visible clusters when
  runtime sizing is `auto` or `fleet` and `TF_VAR_sizing_profile` / `TF_VAR_standard_machine_type`
  are unset (and accepts an exported `TF_VAR_sizing_profile`). Set other inputs as `TF_VAR_` lines in
  `install.env`, which Terraform reads where the generated tfvars
  is silent, and keep them there for every later run: `lifecycle.sh` refuses an apply that would
  resize a pool no sizing input asked to resize (the pool's own explicit input, or, for an attribute
  no explicit input decided at the last apply, a profile other than the one that apply recorded),
  the shape a lost line would otherwise plan. Pass
  `--enable-gvisor=false` to run on the standard container runtime.
- **Out-of-band change detection is on**, because a cluster reconciled from a GitOps repository is
  one where a change made outside that repository is worth reporting, and nothing else here
  reports it. It costs three GCP resources in the install's project — a Log Router sink, a Pub/Sub
  topic and a pull subscription — and a sink in each project a declared scope lists, and it reaches
  past the clusters this install manages: the sinks export the admin-activity audit records of
  every GKE cluster in those projects, including clusters this install does not manage, and the
  subscription retains a copy of them for 31 days. Opt out with
  `ENABLE_DRIFT_DETECTOR=false` in `install.env`. A first run records the
  `--enable-drift-detector=false` flag for you, because it is the run that writes that file; over
  an `install.env` that already exists the flag applies to one run and is recorded nowhere, which
  is why the line is the opt-out worth knowing. A second install in the same project
  names its own three (`TF_VAR_drift_pubsub_topic`, `_subscription`, `_sink`) or `lifecycle.sh`
  refuses its apply; see
  [the composition's README](terraform/examples/full-install/README.md).
- **Every run except `--dry-run` changes the project of your active `gcloud` configuration**, a
  `--generate-only` run too. `install.sh` runs `gcloud config set project` for the target project
  and does not set it back, so every terminal and process that uses that configuration points at
  the new project from then on. To keep your default as it is, give the run a configuration of its
  own, in the terminal that runs the installer:

  ```bash
  gcloud config configurations create kube-agents-install --no-activate
  gcloud config set account "$(gcloud config get-value account)" --configuration=kube-agents-install
  export CLOUDSDK_ACTIVE_CONFIG_NAME=kube-agents-install
  ```

  Then run the installer from that terminal, in any of its forms. `gcloud` reads
  `CLOUDSDK_ACTIVE_CONFIG_NAME` only in the processes that have it, so the installer's `gcloud`
  calls use and change `kube-agents-install`, and other terminals keep their project. The new
  configuration holds your account and nothing else: pass `--gcp-region` if your default
  configuration sets a region, and copy any other property that you rely on in the same way as
  the account. Export the same variable before you run `upgrade.sh`, `uninstall.sh` or your own
  `gcloud` commands for this install, so that they use the same project.

### Generate-Only Mode (Recommended for Existing Infrastructure)

When deploying `kube-agents` onto **pre-existing infrastructure** (an existing GKE cluster, shared VPC, or existing GCP project), running with `--generate-only` (or answering `g` at the installer's final confirmation prompt) is the **recommended approach**:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --generate-only \
  --gcp-project-id="my-gcp-project" \
  --gke-cluster-name="existing-cluster-name" \
  --gcp-region="us-central1"
```

#### Why `--generate-only` on Existing Infrastructure:

- **Operator Review Before Live Mutation**: Adopting existing infrastructure means `terraform apply` touches resources you did not create, so generating the inputs (`terraform.tfvars`, `install.env`) and reviewing them before the apply keeps that decision with the operator.
- **Out-of-Terraform Prerequisites & Operator Handoff**: The installer probes the target cluster, runs pre-apply validations without mutating GCP resources, and prints a checklist of the steps Terraform cannot perform (CMEK database encryption, the Workload Identity pool, NetworkPolicy enforcement, the GitHub App private key import, and the managed-OTel scope) for you to apply as they pertain to your cluster.

#### What `--generate-only` Does:

1. Probes cluster parameters and writes the complete configuration to `install.env` (if absent; over an existing one it updates only the keys listed in [The install configuration](scripts/installer/README.md#the-install-configuration-installenv)) and `terraform/examples/full-install/terraform.tfvars`.
2. Runs the same pre-flight checks a real run does — including the existing-cluster node-pool and NetworkPolicy consent gates, and the refusal for a cluster that cannot be described — without creating or modifying GCP resources. A cluster that needs `--migrate-node-pools`, or one that enforces no NetworkPolicy and was given neither `--enable-network-policy` nor `--accept-no-network-policy`, is refused here, exiting 1 with a `REFUSED_*` status. `install.env` and `terraform.tfvars` are written before these checks run, so a refused run leaves both on disk; what it withholds is the operator handoff and the `GENERATE_ONLY_SUCCESS` report, and the tfvars it leaves behind have not been validated.
3. Prints the exact step-by-step manual execution recipe:
   - **Out-of-Terraform prerequisites** for existing clusters (CMEK database encryption enablement, node-pool `GKE_METADATA` workload identity update, NetworkPolicy enablement, and, for GitHub only, Cloud KMS key creation for GitHub App private key signing).
   - **Terraform Apply execution** with remote state management via `lifecycle.sh`:
     ```bash
     cd terraform/examples/full-install
     KUBE_AGENTS_STATE_BUCKET="<project>-kube-agents-tfstate" KUBE_AGENTS_STATE_PREFIX="kube-agents/<cluster>" ./lifecycle.sh apply
     ```
   - **Post-apply steps** (managed-OTel collection scope, on a cluster this install created; with Google Chat or Slack on, the commands that print the chat app's setup checklist).
4. Exits with code `0` and writes `{"status": "GENERATE_ONLY_SUCCESS", ...}` to `/tmp/kube-agents-install-report.json`.

On a GitLab or Bitbucket install, the checks in step 2 skip the GitHub organization check.
Generate-only never creates the token Secret. On a first install it writes the forge keys into
`install.env` (for a Bitbucket Cloud access token, `GITOPS_IDENTITY` too), and over an existing
`install.env` it does not change them. After `lifecycle.sh apply`, create the Secret, as
[Dry run and generate-only](docs/site/src/content/docs/install/gitlab.md#dry-run-and-generate-only)
shows. The same rules apply to Bitbucket.

### Non-Interactive & AI Agent Execution Mode

For human operators, running the official release installer interactively (Method 0 above, or `./install.sh` inside an official release checkout or bundle) is strongly recommended on initial setup: it detects sensible defaults from your active `gcloud` session, prompts for mandatory cloud project and LLM provider credentials, and records configuration to `install.env`.

For headless environments, automated CI scripts, and AI Agent harnesses where no interactive TTY is available, execute the release-pinned installer non-interactively by supplying explicit CLI flags:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --non-interactive \
  --gcp-project-id="my-gcp-project" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only"
```

A GitOps repository is optional: give no GitOps flags to install without one (what that changes: [GitOps Repository](#what-installsh-automatically-handles) in the interactive list above).

When enabling GitOps pull-request automation with a repository on GitHub, also provide the GitOps repository and GitHub App parameters. For a repository on GitLab, see [GitOps Repository on GitLab](#gitops-repository-on-gitlab), for one on Bitbucket Cloud or Bitbucket Data Center, see [GitOps Repository on Bitbucket](#gitops-repository-on-bitbucket), and for one on a GitHub Enterprise Server, see [GitHub Enterprise Server](#github-enterprise-server):

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only" \
  --gitops-org="YOUR_GITHUB_ORG" \
  --gitops-repo="YOUR_GITOPS_REPO" \
  --github-app-id="YOUR_GITHUB_APP_ID" \
  --github-pem-path="/path/to/app-private-key.pem"
```

_(If the Cloud KMS key was already imported Ahead-Of-Time, `--github-pem-path` can be omitted; see [Token Minter Guide](docs/site/src/content/docs/deploy/token-minter.md). For GitLab, Bitbucket or self-managed Gitea GitOps repositories, see [GitLab as the GitOps forge](docs/site/src/content/docs/install/gitlab.md), [Bitbucket as the GitOps forge](docs/site/src/content/docs/install/bitbucket.md) and [Gitea as the GitOps forge](docs/site/src/content/docs/install/gitea.md).)_

`--github-app-id` is the App's number (its settings page, **General**, "App ID"), not its name or slug; the installer refuses anything else, `--dry-run` included. An applying run, or a `--generate-only` handoff, records `GITOPS_ORG`, `GITOPS_REPO` and `GITHUB_APP_ID` in `install.env`, adding the ones the file lacks and replacing any it records with a different value, so `upgrade.sh`, which renders from the file alone, keeps GitOps on. The PEM path is never recorded: once imported, the key lives in Cloud KMS.

To run pre-flight checks and output configuration state (`terraform.tfvars` and
`/tmp/kube-agents-install-report.json`) without creating cloud resources — the dry run also
validates the Terraform configuration, and previews the full resource plan when Application
Default Credentials are available:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --dry-run \
  --non-interactive \
  --gcp-project-id="my-gcp-project"
```

_Guidance for AI Agents:_ For production deployments, deploy or test from an official release using the release installer (`<RELEASE_VERSION>/install.sh`), the published release tarball (`kube-agents-<RELEASE_VERSION>.tar.gz` from [GitHub Releases](https://github.com/gke-labs/kube-agents/releases), e.g. for the latest release tag; a GitLab install needs `0.9.0` or later), or `git clone --branch <RELEASE_VERSION>` if a Git checkout is specifically needed. Do not deploy from a `main` checkout: manifests and CRD schemas on `main` diverge from released versions, and `verify_local_source_ref` blocks mismatched revisions.

#### GitOps Repository on GitLab

When the GitOps repository is on GitLab (gitlab.com or a self-managed instance), use the GitLab
flags in place of the GitHub App flags. GitLab support starts in release 0.9.0. Use 0.9.0 or a later
release as `<RELEASE_VERSION>`. The latest release is on
[GitHub Releases](https://github.com/gke-labs/kube-agents/releases/latest). A GitLab install has no
GitHub App and no token minter. The installer refuses `--github-app-id` and `--github-pem-path`
with `--gitops-forge=gitlab`. The Go and Cloud KMS prerequisites of the PEM import do not apply.

To let the agent read a private GitLab context repository, also set `GITLAB_READ_TOKEN_FILE` to a
file or `<(command)` that holds a read-only token (Reporter role, `read_repository` scope only). Use
a release whose `install.env.example` lists `GITLAB_READ_TOKEN_FILE`; an older release ignores it.
See "Private context repositories" on the
[GitLab install page](docs/site/src/content/docs/install/gitlab.md#private-context-repositories).

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only" \
  --gitops-forge=gitlab \
  --gitops-host="gitlab.example.com" \
  --gitops-repo="platform/infra/gitops" \
  --gitlab-token-file=<(pass show gitlab/agent-token | head -n1)
```

Rules for the agent:

- Ask the operator for the GitLab host and the project's full path. The operator creates the project
  before the install. The installer does not create it.
- `--gitops-host` is a lowercase DNS name with at least two labels, such as `gitlab.corp.internal`.
  It has no scheme, port or path. Do not give it for gitlab.com. The installer refuses a GitHub
  hostname. The broker connects to the host with HTTPS on port 443.
- `--gitops-repo` is the project's full path with its nested groups (`group/subgroup/project`), or
  its `https://` URL on that host. Do not put the host in the path. `--gitops-org` is not used.
- The token is a group or project access token with the `api` and `write_repository` scopes and the
  Developer role. On a GitLab tier without group or project access tokens, it is a personal access
  token of a dedicated account that is a Developer member of the project. It is never a person's
  own token.
- The broker uses the token only for the declared repositories. Another project in the
  same group gets no write token. `inspect-repository` reads a public project with no token, and a
  private one only when it is a context repository and a read-only token is stored. A project outside those groups is refused. For `platform/infra/gitops`, the group
  is `platform/infra`. The token limits what GitLab lets the broker do. Tell the operator to use the token with the smallest reach. That
  is a project access token on the GitOps project, or a group access token on `platform/infra`,
  not on `platform`.
- Do not ask the operator to paste the token. Do not put the token in a flag value, a variable or
  the transcript. Use one of these:
  - Do not give `--gitlab-token-file`. The install completes and prints the command that creates
    the Secret, and the operator runs it. Until then, every GitLab call answers
    `FORGE_CREDENTIAL_UNAVAILABLE`. No restart is necessary after the operator creates it.
  - Give `--gitlab-token-file` a file, or a process substitution such as the `pass` example above.
    The installer reads the whole source and removes all whitespace from it, newlines inside it
    too. The source must hold only the token. A `pass` entry with more lines needs `| head -n1`.
    The operator unlocks `gpg-agent` before the run. `/dev/stdin` works only with `./install.sh`
    from an unpacked release: under `curl … | bash`, standard input is the script itself.
- Only when a private CA signed the instance's certificate, add
  `--gitops-ca-file="$HOME/secure/internal-ca.pem"` to the command above. Do not give it for
  gitlab.com or for a certificate from a public CA. The installer refuses it without a
  self-managed `--gitops-host`. It is a regular PEM file with the root CA, and also the
  intermediate CAs if the server does not send them. Do not use `/dev/stdin` or a process
  substitution for it. The installer stores it in the Secret `gitlab-forge-ca`. Only the
  credential broker trusts the CA, and only for that host. Use a release whose
  `install.sh --help` lists `--gitops-ca-file`.
- `--dry-run` and `--generate-only` check that the token source is readable, and stop the run if a
  regular token file is empty. They store no token, and they do not read `/dev/stdin` or a process
  substitution. They check the content of a regular CA file. `--generate-only` never creates the
  Secrets. On a first install it writes the GitLab keys into `install.env`. Over an existing
  `install.env`, it does not change them, so set `GITOPS_FORGE`, `GITOPS_HOST`, `GITOPS_REPO`,
  `GITLAB_TOKEN_SECRET` and, for a private CA, `GITOPS_CA_SECRET` in that file before
  `lifecycle.sh apply`. Otherwise the next `upgrade.sh` removes the GitLab forge. After the apply,
  the person who runs the install creates the Secrets by hand (Terraform only names them), as
  [Dry run and generate-only](docs/site/src/content/docs/install/gitlab.md#dry-run-and-generate-only)
  shows.
- Before the install, check the token. On a cluster that already exists, also check the network
  path before the install, in the `default` namespace, because `kubeagents-system` does not exist
  yet. On a new cluster, check the network path after the install. After
  the install, check the connection. [GitLab as the GitOps forge](docs/site/src/content/docs/install/gitlab.md)
  gives the commands. It also has the network, DNS, certificate, token expiry and rotation rules,
  the `install.env` keys, and what the install declares.

#### GitOps Repository on Bitbucket

When the GitOps repository is on Bitbucket Cloud (`bitbucket.org`) or on a Bitbucket Data Center
instance, use the Bitbucket flags in place of the GitHub App flags. Bitbucket support starts in
release 0.29.0. Use 0.29.0 or a later release as `<RELEASE_VERSION>`. A Bitbucket install has no
GitHub App and no token minter. The installer refuses `--github-app-id` and `--github-pem-path` with
a Bitbucket forge. The Go and Cloud KMS prerequisites of the PEM import do not apply.

Bitbucket Cloud:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only" \
  --gitops-forge=bitbucket \
  --gitops-repo="acme/gitops" \
  --gitops-token-file=<(pass show bitbucket/agent-token | head -n1)
```

Bitbucket Data Center: use `--gitops-forge=bitbucket-datacenter`, add
`--gitops-host="bitbucket.example.com"`, and give `--gitops-repo="INFRA/gitops"`.

Rules for the agent:

- Ask the operator which product it is (Bitbucket Cloud or Data Center) and for the repository's
  path. The operator creates the repository, with one commit on its default branch, before the
  install. The installer does not create it.
- `--gitops-repo` is `workspace/repo-slug` on Cloud (the workspace ID is lowercase) and
  `PROJECTKEY/repo-slug` on Data Center. A Data Center personal repository (`~user/repo`) is not
  supported. `--gitops-org` is not used.
- Cloud needs no `--gitops-host`. Data Center needs it: the hostname alone. The instance must serve
  at the root path on port 443. If it serves under a context path or on another port (for example
  `:7990`), tell the operator that this release does not support it, and that a reverse proxy at
  the root on 443 is the way. Do not guess a host.
- The token, on Cloud: the API token (with scopes) of an Atlassian account that exists only for this
  install, a workspace access token on Premium, or a repository access token for an install with
  one repository. On Data Center: a project HTTP access token with Repository write. It is never a
  person's own token. [Bitbucket as the GitOps forge](docs/site/src/content/docs/install/bitbucket.md#before-you-start)
  lists the exact scopes.
- A Cloud workspace, project or repository access token cannot name its own account. Give
  `--gitops-identity='{<account-uuid>}'`, quoted. If the operator does not know the UUID yet, install
  without it and follow "Find the identity of an access token" on the
  [Bitbucket install page](docs/site/src/content/docs/install/bitbucket.md#find-the-identity-of-an-access-token).
  An API token and a Data Center project token need no identity.
- Do not ask the operator to paste the token. Do not put the token in a flag value, a variable or
  the transcript. Either leave out `--gitops-token-file` (the install prints the command that
  creates the Secret, and the operator runs it), or give it a file or a process substitution, as
  above. `--gitlab-token-file` is the same flag under its old name.
- On an install whose `install.env` records another forge with a token (GitLab, or the other
  Bitbucket product), give the new token with `--gitops-token-file` or name its Secret with
  `--gitops-token-secret`: the installer refuses to keep the recorded Secret, which holds the old
  forge's token. A run with no terminal is refused like a non-interactive one. When the recorded
  Secret is kept and no read token is given, the installer removes its `read-token` key. A switch
  also drops the recorded repository path, so give `--gitops-repo`. A switch that stops before the
  new token is stored stays pending in `install.env` (`GITOPS_SWITCH_FROM_FORGE`,
  `GITOPS_SWITCH_FROM_SECRET`), and the next run needs the same flags.
- Only for a Data Center instance whose certificate a private CA signed, add
  `--gitops-ca-file="$HOME/secure/internal-ca.pem"`. The installer stores it in the Secret
  `bitbucket-forge-ca`. The installer refuses it for Cloud.
- Bitbucket has no issue tracker. The fleet audits keep their ledger in the report store and post
  to chat, and they still open pull requests in the GitOps repository. Tell the operator so.
- After the install, check the connection with `vcs.py identity`. [Bitbucket as the GitOps forge](docs/site/src/content/docs/install/bitbucket.md)
  gives the commands, the network and certificate rules, and token rotation.

#### AI-Assisted Installation

To hand the install to an AI coding assistant, give it this prompt. It needs no checkout of this
repository:

```text
Install the latest official release of kube-agents (github.com/gke-labs/kube-agents) into my GCP project.
Follow INSTALL.md from that release tag — do not invent installer URLs, namespaces, or model names.
First inspect my gcloud project and existing GKE clusters and confirm the target, cluster, model provider,
and credential with me. Run install.sh with --dry-run and show me its printed summary before you change anything.
Only run the real install after I say yes.
```

An assistant working in a checkout of this repository also picks up the
[`install-kube-agents`](.agents/skills/install-kube-agents/SKILL.md) skill from `.agents/skills/`
(`.claude/skills/` links to it), which covers the same install; the steps below apply either way.

An agent given that prompt, or reading this file on its own, follows these steps:

1. Resolve the latest stable release tag from
   [GitHub Releases](https://github.com/gke-labs/kube-agents/releases) and substitute it for
   `<RELEASE_VERSION>` below.
2. Read the operator's environment and confirm the target with them before going further —
   project, cluster, its location (the zone, not the region, for a zonal cluster, exactly as
   `clusters list` shows it), model provider (`gemini`, `vertex_ai`, `anthropic`, `openai`, `openai_compatible`, `sap`, or
   another LiteLLM provider slug),
   where the model credential comes from, and, if the operator wants GitOps pull requests, the
   forge that holds the GitOps repository (GitHub, GitLab, Bitbucket Cloud or Bitbucket Data
   Center) and its path:

   ```bash
   gcloud config get-value project
   gcloud container clusters list --project="YOUR_GCP_PROJECT_ID"
   ```

3. Run the dry run with the confirmed values from a directory that is not a kube-agents checkout
   and holds no `install.env`; the installer would load one found there in place of
   `$HOME/kube-agents/install.env`. Run from a checkout, the installer uses that checkout's
   sources, and a real run refuses one that
   is not at `<RELEASE_VERSION>`; do not pass `--allow-unverified-source` to get past that. Run from
   elsewhere, it clones to, or reuses, `$HOME/kube-agents` (see Install Sources under
   [Method 0](#method-0-zero-friction-one-liner-installation-fastest)), and a real run refuses a
   clone there with uncommitted changes. A dry run regenerates `terraform.tfvars` in that clone, so
   back it up first if it belongs to a live deployment. If `$HOME/kube-agents/install.env` exists,
   it records an earlier install, and the installer loads it before any flag: its chat, Slack,
   GitOps, memory and key settings carry into this one, and the pre-flight summary does not show
   all of them. Ask the operator whether this install is that same deployment. If it is not, have
   them move the file aside (for example to `install.env.<old-cluster>`) before the dry run, so the
   new install records its own; the moved file still serves the old deployment through
   `KUBE_AGENTS_INSTALL_ENV`. For `gemini`, `openai` or `anthropic`, have
   the operator export `GEMINI_API_KEY`, `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` in the shell before
   starting, so the key stays out of the command line and the agent's transcript; `vertex_ai` needs
   no key, and `gemini` can instead read one from the Secret Manager secret
   `DEFAULT_GEMINI_API_KEY_SECRET_NAME` names in `install.defaults.env`. Without a key, the
   installer only warns, and the agent it installs cannot call a model. `openai_compatible` has no
   defaults: confirm the model name the server serves (`--model-default-name`), its base URL
   (`--openai-compatible-api-base`), and either the server pod's port for an in-cluster Service
   (`--openai-compatible-target-port`) or the CIDRs of a private address
   (`--openai-compatible-egress-cidrs`), and add those flags to the dry run; its key is optional and
   goes in `OPENAI_COMPATIBLE_API_KEY`. `sap` (SAP AI Core) and any other LiteLLM provider slug take
   their credentials from a Secret the operator creates in the agent's namespace and names with
   `--litellm-env-secret` (the SAP service key under `AICORE_SERVICE_KEY`; a slug outside the menu
   also needs `--model-default-name`); the same flag carries an `openai_compatible` gateway's OAuth2
   client credentials, and a custom Vertex AI endpoint host (`VERTEXAI_API_BASE`) for `vertex_ai`. [Inference gateway](docs/site/src/content/docs/concepts/inference-gateway.md#a-credentials-secret-for-the-gateway)
   has every setting. For a GitOps repository on
   GitLab or Bitbucket, do not ask the operator to paste the token. The two safe ways are in
   [GitOps Repository on GitLab](#gitops-repository-on-gitlab) and
   [GitOps Repository on Bitbucket](#gitops-repository-on-bitbucket).

   ```bash
   curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
     --dry-run \
     --non-interactive \
     --gcp-project-id="YOUR_GCP_PROJECT_ID" \
     --gke-cluster-name="YOUR_CLUSTER_NAME" \
     --gcp-region="YOUR_CLUSTER_LOCATION" \
     --model-provider="YOUR_MODEL_PROVIDER"
   ```

   Show the operator the dry run's printed summary and warnings, not only the `status` in
   `/tmp/kube-agents-install-report.json`: the report says `DRY_RUN_SUCCESS` even when a real run
   will be refused. On an existing cluster, the summary's `Existing Cluster Mutations (Adoption)`
   block lists every change the install makes to it, and marks `Refused` each one that needs a
   consent flag.

4. On an existing cluster, add the flag each `Refused` line names (`--migrate-node-pools`,
   `--enable-network-policy` or `--accept-no-network-policy`) once the operator has agreed to it,
   and dry-run again until none remain. The same block lists changes that need no flag but cannot
   be reverted or add cost, such as enabling Workload Identity or CMEK, or creating the gVisor node
   pool; name each one to the operator too. Only after the operator approves, run the same command
   without `--dry-run`. A real run that still ends in a `REFUSED_*` status is a new question for
   the operator, not something to work around.

A flag left out does not always take the shipped default. A flag wins over an `install.env` from an
earlier run, which wins over an exported variable — including an exported API key — which wins over
`install.defaults.env`. The chat flags are the exception: over an existing `install.env`
one that disagrees with the file is refused. See
[`scripts/installer/README.md`](scripts/installer/README.md#the-install-configuration-installenv).

---

## Architecture & Overview

The Kubernetes Agentic Harness manages Kubernetes operations via an autonomous **Platform Agent (`platform`)** acting as the master custodian and architect.

- **Agent Configuration (`agents/platform`)**: Contains the system prompt and persona identity (`SOUL.md`), workspace instructions (`AGENTS.md`), runtime configuration (`config.yaml`), operational playbooks (`governance/`) that the scheduled governance jobs point at, their schedules (`cron/jobs.json`), and reusable skills (`skills/`).
- **Kubernetes Operator (`k8s-operator`)**: A Kubebuilder-powered Go operator that manages Custom Resource Definitions (`PlatformAgent`) and reconciles cluster lifecycle state.
- **Integrations**: Supports LiteLLM Gateway for LLM provider routing (Gemini, Vertex AI, OpenAI, Anthropic, or an OpenAI-compatible server you run) and enterprise messaging bridges (Google Chat, Slack).

---

## Prerequisites & Tooling Matrix

Before beginning installation, ensure your environment meets the requirements for your chosen installation method:

- **Method 0 (Interactive One-Liner)** & **Method 1 (IaC via Terraform + Helm)**: Standard automated deployment using prebuilt container images.
- **Method 2 (Manual Kubernetes / Kustomize)**: Advanced manual manifest deployment.
- **Method 3 (Local Development & Testing)**: Building and running operator binaries and container images locally.

| CLI Tool / Utility              | Required Version                                | Verification Command               | Description                                                                                                                                                                                                                                             | Applies To                                       |
| :------------------------------ | :---------------------------------------------- | :--------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | :----------------------------------------------- |
| **Google Cloud SDK (`gcloud`)** | `576.0.0+`                                      | `gcloud version`                   | GKE cluster access, IAM, and Artifact Registry. `576.0.0` is where `--managed-otel-scope` reached GA.                                                                                                                                                   | **All Methods**                                  |
| **`gke-gcloud-auth-plugin`**    | Standard                                        | `gke-gcloud-auth-plugin --version` | Required for `kubectl` to authenticate to GKE clusters (`gcloud components install gke-gcloud-auth-plugin`).                                                                                                                                            | **All Methods** (GKE)                            |
| **`kubectl`**                   | `1.28+`                                         | `kubectl version --client`         | Communicates with your target Kubernetes or GKE cluster.                                                                                                                                                                                                | **All Methods**                                  |
| **Terraform**                   | `~> 1.5`                                        | `terraform version`                | The install and lifecycle engine. `install.sh` offers to install it when missing.                                                                                                                                                                       | **Methods 0 & 1**                                |
| **Helm**                        | `3.14+`                                         | `helm version`                     | `upgrade.sh`'s fast path, standalone chart install, and the teardown's release uninstall on a cluster the install did not create. 3.14 for `--reset-then-reuse-values`, the hand-run upgrade path the chart documents.                                  | **Methods 0, 1, & 2**                            |
| **`jq`**                        | `1.6+`                                          | `jq --version`                     | JSON parsing utility used by `install.sh` and deploy scripts to read `images.json`, and by `upgrade.sh` to read the release's values and confirm the images it re-tagged.                                                                               | **All Methods**                                  |
| **GitHub CLI (`gh`)**           | `2.0+`                                          | `gh --version`                     | GitOps repository discovery, token management, and PR automation. The installer checks for it on every install, a GitLab install too, and installs it when it is missing.                                                                               | **Methods 0 & 1**                                |
| **`git`**                       | `2.20+`                                         | `git --version`                    | Clones configuration templates and resolves release tags.                                                                                                                                                                                               | **All Methods**                                  |
| **`python3`**                   | `3.x`                                           | `python3 --version`                | The installer's state readers, its pre-apply scope check, and `upgrade.sh`'s re-tag values filter use it.                                                                                                                                               | **Methods 0 & 1**                                |
| **Kubernetes Cluster**          | `1.29+` (`1.35+` for `AgentPlugin` OCI volumes) | `kubectl version`                  | Target Kubernetes or GKE cluster (`AgentPlugin` OCI volumes require K8s 1.35+ `ImageVolume` gate).                                                                                                                                                      | **All Methods**                                  |
| **`gcloud beta` component**     | Standard                                        | `gcloud beta --help`               | Required when adopting an existing unencrypted cluster for CMEK (`gcloud beta services identity create`) or purging backup plans during teardown (`gcloud beta container backup-restore`).                                                              | **Optional (CMEK / Backup Plan lifecycle)**      |
| **gettext (`envsubst`)**        | Standard                                        | `envsubst --version`               | Template substitution in development Kustomize deployment targets (`make -C k8s-operator deploy-*`).                                                                                                                                                    | **Method 2 only**                                |
| **OpenSSH (`ssh-keygen`)**      | Standard                                        | `ssh -V`                           | Mints the shell sandbox SSH keypair in Method 2 Step 2 and in `upgrade.sh`'s backfill; `install.sh` and the Terraform composition mint it without it (`tls_private_key`).                                                                               | **Method 2 and `upgrade.sh`**                    |
| **Go**                          | `1.27+`; `1.21+` for the PEM import             | `go version`                       | Required for bootstrapping development tooling (`controller-gen`, `kustomize`), running tests, building operator binaries, or importing a GitHub App private key (`.pem`) into Cloud KMS via `install.sh` / Minty CLI. A GitLab install imports no key. | **Methods 2 & 3, or Method 0/1 with PEM import** |
| **Docker / Podman**             | `20.10+`                                        | `docker --version`                 | Required when building operator or agent container images locally (`make docker-build`, `make dev-rebuild-agent`).                                                                                                                                      | **Methods 2 & 3 only**                           |

`install.sh` checks for the GitHub CLI on a [GitHub Enterprise Server](#github-enterprise-server) install too, but the install does not use it there. The Terraform + Helm method for a GitHub Enterprise Server does not need it.

A cluster you bring yourself, rather than one the installer creates, also needs Workload Identity,
NetworkPolicy enforcement, and the rest of the site's
[cluster requirements](docs/site/src/content/docs/install/prerequisites.md#cluster-requirements).
The site's [prerequisites](docs/site/src/content/docs/install/prerequisites.md) also cover the
project's `default` VPC network and a second install for the same GitHub App.

---

## Method 1: The Install Engine — Terraform + Helm

This is the engine [Method 0](#method-0-zero-friction-one-liner-installation-fastest) drives, usable
directly when the install should live in version-controlled IaC (GitOps, CI-driven environments)
instead of an interview. One `terraform apply` of the
[`terraform/examples/full-install`](terraform/examples/full-install/README.md) composition
provisions every GCP resource — the GKE cluster (`cluster_mode = "autopilot"` or `"standard"`, or
`create_cluster = false` for a cluster somebody else made), the agent's identity and IAM, optionally
the Google Chat backend, the GitHub minter's KMS resources, and a Backup for GKE plan — and installs
the [`charts/kube-agents`](charts/kube-agents/README.md) Helm chart on top, which owns every
Kubernetes resource (operator, PlatformAgent CR, LiteLLM gateway, and the optional Hindsight store
and GitHub minter workloads).

- **Canonical guide (self-contained):** [`terraform/examples/full-install/README.md`](terraform/examples/full-install/README.md)
- Drive it through [`lifecycle.sh`](terraform/examples/full-install/lifecycle.sh) rather than bare
  `terraform` commands: `apply` adopts the Cloud KMS resources GCP refuses to delete and any Pub/Sub
  topic or subscription that already exists, and an approved `apply` (`-auto-approve`) retries past Cloud
  KMS's first-enablement 403; `destroy` handles the teardown asymmetries a bare `terraform destroy`
  trips over; and `plan` reports what an apply would change while creating nothing.
- The composition installs `cert-manager` automatically (`enable_cert_manager`, default true), so
  you do **not** need to install it yourself on this path. (You do for
  [Method 2](#method-2-manual-kubernetes-cluster-deployment).) If your pre-existing cluster already
  has `cert-manager` installed, export `SKIP_CERT_MANAGER=true` before running `install.sh` (or set
  `enable_cert_manager = false` in `terraform.tfvars`) so the install does not fail colliding on
  existing CRDs.
- The manual Chat/Slack registrations in
  [Step 5 of this method](#step-5-enable-google-chat--slack-integrations-manual-required-steps)
  apply however the engine is driven.
- The Terraform composition defaults `image_tag` to `"latest"` on `main` (in CI/CD pipelines it is passed explicitly with the test build commit SHA, and on release checkouts or unpacked release bundles it is automatically stamped with the released SemVer version; see the [composition README](terraform/examples/full-install/README.md#the-image_tag-rule)).

### Step-by-Step Execution

#### Step 1: Obtain the Release Sources

Download and extract the self-contained release archive from [GitHub Releases](https://github.com/gke-labs/kube-agents/releases) (recommended):

```bash
curl -fsSL https://github.com/gke-labs/kube-agents/releases/download/<RELEASE_VERSION>/kube-agents-<RELEASE_VERSION>.tar.gz | tar -xz
cd kube-agents-<RELEASE_VERSION>
```

Alternatively, if you require a Git repository checkout, clone pinned to an official release tag (for example, the latest one; a GitLab install needs `0.9.0` or later):

```bash
git clone --branch <RELEASE_VERSION> https://github.com/gke-labs/kube-agents.git
cd kube-agents
```

> [!CAUTION]
> Do not clone `main` to deploy an official release: manifests and CRD schemas on `main` diverge from released container images. A mismatched checkout will fail `verify_local_source_ref` to prevent broken deployments.

#### Step 2: Authenticate with Google Cloud

Authenticate your `gcloud` CLI and set Application Default Credentials:

```bash
gcloud auth login
gcloud auth application-default login
```

#### Step 3: Apply the Composition

The interactive way is running the official release installer (Method 0 above, or `./install.sh` from this release checkout or unpacked bundle), which writes the
`terraform.tfvars` for you. Hand-driven:

```bash
cd terraform/examples/full-install
cp terraform.tfvars.example terraform.tfvars   # then edit it
KUBE_AGENTS_STATE_BUCKET=auto ./lifecycle.sh apply
```

- `KUBE_AGENTS_STATE_BUCKET=auto` keeps the Terraform state in a versioned GCS bucket
  (`<project>-kube-agents-tfstate`, prefix `kube-agents/<cluster>`), created on first use. Omit it
  for local state — fine for a hand-driven evaluation, wrong for anything `uninstall.sh` or
  `upgrade.sh` should later find. The state contains every secret the install was given; the
  bucket's IAM is its protection.
- `install.sh` re-runs are idempotent: it loads `install.env` from the first run, regenerates
  `terraform.tfvars` from it, and `terraform apply` reconciles whatever changed. Flags you omit
  keep the value the file records rather than reverting to a default, so bumping `--image-tag`
  alone changes only the image tag. To change configuration, edit `install.env` (copy
  `install.env.example` and `chmod 600` it if the first install has not written one yet — the
  example is tracked world-readable and the file it becomes holds your API keys) and re-run, run
  the installer with `--menu` (e.g. `./install.sh --menu` or `$HOME/kube-agents/install.sh --menu`)
  where Save & Apply re-applies through the same engine, or edit your
  hand-written tfvars and re-apply.

- **GitOps on GitLab**: set `gitops_forge = "gitlab"`, `gitlab_repo` (the project's full path, with
  nested groups), `gitops_host` for a self-managed instance (empty means gitlab.com), and
  `gitlab_token_secret_name` (default `gitlab-forge-token`). For an instance behind a private CA,
  also set `gitlab_ca_secret_name`. Leave `github_repo` and `enable_github_minter` unset: a GitLab
  install has no token minter. Terraform names the Secrets and does not create them. Create them in
  the agent's namespace after the apply, as
  [GitLab as the GitOps forge](docs/site/src/content/docs/install/gitlab.md) shows, so that the token
  never enters `terraform.tfvars` or the Terraform state.

- **GitOps on Bitbucket**: set `gitops_forge = "bitbucket"` (Bitbucket Cloud) or
  `"bitbucket-datacenter"`, `gitops_repo_path` (`workspace/repo-slug` or `PROJECTKEY/repo-slug`),
  `gitops_host` for Data Center, `gitops_token_secret_name` (default `bitbucket-forge-token`), and,
  when needed, `gitops_ca_secret_name` (Data Center behind a private CA) and `gitops_identity` (a
  Cloud access token). Leave `github_repo` and `enable_github_minter` unset. Create the Secrets in
  the agent's namespace after the apply, as
  [Bitbucket as the GitOps forge](docs/site/src/content/docs/install/bitbucket.md) shows.

- **Existing Infrastructure Recommendation**: When installing on pre-existing infrastructure (such as an existing GKE cluster or shared VPC), using `./install.sh --generate-only` (see [Generate-Only Mode](#generate-only-mode-recommended-for-existing-infrastructure)) is recommended to auto-generate `terraform.tfvars`, run pre-apply validation checks, and review prerequisites before applying.

- **Private Container Registry**: If your GKE clusters may only pull from an approved registry, see
  [Private container registry](#private-container-registry) below for the full recipe. Mirroring
  only the `kube-agents` images is not enough on its own: `image_registry` (or `install.sh`'s
  `--registry-prefix`) covers the first-party images this project builds, the two AgentPlugin
  images among them when their plugins are enabled, and LiteLLM, fluent-bit, the NATS bus's
  four images and Hindsight need `third_party_image_registry` (or
  `--third-party-registry-prefix`) as well; cert-manager is separate (see the composition README).

- **The A2A stack**: every install runs it. The operator renders the NATS bus, the A2A gateway,
  the auth callout, the capability verifier, the MCP server, the profile
  dispatcher and the `hermes-bridge` container in front of the agent, whatever the
  `PlatformAgent`'s deprecated `spec.mode` says
  ([the upgrade guide](docs/site/src/content/docs/install/upgrade.md#moving-to-the-a2a-stack)
  covers an install made before the stack was unconditional). An install that mirrors its
  third-party images (`--third-party-registry-prefix`) pulls the bus's four images from the
  mirror too: the chart renders them from `a2aBus.images` under
  `global.thirdPartyImageRegistry`, as it does fluent-bit. A `PLATFORM_AGENT_MODE` line left in
  `install.env` is read and ignored, with one notice.
  The A2A gateway takes Slack, with or without Google Chat, so before applying an install whose
  Slack is on check three Slack keys: `SLACK_ALLOWED_USERS` holds member IDs such as `U0123ABCD`, not emails, which match
  nobody; `SLACK_HOME_CHANNEL`, if set, is a channel ID (`C...` or `G...`), not a DM or a user;
  `SLACK_BOT_TOKEN` is one workspace's token, not a comma-separated list, with no comma or space
  left in it. Both front doors refuse an apply that fails any of them. The Hermes Slack platform
  never matched emails either: it compares each sender's member ID exactly, so an email there has
  never admitted anyone.

- **Dry-run check**: To preview actions without modifying cloud infrastructure:
  ```bash
  curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
    --dry-run \
    --non-interactive \
    --gcp-project-id="my-gcp-project"
  # or, hand-driven from repo, plain:  terraform plan
  ```

#### Security & CMEK Encryption

The automated installer includes local state hardening and Cloud KMS (CMEK) etcd database encryption:

- **Local State Security**: The `install.env` configuration — and the `terraform.tfvars` generated from it — is protected with strict file permissions (`umask 077`, `chmod 600`). An `install.env` the installer wrote is 0600 from the start; one you created by copying `install.env.example` is whatever your umask made it, so `chmod 600` it yourself. `install.sh` tightens a group- or world-readable one when it loads it and prints what it did. The Terraform **state** additionally holds every secret in plaintext; it lives in the versioned GCS state bucket, whose IAM is its protection.
- **GKE Database Encryption (CMEK)**: GKE etcd database encryption is configured automatically using Cloud KMS (`kms_keyring_name` / `kms_key_name`, default `platform-agent-keyring` / `k8s-secret-encryption-key`; `GKE_DB_KMS_KEYRING` / `GKE_DB_KMS_KEY` in `install.env` set both). On a **pre-existing** cluster Terraform cannot enable it, so `install.sh` enables Cloud KMS encryption on the control plane as a `gcloud` pre-step before the apply (a permanent, non-revertible cluster update), reading the same two keys.
- **`ALLOW_UNENCRYPTED_SECRETS`**: Set `ALLOW_UNENCRYPTED_SECRETS=true` before running `install.sh` against an existing unencrypted cluster to skip that CMEK pre-step (testing environments only).
- **`MIGRATE_NODE_POOLS`**: kube-agents requires Workload Identity (`GKE_METADATA`) to authenticate agent and operator pods. On existing clusters, migrating legacy node pools to `GKE_METADATA` can recreate nodes and restart workloads. Pass `--migrate-node-pools` / `MIGRATE_NODE_POOLS=true` to authorize migration; without opt-in, `install.sh` aborts before making any cluster changes (`REFUSED_MISSING_NODE_POOL_MIGRATION`).
- **`ENABLE_NETWORK_POLICY`**: kube-agents ships NetworkPolicies that isolate the agent's execution sandbox, and they enforce only on Dataplane V2 or with the legacy Calico addon. On an existing GKE Standard cluster with neither, `--enable-network-policy` / `ENABLE_NETWORK_POLICY=true` authorizes enabling Calico, which can recreate nodes and restart workloads. This is one of two answers (or the only answer when `--enable-web-console` / `WEB_CONSOLE_ENABLED=true` is enabled); without either, `install.sh` aborts before making any cluster changes (`REFUSED_MISSING_NETWORK_POLICY`).
- **`ACCEPT_NO_NETWORK_POLICY`**: the other answer. `--accept-no-network-policy` / `ACCEPT_NO_NETWORK_POLICY=true` installs onto such a cluster without modifying it (unavailable when `--enable-web-console` / `WEB_CONSOLE_ENABLED=true` is enabled, as the web console requires NetworkPolicy enforcement). Every NetworkPolicy the install ships is then inert, the agent sandbox's included; the choice is recorded in the install report (`network_policy_enforcement`) and on the `PlatformAgent` (`kubeagents.x-k8s.io/network-policy-enforcement`). Record the key in `install.env`, or the next `upgrade.sh` is refused for the enforcement this install accepted; remove it once the cluster enforces, or every later apply waives that check. The site's [Installing without NetworkPolicy enforcement](docs/site/src/content/docs/install/prerequisites.md#installing-without-networkpolicy-enforcement) says exactly what stops being enforced. Mutually exclusive with `ENABLE_NETWORK_POLICY`.
- **`PERSIST_SECRETS_ON_DISK`**: By default (`PERSIST_SECRETS_ON_DISK=true`), credentials (API keys, Slack tokens) are saved to `install.env`. Set `PERSIST_SECRETS_ON_DISK=false` to keep them out of every file the installer writes; they travel to Terraform as `TF_VAR_*` and later runs recover them from the live `platform-agent-secrets` Secret.

#### Private container registry

If your clusters may only pull from an approved registry, copy every image the install needs
there first, then export both registry prefixes before provisioning:

```bash
# Set to the target release tag (as listed on GitHub Releases) matching your release installation
export IMAGE_TAG="<RELEASE_VERSION>"

make mirror-images MIRROR_PREFIX=registry.example.com/kube-agents

curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  -y \
  --registry-prefix=registry.example.com/kube-agents \
  --third-party-registry-prefix=registry.example.com/kube-agents
```

`make mirror-images` reads `images.json` at the repository root — the inventory of every image
an install pulls — and copies each one, keeping the trailing image name only.

When using the official release installer (`<RELEASE_VERSION>/install.sh`), the image tag is baked in and matches the release version automatically. Ensure `IMAGE_TAG` used during mirroring matches that exact release version so the mirrored images and install sources stay aligned.

The two flags are separate because the images fall into two groups. `--registry-prefix`
(`image_registry` in tfvars) replaces `ghcr.io/gke-labs/kube-agents` for the images this project
builds — the operator, the agent, the credential proxy, the shell sandbox, the GitHub token minter,
and the two AgentPlugin images when their plugins are enabled. `--third-party-registry-prefix`
(`third_party_image_registry`) covers the ones it does not: the LiteLLM gateway, the fluent-bit
sidecar, and Hindsight. **Neither implies the other**, so an install
that mirrors everything passes both, as above; empty leaves third-party images on their
upstream registries across the installer, Terraform composition, and Helm chart.
cert-manager is a separate Helm release the chart values never reach — the composition passes
`third_party_image_registry` to it when set.

See the [Docker images guide](docs/site/src/content/docs/deploy/docker-images.md) for the
inventory, the mirror script's options, the Helm and Terraform equivalents, and how to rebuild
from mirrored base images rather than copying.

#### Step 4: Verify Running Components

Verify that the operator, LiteLLM gateway, and custom resources are healthy:

```bash
kubectl get deployments -n kubeagents-system
kubectl get pods -n kubeagents-system
kubectl get platformagents --all-namespaces
```

#### Step 5: Enable Google Chat & Slack Integrations (Manual Required Steps)

If you enabled Google Chat or Slack during the install, perform the following required manual steps after the apply completes:

##### 1. Google Chat Configuration (`GOOGLE_CHAT_ENABLED=true`)

1. **Configure the Google Chat API endpoint in GCP Console**:
   - Open the Google Chat API configuration page: `https://console.cloud.google.com/apis/api/chat.googleapis.com/hangouts-chat?project=<CHAT_PROJECT_ID>` (where `<CHAT_PROJECT_ID>` is `<PROJECT_ID>` unless `--chat-project-id` / `CHAT_PROJECT_ID` was set to a separate project; when `--chat-manage-project=false` was used, first have the Chat project administrator run the `gcloud` commands printed by the installer)
   - Set the **App name** to `GKE Platform Agent Bot`.
   - Optionally set an **Avatar URL** pointing at an image you host.
   - Under **Connection settings**, select **Cloud Pub/Sub** and enter the Cloud Pub/Sub topic created during provisioning:
     ```text
     projects/<CHAT_PROJECT_ID>/topics/<CHAT_TOPIC_NAME>
     ```
   - Under **Visibility**, select **Specific people and groups in your domain** and enter your email address (`ALLOWED_USERS`).
2. **Send a Test Direct Message**:
   - Send a DM to the bot in Google Chat with the message `"Hi Platform Agent"`.
   - Neither this DM nor `/sethome` sets the home channel: the A2A gateway posts Google Chat's alerts and reports only to `GOOGLE_CHAT_HOME_CHANNEL`, a space name (`spaces/<id>`), or, with that empty, to the named space where the app is first mentioned top-level. The agent sends home posts to each platform that has a home channel, including one the gateway learned. With none, every enabled platform's gateway route refuses them and keeps them (up to fifty, for thirty days) for one digest once its channel is set. The installer warns before it applies with it empty (and `install.sh`'s setup interview asks you to confirm), and the PlatformAgent carries the `HomeChannelUnset` condition until it is set. A value that is not a space name turns the gateway's notify route off, so card reports back to their conversation stop too.
3. **Who is answered**:
   - The A2A gateway has no pairing: it answers the addresses in `ALLOWED_USERS`, or everyone the app is visible to when that is empty.
   - Re-display these instructions at any time from the repository root; the script prints the A2A gateway's checklist:
     ```bash
     ./scripts/installer/print_instructions_gchat.sh
     ```

##### 2. Slack Configuration (`SLACK_ENABLED=true`)

[Slack app setup](docs/site/src/content/docs/install/slack-app.md) covers creating the app, its tokens, the allowlist, the home channel and how to verify. The A2A gateway holds Slack, with or without Google Chat.

1. **Test Bot Connection**:
   - Nothing connects as the app until the install has applied its tokens, so before then the bot does not answer. That is expected, not a broken app.
   - Invite the bot to a channel or send a direct message: `"Hi Platform Agent"`.

- Re-display these instructions at any time from the repository root; the script prints the A2A gateway's checklist from the [Slack app setup](docs/site/src/content/docs/install/slack-app.md) page:
  ```bash
  ./scripts/installer/print_instructions_slack.sh
  ```

#### Step 6: Talk to the Agent With No Chat Platform

Both chat integrations are opt-in and off by default, so an install that enabled neither reaches
the agent over `kubectl exec`; the PlatformAgent carries the `NoChatPlatform`
condition, which says where the agent's findings go instead. `install.sh` prints these two commands when you choose "None" at the
chat prompt and again when it finishes, with the cluster, region, project and namespace already
filled in:

```bash
gcloud container clusters get-credentials <CLUSTER_NAME> --location <REGION> --project <PROJECT_ID> --dns-endpoint
kubectl exec -it deployment/platform-agent-gateway -n kubeagents-system -c platform-agent -- hermes -p platform
```

- `--dns-endpoint` applies only to a cluster that publishes an externally reachable DNS endpoint;
  `gcloud` rejects the flag on one that does not, so drop it there. The installer decides per
  cluster ([`scripts/installer/gke_dns_endpoint.sh`](scripts/installer/gke_dns_endpoint.sh)).
- `-c platform-agent` selects the Hermes container; the gateway pod runs three, so omitting it
  works but makes `kubectl` warn about which one it picked.
- `-p platform` reaches the Platform Agent directly. A bare `hermes` reaches the Planning Agent
  front door, which is where a chat message would have landed. See the site's
  [ChatOps](docs/site/src/content/docs/concepts/chatops.md) for the difference and for what a
  chat-less install does not exercise.
- If you also isolate `<agent>-gateway` itself via `deployment.availability.runtimeClassName: gvisor`,
  `kubectl port-forward` cannot see into the sandbox; use `kubectl exec` instead.

To add a chat platform later, edit `install.env` and re-run `./install.sh`, then follow Step 5:

- Google Chat: set `GOOGLE_CHAT_ENABLED=true` and `ALLOWED_USERS=` to the comma-separated emails
  allowed to use the agent. `./install.sh --menu` edits both for you.
- Slack: set `SLACK_ENABLED=true` and `SLACK_ALLOWED_USERS=` to the comma-separated Slack member
  IDs (for example `U0123ABCD`), not emails or display names: an email matches nobody. To find a
  member ID, open the person's Slack profile, then the **⋮** menu, then **Copy member ID**. Re-run
  with `--slack-bot-token` and `--slack-app-token`, or interactively to be asked for them.

The `install.env` a chat-less install writes records both toggles as `false` and both allowlists
empty, and an empty allowlist admits every user. `upgrade.sh` renders the allowlist from the file,
and `install.sh` does not change a key the file assigns, so set the allowlist in the file. It
refuses `--enable-google-chat` or `--enable-slack` over a file that records the key the other way
([`scripts/installer/README.md`](scripts/installer/README.md#the-install-configuration-installenv)).

### GitHub Enterprise Server

The agent can use a GitOps repository on a GitHub Enterprise Server instance: a GitHub instance at a host that you run, behind a certificate that a public CA or your own private CA signed. An install serves one GitHub host: github.com, or one GitHub Enterprise Server. `install.sh`, `upgrade.sh` and `uninstall.sh` install, upgrade and remove it: give the instance's hostname with `--gitops-host` and, for a private CA, the CA file with `--gitops-ca-file`. The GitHub App, the Cloud KMS key import and the token minter are the same as on github.com, at the instance. The Terraform + Helm method without `install.sh` is at the end of this section.

#### Before you start

- **The cluster's network.** The cluster's pods (the credential broker and the token minter) must reach the instance on TCP port 443 and resolve its hostname. A port other than 443 is not supported. The credential broker's shipped NetworkPolicy limits ingress only, so its egress is open, to private ranges too, and the token minter's NetworkPolicy allows TCP 443 to any address. The agent pod never connects to the instance. If you add a policy that limits egress in the agent's namespace, allow the broker and the minter to reach the instance on 443. An instance on a private network needs a route from the cluster's VPC, such as [Cloud VPN](https://cloud.google.com/network-connectivity/docs/vpn/concepts/overview) or [Cloud Interconnect](https://cloud.google.com/network-connectivity/docs/interconnect/concepts/overview), [firewall rules](https://cloud.google.com/firewall/docs/firewalls) that allow it, and, for a hostname in a private DNS zone, a [Cloud DNS forwarding zone](https://cloud.google.com/dns/docs/zones/forwarding-zones) in the cluster's VPC.
  - **A new cluster** (the default) is created in the project's `default` VPC network: the installer and the composition have no network or subnetwork setting. If the instance is reachable only from another VPC (the one your VPN or Interconnect attaches to, or a Shared VPC), create the cluster yourself in that VPC, for example with `gcloud container clusters create-auto CLUSTER --region=REGION --network=NETWORK --subnetwork=SUBNETWORK --project=PROJECT_ID`, and install onto it with `--gke-cluster-name=CLUSTER`, as for any existing cluster (see the [composition README](terraform/examples/full-install/README.md#prerequisites)).
    - **Shared VPC:** name the host project's network and subnetwork by their full paths, and set up the host-project IAM and the subnet's secondary ranges for Pods and Services as [GKE with Shared VPC](https://cloud.google.com/kubernetes-engine/docs/how-to/cluster-shared-vpc) describes.
    - **The return route:** traffic from the Pods to the instance leaves with the Pod addresses, so the network on the instance's side must route the cluster's Pod range (and node range) back over the VPN or Interconnect.
    - **Database encryption (CMEK):** on a cluster that `install.sh` adopts, it enables CMEK itself before the apply (see [cluster requirements](docs/site/src/content/docs/install/prerequisites.md#cluster-requirements)).
  - **The check.** On an existing cluster, run it before you install. On a new cluster, run it right after the install. It needs a cluster, and it reads the CA file from your machine:

    ```bash
    kubectl run ghes-dns-check -n default --rm -i --restart=Never --image=busybox:1.36 -- \
      nslookup ghe.example.com
    kubectl run ghes-https-check -n default --rm -i --restart=Never --image=curlimages/curl:8.10.1 \
      --command -- sh -c 'cat > /tmp/ca.crt && curl -sS --cacert /tmp/ca.crt -o /dev/null -w "%{http_code}\n" https://ghe.example.com/api/v3/meta' \
      < /path/to/ca.pem
    ```

    The first command prints the instance's address. The second prints `200`, or `401` on an instance in private mode, which asks for a credential even here; both mean that the cluster reaches the instance and trusts its certificate. A curl error (no route, a DNS failure, or a certificate error) means that the path is not ready: fix the route, the firewall rule or the DNS zone, and run the check again. Until it passes, the agent's calls to the instance fail. For an instance whose certificate a public CA signed, drop `--cacert /tmp/ca.crt` and the `< /path/to/ca.pem`.

- **The GitHub App, on the instance.** An App belongs to one GitHub host, so create it on the GitHub Enterprise Server, not on github.com, as an App that the organization owns (the organization's **Settings → Developer settings → GitHub Apps → New GitHub App** on the instance). Give it the repository permissions `Contents: Read & write`, `Pull requests: Read & write` and `Issues: Read & write`. It needs no webhook: clear "Active" under Webhook. Install it on the organization that owns the GitOps repository, and give the installation access to the GitOps repository, to each managed repository and to each repository that the agent reads as context ("All repositories", or "Only select repositories" with those repositories). The repository must be owned by an organization, and it must exist before the install: the installer does not create it. Record the App ID, and download the App's private key (a `.pem` file).
- **The CA file.** Only when a private CA signed the instance's certificate: a regular PEM file with the root CA, and also the intermediate CAs if the server does not send them. It holds certificates only, no private key. Do not use `/dev/stdin` or a process substitution for it.
- **The tools.** The tools of Method 0 (`install.sh` also checks for the GitHub CLI, `gh`, and installs it when it is missing, but does not use it for the instance), and `go` 1.21 or later for the key import (`install.sh` offers to install it). The Terraform + Helm method does not need `gh`.
- **The release.** Use a release whose `install.sh --help` describes `--gitops-host` for a GitHub Enterprise Server.

#### Install with `install.sh`

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
  --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --model-provider="gemini" \
  --permission-set="read-only" \
  --gitops-host="ghe.example.com" \
  --gitops-ca-file="$HOME/secure/internal-ca.pem" \
  --gitops-org="acme" \
  --gitops-repo="infra" \
  --github-app-id="12" \
  --github-pem-path="/path/to/app-private-key.pem"
```

Rules:

- `--gitops-host` is the instance's hostname: a lowercase DNS name with at least two labels, with no scheme, port or path. `--gitops-forge=github` is the default, so you can omit it, unless `install.env` records `GITOPS_FORGE=gitlab`. The installer refuses a host under a domain where GitHub runs its own services (`github.com`, `githubusercontent.com`, `githubassets.com`, `githubapp.com`, `github.io`, `github.dev`, `ghe.com`), and `gitlab.com`. `github.com` itself means github.com: it is the default and needs no flag.
- `--gitops-org` and `--gitops-repo` are the organization and the repository name on the instance, not a URL. A non-interactive install needs `--gitops-org`.
- `--github-app-id` and `--github-pem-path` are the App on the instance. The installer imports the key into Cloud KMS before the apply, as on github.com ([Token Minter Guide](docs/site/src/content/docs/deploy/token-minter.md)).
- Give `--gitops-ca-file` only when a private CA signed the instance's certificate. The installer refuses it without `--gitops-host`. It checks a regular file before the apply, and after the apply it stores it in the Secret `github-forge-ca` (key `ca.crt`) in the agent's namespace. The credential broker trusts the CA for the instance's host only, and reads it on each call. The token minter trusts the CA for all of its outbound calls, and reads it when it starts, so the installer restarts the minter after it writes the Secret.
- Interactively, `./install.sh` asks where the GitOps repository lives. Choose "GitHub Enterprise Server", and give the hostname and, when it asks, the CA file. An empty hostname returns to that menu, where **Nowhere yet** installs without a repository.
- The organization check asks the instance (`https://<host>/api/v3/users/<org>`), with the CA when the CA file is a regular file. It sends no credential. On an instance in private mode it gets `401`, and when the machine that runs `install.sh` cannot reach the instance it gets no answer; in both cases it says that it cannot verify the organization, and goes on. `SKIP_GITHUB_ORG_CHECK=true` in the environment skips the check.
- `install.env` records `GITOPS_FORGE=github`, `GITOPS_HOST` and `GITOPS_CA_SECRET` with the GitHub keys, so `upgrade.sh` and `uninstall.sh` render the same forge. The CA file's path is never recorded.
- `--dry-run` and `--generate-only` check the flags and a regular CA file, and do not create the Secret. On a first install, generate-only writes the forge keys into `install.env`. Over an existing `install.env` it does not change them, so set `GITOPS_FORGE=github`, `GITOPS_HOST` and, for a private CA, `GITOPS_CA_SECRET` there before `lifecycle.sh apply`; otherwise the next `upgrade.sh` renders github.com. After `lifecycle.sh apply` from a generate-only run, create the Secret and restart the minter yourself (the handoff prints these commands too):

  ```bash
  kubectl create secret generic github-forge-ca -n kubeagents-system --from-file=ca.crt=/path/to/ca.pem \
    --dry-run=client -o yaml | kubectl apply --server-side -f -
  kubectl rollout restart deployment/github-token-minter -n kubeagents-system
  ```

#### Check the install

```bash
# The minter mints on the instance.
kubectl get deployment github-token-minter -n kubeagents-system \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="SOURCE_SYSTEM_API_BASE_URL")].value}'
# The agent reads the instance's host.
kubectl get configmap platform-agent-gitops-state -n kubeagents-system -o jsonpath='{.data.github_host}'
```

The first command prints `https://ghe.example.com/api/v3`, and the second prints `ghe.example.com`.

Do not edit the PlatformAgent with `kubectl edit`: the chart owns it, and the next apply writes the values back. To register another repository on the instance by hand, add its full URL, `https://ghe.example.com/owner/name`, with `"type": "github"`, to `managed_repos` or `context_repos` in the `platform-agent-gitops-state` ConfigMap. A bare `owner/name` or a github.com URL there is skipped, by the agent and by the token minter. After you rotate the CA Secret, restart the minter with the `kubectl rollout restart` command above.

#### Upgrade, switch and teardown

- **Upgrade.** Run `upgrade.sh`, as in [Upgrading](#upgrading). It renders the forge from `install.env`.
- **Teardown.** Run `uninstall.sh`, as in [Teardown & Cleanup](#teardown--cleanup). On a cluster the install created, the Secret `github-forge-ca` goes with the cluster. On a cluster that stays, delete it with `kubectl delete secret github-forge-ca -n kubeagents-system`. The App on the instance and the KMS key ring and key stay (a key ring or key cannot be deleted).
- **Change the CA.** Run `install.sh` again with the new `--gitops-ca-file`. An applied run records the change in `install.env`, writes the Secret and restarts the minter.
- **Change the host.** A new host, github.com or another GitHub Enterprise Server, needs the App on that host and a new KMS key: see the next section.

##### Switch between github.com and a GitHub Enterprise Server

The App and its key belong to one GitHub host, so a switch needs the App on the new host, and a Cloud KMS key that holds the new App's private key. `install.sh` imports a key only into a key that has no `ENABLED` version yet, so give a new key name. When `install.env` records a GitHub App, `install.sh` refuses a change of host unless `--github-app-id` gives an App ID other than the recorded one (`--github-pem-path` alone keeps the recorded ID) and `--kms-key` (or `--kms-keyring`) names a key other than the recorded one:

```bash
./install.sh --gitops-host="ghe.example.com" --gitops-ca-file="$HOME/secure/internal-ca.pem" \
  --gitops-org="acme" --gitops-repo="infra" \
  --github-app-id="12" --github-pem-path="/path/to/ghes-app.pem" --kms-key="github-token-minter-key-ghes"
```

To switch back to github.com, use `--gitops-host=github.com` with the github.com App and its key (`--github-app-id`, `--github-pem-path` and another new `--kms-key`, or the key that already holds that App's private key). The applied run rewrites `GITOPS_FORGE`, `GITOPS_HOST`, `GITOPS_CA_SECRET`, `GITOPS_ORG`, `GITOPS_REPO`, `GITHUB_APP_ID`, `KMS_KEYRING`, `KMS_KEY` and `GITHUB_PEM_PATH` (the path that `--github-pem-path` gives; a move does not keep the old App's path, and a switch that gives no `--github-pem-path` removes the line; a `GITHUB_PEM_PATH` exported for the run counts as given when `install.env` records no path) in `install.env`, and a switch to github.com removes the first three. Apply the new `charts/kube-agents/crds/` first when you switch an install of an earlier release: the CRD of an earlier release refuses `caBundleRef` on a `github` forge (`install.sh` applies them on a re-run onto an existing cluster). From a release before 0.32.0, set `spec.mode` before the CRDs, as [Moving to the A2A stack](docs/site/src/content/docs/install/upgrade.md#moving-to-the-a2a-stack) says. The install then serves only the new host: repositories registered on the other host are skipped. With Terraform alone, you can instead import the new key into the existing key and set `githubMinter = { kms = { keyVersion = "N" } }` in `extra_helm_values` (see the next section).

After the switch, the `platform-agent-gitops-state` ConfigMap still lists the repositories of the old host: the operator adds the repositories that the new forge declares, and it removes no entry that the new declaration does not name. After a switch to an instance, the agent and the token minter skip the old github.com entries, and each `submit-suggestion` call prints a `Skipping managed_repos repository '<url>'` line for each of them. After a switch back to github.com, the token minter cannot read an entry on the instance: it prunes no policy while the entry is listed, and the PlatformAgent reports `Degraded` with the reason `MinterPruningHeld`. In both directions, read the two lists, and write them back without the GitHub entries of the old host:

```bash
kubectl get configmap platform-agent-gitops-state -n kubeagents-system \
  -o jsonpath='{.data.managed_repos}{"\n"}{.data.context_repos}{"\n"}'
kubectl patch configmap platform-agent-gitops-state -n kubeagents-system --type merge \
  -p '{"data":{"managed_repos":"[{\"type\":\"github\",\"url\":\"https://ghe.example.com/acme/infra\"}]","context_repos":"[]"}}'
```

Keep the GitOps repository first in `managed_repos`, and keep each context repository on the new host in `context_repos`. A `project_repos` list, on an install that has one, takes the same edit.

#### Terraform + Helm, without `install.sh`

The composition takes the instance through its own variables. In `terraform/examples/full-install/terraform.tfvars` (see [Step 3](#step-3-apply-the-composition)):

```hcl
gitops_host           = "ghe.example.com"
github_repo           = "acme/infra"   # owner/name on the instance, not a URL
github_ca_secret_name = "github-forge-ca" # omit when a public CA signed the certificate
enable_github_minter  = true
github_app_id         = "12"
```

The composition declares the github forge at `gitops_host` in `spec.integration.forges`, with the owner as its namespace and `caBundleRef` from `github_ca_secret_name`, and no `github` alias. The chart points the minter at `https://<host>/api/v3` and mounts the CA. In this order:

1. **Create the Cloud KMS key and import the App's private key.** The minter is not Ready until the key holds an `ENABLED` version, and the apply waits for every Deployment, so import the key before the apply. Use the composition's default names and the cluster's region (for a zonal cluster, the region that contains the zone). The labels name this install as the key's owner: `make tf-apply` adopts a key it doesn't hold only when they do. The import calls only Cloud KMS.

   ```bash
   gcloud services enable cloudkms.googleapis.com --project=PROJECT_ID
   gcloud kms keyrings create github-token-minter-keyring --location=REGION --project=PROJECT_ID
   gcloud kms keys create github-token-minter-key --keyring=github-token-minter-keyring --location=REGION \
     --purpose=asymmetric-signing --default-algorithm=rsa-sign-pkcs1-2048-sha256 \
     --import-only --skip-initial-version-creation --protection-level=software \
     --labels=kube-agents-cluster=CLUSTER_NAME,kube-agents-namespace=kubeagents-system --project=PROJECT_ID
   git clone --depth 1 --branch v2.7.1 https://github.com/abcxyz/github-token-minter.git ~/minty
   (cd ~/minty && go run ./cmd/minty tools import-pk -project-id=PROJECT_ID -location=REGION \
     -key-ring=github-token-minter-keyring -key=github-token-minter-key -private-key=@/path/to/app.pem)
   ```

   On a new key, the import makes key version `1`, which is the version the chart uses (`githubMinter.kms.keyVersion`, default `"1"`). **When the key already exists**, skip the two `create` commands: the import adds a new version. Read its number with `gcloud kms keys versions list --key=github-token-minter-key --keyring=github-token-minter-keyring --location=REGION --project=PROJECT_ID --filter=state=ENABLED --format='value(name)'` (the last path segment of the newest version is `N`), and set `extra_helm_values = { githubMinter = { kms = { keyVersion = "N" } } }`. Delete the `.pem` after the import.

2. **On an existing cluster** (`create_cluster = false`), create the CA Secret now, if a private CA signed the certificate, so that the first rollout reads it (create the namespace `kubeagents-system` first if it does not exist yet): `kubectl create secret generic github-forge-ca -n kubeagents-system --from-file=ca.crt=/path/to/ca.pem`.
3. **Apply** from `terraform/examples/full-install` with `KUBE_AGENTS_STATE_BUCKET=auto ./lifecycle.sh apply`. `lifecycle.sh` adopts a key ring and key that already exist; a bare `terraform apply` does not. On a new cluster, create the CA Secret after the apply, and restart the minter: `kubectl rollout restart deployment/github-token-minter -n kubeagents-system`.
4. **Check the install** as above. To upgrade, move the checkout to the new release, apply `charts/kube-agents/crds/`, and apply again. From a release before 0.32.0, set `spec.mode` before the CRDs, as [Moving to the A2A stack](docs/site/src/content/docs/install/upgrade.md#moving-to-the-a2a-stack) says. To remove it, run `KUBE_AGENTS_STATE_BUCKET=auto ./lifecycle.sh destroy`.

With Helm alone (no Terraform), put the forge in `platformAgent.integration.forges` and `repositories` in your values file (`provider: github`, `host`, `namespace`, and `caBundleRef`), with `githubMinter.enabled`, `githubMinter.org`, `githubMinter.repo` and `githubMinter.appId`, and provision the minter's Google Cloud resources with the [`github-minter`](terraform/modules/github-minter) module. [Path 3: Helm with no installer](docs/site/src/content/docs/deploy/token-minter.md#path-3-helm-with-no-installer) in the token minter guide lists each item in order. The manual kustomize path (`make deploy-github`, Method 2) does not set the minter's API URL or CA.

How the broker and the minter use the instance, and what is not supported (a port other than 443, a renamed repository, github.com and an instance in one install): see the [token minter guide](docs/site/src/content/docs/deploy/token-minter.md#github-enterprise-server) and the [PlatformAgent CRD reference](docs/site/src/content/docs/operator/platformagent-crd.md).

---

## The Shell Sandbox

Every command the model writes runs in `platform-agent-shell-0`, a pod of its own that holds no
credentials and is reached over SSH. It is not optional and there is nothing to turn on: the
operator refuses `shellSandbox.enabled: false` with `Degraded`/`ShellSandboxCannotBeDisabled`, and
the chart fails the render rather than installing something that would sit `Degraded`. The SSH
keypair it needs is minted for you by `install.sh`, by the Terraform composition, and by
`upgrade.sh` on an install that predates it, so there is no key ceremony; on Method 2 you mint it
yourself in [Step 2](#step-2-create-api-key--access-secrets).

The container runtime defaults to `gvisor` for the shell sandbox (`<agent>-shell`), `AgentProfile`
workers, and A2A session pods, putting a user-space kernel between model-authored code and the node
kernel. Autopilot ships the `gvisor` RuntimeClass natively with no pool to manage; on Standard
clusters `enable_gvisor_node_pool = true` provisions a GKE Sandbox node pool. To opt out and run on
the node's standard runtime, set `agent_runtime_class = ""` in `terraform.tfvars` (with
`enable_gvisor_node_pool = false`) or pass
`--set platformAgent.harness.experimental.shellSandbox.runtimeClassName=""` to Helm.

To enable it on a Standard cluster with bare Terraform ([Method 1](#method-1-the-install-engine--terraform--helm), Step 3):

```hcl
cluster_mode            = "standard" # omit both lines on Autopilot, which
enable_gvisor_node_pool = true       # defaults to gvisor natively
```

Or on an existing Helm release:

```bash
helm upgrade kube-agents ./charts/kube-agents \
  --namespace kubeagents-system --reset-then-reuse-values \
  --set platformAgent.harness.experimental.shellSandbox.runtimeClassName=gvisor \
  --wait --timeout 10m
```

Confirm it took: `kubectl get pod platform-agent-shell-0 -n kubeagents-system -o jsonpath='{.spec.runtimeClassName}'`.

On an install that came from `install.sh`, set `ENABLE_GVISOR=true` (or `false` to opt out) in
`install.env` instead. A first install writes it as true; a file without the key is read from the
live install (the Terraform state, then the node pools), and a re-run with `--enable-gvisor=true`
does not record it. The next `upgrade.sh` or `install.sh` run regenerates `terraform.tfvars` from
`install.env` and writes `agent_runtime_class = "gvisor"` from that key (rendered onto
`platformAgent.harness.experimental.shellSandbox.runtimeClassName`), plus the sandbox node pool on
Standard, so a value set only on the Helm release or only in `terraform.tfvars` is reverted.

Installing the chart directly with `helm install` gives you a sandbox the agent cannot log into: the
chart cannot generate an `authorized_keys`-form public key, so `platform-agent-shell-authorized-keys`
renders empty. Supply the keypair yourself in `platformAgent.credentials.data`
(`SANDBOX_SSH_PRIVATE_KEY`, `SANDBOX_SSH_PUBLIC_KEY`) or use Method 1.

---

## Method 2: Manual Kubernetes Cluster Deployment

If you are installing into an existing Kubernetes or GKE cluster without using the automated GCP provisioning pipeline, follow these steps.

### Step 1: Install cert-manager

The Kubernetes Operator requires `cert-manager` (version `1.13.0+`) to generate and rotate admission webhook TLS certificates.

> Only needed on this manual path. [Method 1](#method-1-the-install-engine--terraform--helm) installs `cert-manager` for you.

- **Standard Kubernetes / GKE Standard Cluster (via Helm)**:

  ```bash
  helm repo add jetstack https://charts.jetstack.io
  helm repo update
  helm install cert-manager jetstack/cert-manager --version v1.21.4 \
    --namespace cert-manager \
    --create-namespace \
    --set crds.enabled=true
  ```

  `crds.enabled` is the key in chart 1.15 and later. If you pin a chart below 1.15, set `installCRDs=true` instead: those charts ignore `crds.enabled` and install no CRDs.

- **GKE Autopilot Cluster (Leader Election Workaround)**:
  GKE Autopilot restricts coordination Leases in `kube-system`. Move the leader-election Leases to the `cert-manager` namespace during install:
  ```bash
  helm repo add jetstack https://charts.jetstack.io
  helm repo update
  helm install cert-manager jetstack/cert-manager --version v1.21.4 \
    --namespace cert-manager \
    --create-namespace \
    --set crds.enabled=true \
    --set global.leaderElection.namespace=cert-manager
  ```

### Step 2: Create API Key & Access Secrets

Create the `kubeagents-system` namespace and add your model provider credentials:

```bash
kubectl create namespace kubeagents-system --dry-run=client -o yaml | kubectl apply -f -

KEY_DIR="$(mktemp -d)"
ssh-keygen -q -t ed25519 -N '' -C kube-agents-shell-sandbox -f "$KEY_DIR/id_ed25519"

kubectl create secret generic platform-agent-secrets \
  --namespace kubeagents-system \
  --from-literal=GEMINI_API_KEY="your-gemini-api-key" \
  --from-literal=API_SERVER_KEY="$(openssl rand -hex 32)" \
  --from-literal=ANTHROPIC_API_KEY="your-anthropic-api-key" \
  --from-literal=OPENAI_API_KEY="your-openai-api-key" \
  --from-literal=SESSION_KV_API_KEY="$(openssl rand -hex 32)" \
  --from-literal=SESSION_KV_SALT="$(openssl rand -hex 32)" \
  --from-file=SANDBOX_SSH_PRIVATE_KEY="$KEY_DIR/id_ed25519" \
  --from-file=SANDBOX_SSH_PUBLIC_KEY="$KEY_DIR/id_ed25519.pub" &&
  kubectl create secret generic platform-agent-shell-authorized-keys \
    --namespace kubeagents-system \
    --from-file=authorized_keys="$KEY_DIR/id_ed25519.pub" --dry-run=client -o yaml | kubectl apply -f -

rm -rf "$KEY_DIR"
```

The SSH pair is how the agent reaches [the shell sandbox](#the-shell-sandbox); `--from-file`
reads the private key whole, so its newlines need no quoting. The public half goes into a second
Secret because the sandbox mounts its `authorized_keys` from there and must not mount
`platform-agent-secrets`, which holds every model API key. The Helm chart renders
`platform-agent-shell-authorized-keys` from the pair; nothing on this path does, so create it here.
The name derives from the `PlatformAgent`'s `metadata.name`, which Step 6 sets to `platform-agent`.
The two creates are chained so an `AlreadyExists` on `platform-agent-secrets` stops the block before
the authorized-keys Secret is written; that error means the install predates this step, and the
upgrade note further down this section is the path for it, not a re-run. The authorized-keys create
goes through `kubectl apply`, so a re-run after deleting `platform-agent-secrets` leaves
`authorized_keys` matching the pair just minted rather than an earlier one.

The Session KV values are generated, not chosen: `SESSION_KV_API_KEY` is the bearer token
for the pod-local Session KV server, and `SESSION_KV_SALT` is the HMAC salt that
pseudonymises chat identities before they are written to disk, and, when the
chart's `litellm.redaction` is on, also keys the `[ip:…]` and `[<rule>:…]`
pseudonyms the gateway substitutes into provider requests. Keep the salt:
rotating it re-anonymises every user, severing their past sessions from their
future ones, and gives every pseudonymised identifier a new token the model
cannot correlate with the old one.

Both are optional in the sense that the pod still starts without them, but
`SESSION_KV_API_KEY` is not optional in practice: the in-pod `k8s-event-watcher`
authenticates with it, treats an empty value as fatal, and exits on every start
— so **no cluster events are watched at all**, in a container that stays Ready
and a CR whose `.status` says nothing. The Session KV server also answers `503`
to every request (losing chat-thread resolution and incident lookup), and
identity pseudonyms stop being stable across pod restarts. If you are upgrading
an installation that predates these keys, `upgrade.sh` adds them to the existing
Secret on a Helm or Terraform install before it rolls the agent; on this path,
add them by hand:

```bash
kubectl patch secret platform-agent-secrets -n kubeagents-system --type=merge \
  -p "{\"stringData\":{\"SESSION_KV_API_KEY\":\"$(openssl rand -hex 32)\",\"SESSION_KV_SALT\":\"$(openssl rand -hex 32)\"}}"
kubectl rollout restart deployment/platform-agent-gateway -n kubeagents-system
```

The restart buys promptness, not correctness: the operator notices the changed
Secret within fifteen minutes and rolls the gateway itself. See
[Rotating a Secret rolls the pod](docs/site/src/content/docs/operator/platformagent-crd.md#rotating-a-secret-rolls-the-pod).

A Method 2 install made before Step 2 minted the shell sandbox keypair (any install whose
`platform-agent-secrets` has no `SANDBOX_SSH_PUBLIC_KEY`) lacks it, and `upgrade.sh` does not run
on this path. The symptom is `<name>-shell-0` stuck in `ContainerCreating` with a `FailedMount` on
`<name>-shell-authorized-keys`, where `<name>` is the PlatformAgent's `metadata.name`
(`platformagent` if you applied the sample unmodified, `platform-agent` if you followed the current
Step 6), and the `PlatformAgent` `Degraded` with reason `ShellSandboxKeysMissing`. This block
generates the pair and adds both Secrets only when either half is absent; a complete pair already
present is left alone, because replacing a key the sandbox trusts locks the agent out of its shell.

```bash
AGENT_NAME="$(kubectl get platformagents -n kubeagents-system -o jsonpath='{.items[0].metadata.name}')"
if [ -z "$AGENT_NAME" ]; then
  echo "no PlatformAgent found in kubeagents-system" >&2
elif [ -z "$(kubectl get secret platform-agent-secrets -n kubeagents-system -o jsonpath='{.data.SANDBOX_SSH_PRIVATE_KEY}')" ] ||
  [ -z "$(kubectl get secret platform-agent-secrets -n kubeagents-system -o jsonpath='{.data.SANDBOX_SSH_PUBLIC_KEY}')" ]; then
  KEY_DIR="$(mktemp -d)"
  ssh-keygen -q -t ed25519 -N '' -C kube-agents-shell-sandbox -f "$KEY_DIR/id_ed25519" &&
    kubectl patch secret platform-agent-secrets -n kubeagents-system --type=merge \
      -p "{\"data\":{\"SANDBOX_SSH_PRIVATE_KEY\":\"$(base64 < "$KEY_DIR/id_ed25519" | tr -d '\n')\",\"SANDBOX_SSH_PUBLIC_KEY\":\"$(base64 < "$KEY_DIR/id_ed25519.pub" | tr -d '\n')\"}}" &&
    kubectl create secret generic "${AGENT_NAME}-shell-authorized-keys" \
      --namespace kubeagents-system \
      --from-file=authorized_keys="$KEY_DIR/id_ed25519.pub" --dry-run=client -o yaml | kubectl apply -f -
  rm -rf "$KEY_DIR"
fi
```

This patches `data` with base64 rather than `stringData` with the raw key because the private key
has newlines and the patch is interpolated into JSON; `tr -d '\n'` because macOS `base64` has no
`-w0`. The steps are chained so a failed patch does not go on to create the authorized-keys Secret,
which would clear `ShellSandboxKeysMissing` while the gateway still has no private key. If
`platform-agent-secrets` holds the pair but `<name>-shell-authorized-keys` is missing, or both
halves are present yet the agent's commands fail with `Permission denied (publickey)` (the
authorized-keys Secret kept a public key from an earlier pair, which the operator's existence check
cannot see), this creates or replaces it from the stored public half and runs nothing on an empty
value; then restart as below:

```bash
AGENT_NAME="$(kubectl get platformagents -n kubeagents-system -o jsonpath='{.items[0].metadata.name}')" && [ -n "$AGENT_NAME" ] &&
  SANDBOX_PUB="$(kubectl get secret platform-agent-secrets -n kubeagents-system -o jsonpath='{.data.SANDBOX_SSH_PUBLIC_KEY}' | base64 --decode)" && [ -n "$SANDBOX_PUB" ] &&
  printf '%s\n' "$SANDBOX_PUB" | kubectl create secret generic "${AGENT_NAME}-shell-authorized-keys" -n kubeagents-system --from-file=authorized_keys=/dev/stdin --dry-run=client -o yaml | kubectl apply -f -
```

Then restart the gateway and the shell StatefulSet. For this key the restart is required, not a
convenience: the operator does not roll the gateway for a mounted Secret, and the `sandbox-ssh-key`
init container copies the private key out of it only at pod start. A shell pod still in
`ContainerCreating` needs no restart: the kubelet mounts the new Secret on its next retry and the
pod starts. The StatefulSet restart is for a sandbox that was already running, which otherwise
keeps the `authorized_keys` it installed at start.

```bash
AGENT_NAME="$(kubectl get platformagents -n kubeagents-system -o jsonpath='{.items[0].metadata.name}')" && [ -n "$AGENT_NAME" ] &&
  kubectl rollout restart deployment/"${AGENT_NAME}-gateway" statefulset/"${AGENT_NAME}-shell" -n kubeagents-system
```

Vertex AI needs no entry here: `MODEL_PROVIDER=vertex_ai` authenticates with Workload Identity
(see [Inference gateway](docs/site/src/content/docs/concepts/inference-gateway.md#vertex-ai-and-model-garden)).

### Step 3: Build & Push the Operator Image

Set your registry destination and build the container image:

```bash
cd k8s-operator

# An immutable tag: `make deploy` refuses a floating tag such as `latest`, because it
# lets a pod reschedule upgrade the controller past the RBAC applied with it.
# Set ALLOW_MUTABLE_IMG=1 only for a cluster you will discard.
export IMG=us-central1-docker.pkg.dev/<YOUR_PROJECT>/<YOUR_REPO>/kube-agents-operator:$(git rev-parse HEAD)

make docker-build IMG=$IMG
make docker-push IMG=$IMG
```

### Step 4: Deploy the Operator & CRDs

Install the Custom Resource Definitions (CRDs) and deploy the controller manager deployment.
`make deploy` applies `config/default` and then `config/profiles`, which creates the profile
namespace (`kubeagents-system-profiles`, where profile workers run) with the
operator's namespaced Role and its RoleBinding in it; `make undeploy` deletes that namespace too:

```bash
make install
make deploy IMG=$IMG
```

Then apply the admission policies. `make deploy` does **not** include them — they are
deliberately outside the kustomize overlay, because its `namePrefix` would rewrite each policy's
name without rewriting the `spec.policyName` its binding refers to, leaving the bindings pointing
at nothing and the policies silently inert:

```bash
# Kubernetes 1.30+ only (ValidatingAdmissionPolicy v1). Skip on older clusters -- unlike
# the chart, which checks the version itself, this apply will fail there.
kubectl apply -f config/admission/agent-rbac-policy.yaml
kubectl apply -f config/admission/a2a-gateway-pod-policy.yaml
kubectl apply -f config/admission/a2a-dispatcher-job-policy.yaml
kubectl apply -f config/admission/agentschedule-builtin-policy.yaml
kubectl apply -f config/admission/agentschedule-creator-policy.yaml
kubectl apply -f config/admission/agentschedule-provenance-policy.yaml
kubectl apply -f config/admission/operator-rbac-policy.yaml
# Setting, changing or removing a Tier's spec.permissions, or deleting a Tier that has them,
# needs escalate on clusterroles.
kubectl apply -f config/admission/tier-permissions-policy.yaml
# Holds setBy of each new or changed entry of spec.schedules.unattendedWrites to the requester's
# user name.
# Without it the operator uses no entry of that list. Set an entry after the PlatformAgent has
# status.unattendedWrites.settled: the operator does not use an entry that is set before.
kubectl apply -f config/admission/unattended-writes-policy.yaml
# Lets only the operator add, change or remove status.unattendedWrites, its record of that list.
kubectl apply -f config/admission/unattended-writes-record-policy.yaml
# Names no principal as shipped, so it refuses each create and each change of a TeamBinding.
# First put the user names that may write one into the `principals` variable, as a CEL list in
# the quoted YAML value: expression: "['ana@example.com']". A later apply of the unchanged file
# puts the empty list back.
kubectl apply -f config/admission/teambinding-policy.yaml
```

The operator admits no user `AgentSchedule` until the creator policy is in place and its Deployment sets `A2A_AGENTSCHEDULE_CREATOR_POLICY=true`. On this path nothing sets that variable: add it to the operator Deployment yourself, or every user schedule reads `Accepted=False` (`CreatorPolicyMissing`). The chart sets it for you.

[Method 1](#method-1-the-install-engine--terraform--helm) gets these from the chart and needs no
such step. On a manual Method 2 upgrade (or a shared cluster with multiple installs), re-apply
`config/admission/a2a-gateway-pod-policy.yaml` **before** rolling the operator or setting
`shellSandbox.runtimeClassName: gvisor` so the cluster-singleton policy admits gVisor A2A session
pods. Re-apply `config/admission/operator-rbac-policy.yaml` too, which holds the operator's own RBAC
writes to the objects it renders. Skipping it here leaves agent RBAC without its admission backstop, and leaves the
pods the A2A gateway creates free to run as any ServiceAccount in the
namespace. The operator on this path does not get the chart's `A2A_GATEWAY_POD_POLICY` signal, so
an operator feature that needs the second policy stays off. Likewise `A2A_DISPATCHER_JOB_POLICY`:
without it the operator runs no dispatcher Job mode, and unattended profile tasks have no worker
and are refused at admission (`no-worker`), as are confirmed changes (`change-needs-job`); set it on the operator only once the third policy is applied. With it set, with the dispatcher running (the default; `A2A_PROFILE_DISPATCHER=false` switches it off), the `PlatformAgent`'s `DispatcherJobMode` condition says whether Job mode is on, and why not. Read each file's header for what the
policies do and do not enforce — notably, the agent-RBAC policies cannot check the rules of a role
that a binding merely _references_.

If the agent images are mirrored into a private registry, tell the operator where to find them.
These two are the images it resolves at reconcile time rather than reading from a manifest — the
agent image for a `PlatformAgent` that omits `spec.deployment.image`, and the logging sidecar it
injects into every agent pod — so nothing else sets them:

```bash
kubectl set env deployment/kubeagents-controller-manager -n kubeagents-system \
  PLATFORM_AGENT_IMAGE=registry.example.com/kube-agents/platform-agent:latest \
  FLUENT_BIT_IMAGE=registry.example.com/kube-agents/fluent-bit:5.2.2
```

The Helm chart does this for you when a registry prefix
is in effect; the commands above are for a hand-rolled `make deploy`. The credential-proxy
sidecar needs no variable — the operator derives it from the agent image. See the
[Docker images guide](docs/site/src/content/docs/deploy/docker-images.md) for all override env
vars and their precedence.

Verify controller readiness:

```bash
kubectl rollout status deployment -n kubeagents-system
```

### Step 5: Deploy Integrations (LiteLLM & GitHub)

To optionally deploy the LiteLLM Gateway or GitHub Token Minter:

A GitOps repository on GitLab needs no minter: skip `make deploy-github`. Put the GitLab access
token in a Secret in `kubeagents-system` under the key `token`. Then declare the forge in the
PlatformAgent CR in Step 6. Add these fields to the sample's `spec.integration` before you apply it:

```yaml
spec:
  integration:
    forges:
      - name: gitlab # required; repositories refer to the forge by this name
        provider: gitlab
        host: gitlab.example.com # omit for gitlab.com
        credentialsRef:
          name: gitlab-forge-token # the Secret with the key `token`
        # For an instance behind a private CA only: the Secret with the key `ca.crt`.
        caBundleRef:
          name: gitlab-forge-ca
    repositories:
      - forge: gitlab # required: the forge's name
        repository: platform/infra/gitops # required: the project's full path
        role: gitops
```

The
[PlatformAgent CRD reference](docs/site/src/content/docs/operator/platformagent-crd.md#specintegration)
describes the fields, and [GitLab as the GitOps forge](docs/site/src/content/docs/install/gitlab.md)
describes the token. A Bitbucket forge is declared the same way, with `provider: bitbucket` or
`provider: bitbucket-datacenter`: see the chart example in
[Bitbucket as the GitOps forge](docs/site/src/content/docs/install/bitbucket.md#the-chart).

`make deploy-github` renders the minter's Kubernetes half and imports nothing, so on this path the GitHub App and the Cloud KMS asymmetric signing key — the latter already holding the imported private key — must exist beforehand (see the [upstream guide](https://github.com/abcxyz/github-token-minter#readme) and [Token minter guide](docs/site/src/content/docs/deploy/token-minter.md)). `install.sh --github-pem-path` performs that import for you; this path has no equivalent.

`GITHUB_ORG` must be a GitHub **organization**. The Token Minter looks App installations up at `/orgs/{org}/installation`, which does not exist for personal accounts, so a user-owned GitOps repo deploys cleanly and then fails every token request with a 404. This manual path skips the installer's preflight check — see [`k8s-operator/config/integrations/github/README.md`](k8s-operator/config/integrations/github/README.md).

`GITHUB_ORG`/`GITHUB_REPO` here, not the `GITOPS_ORG`/`GITOPS_REPO` the installer takes: this is the hand-driven `make deploy-github` path, whose envsubst allowlist in `k8s-operator/Makefile` passes the `GITHUB_*` names. The rename is scoped to the installer's own inputs.

```bash
# Deploy LiteLLM Gateway
export MODEL_PROVIDER=gemini
export MODEL_DEFAULT_NAME=gemini-3.8-flash
# For MODEL_PROVIDER=vertex_ai also export PROJECT_ID, LITELLM_KSA_NAME,
# LITELLM_GSA_NAME, VERTEX_PROJECT_ID, and VERTEX_LOCATION — the vertex overlay
# renders the gateway's Workload Identity ServiceAccount from them.
# MODEL_PROVIDER=openai_compatible, sap and the gateway's credentials Secret
# are not available here; install through install.sh, the Terraform example
# or the Helm chart for them.
make deploy-litellm

# Deploy GitHub Integration (requires pre-provisioned Cloud KMS key and pre-created credentials secret)
kubectl create secret generic github-app-credentials \
  --namespace kubeagents-system \
  --from-literal=app-id="your-github-app-id"

export PROJECT_ID="your-gcp-project-id"
export REGION="your-gcp-region"
export CLUSTER_NAME="your-gke-cluster-name"
export KMS_LOCATION="your-kms-region" # a region; Cloud KMS has no zonal locations
export KMS_KEYRING="your-kms-keyring"
export KMS_KEY="your-kms-key"
export KMS_KEY_VERSION="your-kms-key-version"
export GITHUB_ORG="your-github-org"
export GITHUB_REPO="your-github-repo"
export GITHUB_MINTER_KSA_NAME="kubeagents-github-minter"
export GITHUB_MINTER_GSA_NAME="kubeagents-github-minter-gsa"
export PLATFORM_AGENT_GSA_NAME="kubeagents-platform-gsa"
# The minter image of the release you install; the target refuses a floating tag.
export GITHUB_MINTER_IMAGE="ghcr.io/gke-labs/kube-agents/github-token-minter:<RELEASE_VERSION>"
make deploy-github
```

This minter is not part of an `install.sh` install. To move this cluster to `install.sh` later,
remove the minter first: run `make -C k8s-operator undeploy-github` with the same variables
exported, and delete the `github-app-credentials` Secret. On a first `install.sh` run there is no
`kube-agents` release yet, so the installer cannot tell this minter from its own: the run refuses
while the minter runs, or, with `GITHUB_APP_ID` set, the apply fails on the minter's objects
([When an upgrade is refused](docs/site/src/content/docs/install/upgrade.md#when-an-upgrade-is-refused)).

### Step 6: Apply Custom Resources

Submit a sample `PlatformAgent` Custom Resource to activate cluster governance (run inside `k8s-operator/`).
The `sed` renames the CR from `platformagent` to `platform-agent`, because the operator derives
`platform-agent-gateway`, `platform-agent-shell-0` and `platform-agent-shell-authorized-keys` from
the CR name and those are the names this guide uses, and drops the sample's
`spec.harness.hermes.apiServerSecretRef`, which names a Secret that does not exist. With the field
absent the operator uses `platform-agent-secrets` / `API_SERVER_KEY` as an optional reference, so
the gateway starts even before that entry exists. This step is for a first install. On an existing
install keep the CR you have: the webhook admits one per cluster ("only one PlatformAgent is
allowed per cluster"), so re-applying under a new name is refused, and the upgrade note in Step 2
derives its names from whichever CR exists. The webhook also admits the CR in the operator's
namespace only (`kubeagents-system` here), where the operator's write Role is bound.

```bash
sed -e 's/^  name: platformagent$/  name: platform-agent/' \
    -e '/^      apiServerSecretRef:$/,/^        key: "api-key"$/d' \
    examples/platformagent.yaml | kubectl apply -f -
kubectl get platformagents -A
```

---

## Method 3: Local Development & Fast Iteration

### kind

`hack/kind-up.sh` builds the images from the checkout, creates a kind cluster, installs the chart
with LiteLLM routed to the Gemini API (`GEMINI_API_KEY`), and prints the command that runs a bench
case against it. It sets `harness.location: kind` on the `PlatformAgent`, which the operator reads
as "no GKE cluster": the credential proxy uses the cluster it runs in and no `GKE_*` variables are
set. Most of the evals depend on GKE or GCP and cannot run there. `--delete` removes the cluster.

### The operator against a cluster you already have

For fast iteration on the operator itself, against a GKE cluster or the kind cluster above:

1. **Set your active Kubernetes context**:
   ```bash
   kubectl config current-context
   ```
2. **Install CRDs**:
   ```bash
   cd k8s-operator
   make install
   ```
3. **Run the controller locally with webhooks disabled**:
   ```bash
   ENABLE_WEBHOOKS=false make run
   ```
4. **Fast Remote Rebuild & Update**:
   To rebuild and push an updated container image and trigger immediate deployment rollout in GKE:
   ```bash
   make dev-rebuild-agent ARGS="platform"
   ```

## What to Expect After Installation

The commands below use the names this guide uses: namespace `kubeagents-system` and the
`PlatformAgent` named `platform-agent`.

### Within minutes: the components are running

```bash
kubectl wait platformagent/platform-agent -n kubeagents-system --for=condition=Ready --timeout=25m
kubectl get pods -n kubeagents-system
```

`Ready` means the gateway, the shell sandbox and the credential broker are all up. A first boot can
take over fifteen minutes. The site's quickstart
[Verify step](docs/site/src/content/docs/install/quickstart-gke.mdx) says what each pod is,
which startup errors to ignore, and how to check that Slack connected. `Ready` also waits for
the NATS bus, the auth callout, the bus provisioning Job's first run and, with a chat backend,
the A2A gateway; run the quickstart's "Verify the A2A stack" checks as well, for those, the
verifier and console it does not wait on, the conditions, and the Slack check that applies on
the gateway. If a pod stays unready, see
[Troubleshooting & Common FAQ](#troubleshooting--common-faq). Once `Ready` holds, check the install by
talking to it: the site's [First prompts](docs/site/src/content/docs/install/first-prompts.md) page
gives the first message to send and what a healthy answer looks like.

### After the first chat message: the inventory report

The first-run inventory scan starts by itself: the Platform Agent audits the GKE clusters in scope
and ranks the findings. The ranked report is posted once, into the thread of the first message
someone sends the bot in Google Chat or Slack
([Step 5](#step-5-enable-google-chat--slack-integrations-manual-required-steps)), after the report
is ready. A `kubectl exec` session ([Step 6](#step-6-talk-to-the-agent-with-no-chat-platform)) does
not receive it; with no chat platform enabled, read it from the sandbox once it is written, within
a day: when nobody has written to the agent in chat a day after the sweep, the report is filed as an
issue labelled `agent:onboarding` instead, in the GitOps repository when it is on GitHub or else in
the install's one managed GitHub repository (a week after the sweep, a report that could not be
filed is retired in favour of the scheduled audits), as
[the onboarding design](docs/designs/oobe.md#3-onboarding-before-the-fold-for-reference) describes. After
a delivery run the file is renamed `INVENTORY.delivered.md`.

```bash
kubectl exec platform-agent-shell-0 -n kubeagents-system -c shell -- cat /opt/data/INVENTORY.md
```

Or ask the agent — in the [no-chat-platform session](#step-6-talk-to-the-agent-with-no-chat-platform), or in chat once a platform is on: `what did onboarding
find?` reads the same report back through the Platform Agent, `show me the full inventory` reads
the sweep's complete findings, and `was the first-run report delivered?` says where it went.

To see how far onboarding has got:

```bash
kubectl exec deploy/platform-agent-gateway -n kubeagents-system -c platform-agent -- \
  ls /opt/data/.bootstrap_scan_filed /opt/data/.bootstrap_completed
```

`.bootstrap_scan_filed` means the scan's task has been filed. `.bootstrap_completed` means a
delivery run has claimed the report; it is written before the chat post, so it does not prove the
post arrived, and the report is not sent again. A claim can be released and tried
again later, five attempts in all (the plugin README's Rule 5 says when);
`/opt/data/.bootstrap_conversation_attempts.json` says why the report has not gone yet. `ls` reports the one that does not exist yet.
The site's [first-run onboarding](docs/site/src/content/docs/concepts/chatops.md#first-run-onboarding)
section describes each stage.

### Each morning: the scheduled audits

The Platform Agent runs its fleet audits on a cron schedule in UTC, some daily, some on
Mondays, and the upgrade retrospective on Sunday evening. On a new install, four of them (security, reliability, cost
and capacity) also run once as soon as the first inventory scan finishes, or at a fallback of 90 minutes or more
after it started if it has not, so their first results do not wait for the schedule; the upgrade
retrospective runs once after them. To list every job with its next and last run:

```bash
kubectl exec deploy/platform-agent-gateway -n kubeagents-system -c platform-agent -- \
  env HERMES_HOME=/opt/data/profiles/platform hermes cron list
```

Each audit's report is a ledger issue in the GitOps repository, and its fixes are pull requests
there, so those two need a GitOps repository, on GitHub or on GitLab. On Bitbucket, which has no
issue tracker, the ledger stays in the report store and the fixes are pull requests. With no GitOps repository
registered, the audits still run: each keeps its findings in the report store on the agent's
volume, and a run that changed something posts a summary to chat that says no GitOps repository is connected.
A run whose repository the broker cannot reach, or a run on an install with several managed
repositories and none with `role: gitops`, does the same, but it posts its summary on every run,
with the reason and the fix. See
[Which repository gets the ledger](docs/site/src/content/docs/concepts/declarative-workflow.md#which-repository-gets-the-ledger).
With a repository, a
run that changed something since the last one posts a one-line summary linking the issue to
the home channel of each enabled chat platform (wherever `/sethome` last ran; otherwise the chat
the install's first chat message came from; otherwise `SLACK_HOME_CHANNEL` or
`GOOGLE_CHAT_HOME_CHANNEL` from the install), and an audit can open remediation pull requests in the
repository.
[Autonomous watchdogs](docs/site/src/content/docs/concepts/autonomous-watchdogs.md) covers the
schedule and delivery, and
[the declarative workflow](docs/site/src/content/docs/concepts/declarative-workflow.md) the ledger
issue and the pull requests.

## Upgrading

To move a configured `kube-agents` installation to a newer release, run the `upgrade.sh` published
for that release. An install whose GitHub forge is a GitHub Enterprise Server uses it too: it
renders the forge from `install.env`. `upgrade.sh` carries its own version, so the run names no image tag, and it reuses the
install checkout — and the `install.env` in it — that `install.sh` left in `$HOME/kube-agents`:

```bash
curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/upgrade.sh | bash -s -- \
  --non-interactive \
  --gcp-project-id="<PROJECT_ID>" \
  --gke-cluster-name="<CLUSTER_NAME>" \
  --gcp-region="<REGION>"
```

From a checkout, run `./upgrade.sh` with the same flags. An unpacked release bundle carries sources
and no configuration, so copy the install's `install.env` into it first, or point
`KUBE_AGENTS_INSTALL_ENV` at one. `--image-tag` overrides the version the script carries and exists
for development and CI/CD testing; `--plan` reports what a full upgrade would change without
changing anything. The upgrade modes, the previews, and the refusals are in
[the Upgrade page](docs/site/src/content/docs/install/upgrade.md).

## Teardown & Cleanup

To safely remove provisioned resources:

### Automated Uninstallation

To remove the resources created for one configured `kube-agents` installation:

```bash
./uninstall.sh --non-interactive \
  --gcp-project-id="<PROJECT_ID>" \
  --gke-cluster-name="<CLUSTER_NAME>" \
  --gcp-region="<REGION>"
```

### Automated Cloud Teardown

`uninstall.sh` above delegates to `lifecycle.sh destroy`, which is also usable directly from a
checkout:

```bash
cd terraform/examples/full-install
KUBE_AGENTS_STATE_BUCKET=auto ./lifecycle.sh destroy
```

`destroy` handles the asymmetries a bare `terraform destroy` trips over: it deletes the
PlatformAgent CR up front (force-clearing a wedged finalizer), uninstalls the Helm releases with the
`helm` CLI on a cluster the install did not create, purges the backups a BackupPlan
still owns, clears the cluster's deletion protection, and forgets the undeletable Cloud KMS
resources from state so their key versions are never scheduled for destruction — the next
`lifecycle.sh apply` adopts them back automatically.

With **no Terraform state** (none in the GCS bucket, none locally), `uninstall.sh` says so and
stops with exit **3**, touching nothing. Either nothing is installed against those coordinates,
or the install was made by a release that predates this engine — re-run it with
`--source-ref=<that release>` so the matching teardown runs.

### Manual Local Uninstall

To uninstall the operator controller and CRDs manually, delete the `PlatformAgent` first and wait, so the operator is still running to clear its finalizer:

```bash
kubectl delete platformagent platform-agent -n kubeagents-system --wait --timeout=180s
cd k8s-operator
make undeploy
make uninstall
```

---

## Troubleshooting & Common FAQ

### 1. Workload Identity Authorization Errors (`403 Permission Denied`)

- Ensure the GKE Kubernetes Service Account (`kubeagents-system/kubeagents-platform-agent` by default) is correctly annotated with the GCP Service Account email (`iam.gke.io/gcp-service-account`).
- Verify IAM bindings using:
  ```bash
  gcloud iam service-accounts get-iam-policy <GSA_EMAIL>
  ```

### 2. Admission Webhook Errors (`x509: certificate signed by unknown authority`)

- Confirm `cert-manager` pods are running in the `cert-manager` namespace:
  ```bash
  kubectl get pods -n cert-manager
  ```
- If running the controller locally via `make run`, ensure `ENABLE_WEBHOOKS=false` is explicitly set to bypass webhooks.

### 3. GKE Autopilot Pod Pending on Lease Resources

- Check if your deployment is stuck waiting for leader election Leases in `kube-system`. GKE Autopilot denies Lease writes there. Move the Leases to the controller's own namespace (for cert-manager, `--set global.leaderElection.namespace=cert-manager`, as in [Step 1](#step-1-install-cert-manager)). If a controller cannot move them, disable leader election with `--leader-elect=false`.

### 4. Agent Pod Crashlooping, or CLIs Reporting `credential proxy unavailable`

- `gcloud` in the shell sandbox is a wrapper around the credential proxy, which runs in a Pod of its own, so a failed proxy looks like broken tooling rather than a failed container (`kubectl` there does not use it: it goes to the `platform-agent-kube-proxy` Deployment). Read the proxy's log first:
  ```bash
  kubectl logs -n kubeagents-system deploy/platform-agent-credential-proxy
  ```
- For the symptoms, what they mean, and how to check the Pod's identity from outside the sandbox, see the [credential isolation troubleshooting section](docs/site/src/content/docs/reference/credential-isolation.md#troubleshooting).

### 5. Slack Bot Doesn't Answer

When a Slack bot connects or is online in your workspace but never replies to messages, DMs, or mentions, verify each of the following:

- **Socket Mode, Scopes, and Events:** Ensure Socket Mode is enabled in your Slack App console (**Settings → Socket Mode**) and the app-level token (`SLACK_APP_TOKEN`, prefixed with `xapp-`) carries `connections:write`. Bot tokens (`SLACK_BOT_TOKEN`, prefixed with `xoxb-`) must hold every required scope, and the `message.*` Event Subscriptions (`message.im`, `message.channels`, `message.groups`, `message.mpim`) must be enabled. The gateway finds a mention in the message text, so the `app_mention` event is not needed.
  - The `*:history` scopes (`im:history`, `channels:history`, `groups:history`, `mpim:history`) are the most common cause of silent failures: without them, Socket Mode connects successfully, but Slack never forwards message contents to the bot.
  - `files:write` is not needed: the gateway's manifest does not have it, and the gateway uploads no file. An app made from the `hermes slack manifest` output has both `app_mention` and `files:write`; they can stay.
  - Omitting `reactions:write` silently prevents reaction emoji from appearing on user messages.
  - On the gateway, the reactions, a question's answered line, Working… and the suggested prompts also need `users:read`, `assistant:write`, the `assistant_thread_started` event (`app_home_opened` on an agent-view app) and interactivity, which the gateway's manifest carries. An app made from the `hermes slack manifest` output has them too; one generated with `--no-assistant` lacks `assistant:write` and `assistant_thread_started`. Without these scopes and events the answers still arrive, and only the reactions, the answered line, Working… and the prompts go missing. The Home tab's fleet dashboard needs `home_tab_enabled` and the `app_home_opened` event, and with `spec.integration.slack.allowedUsers` left empty also `users:read`, which the workspace check behind it (`users.info`) needs; without that scope the tab stays blank ([ChatOps guide](docs/site/src/content/docs/concepts/chatops.md#slack)). The message shortcut also needs the `commands` scope and a `features.shortcuts` entry ([Slack app setup](docs/site/src/content/docs/install/slack-app.md)).
  - For the complete manifest and its event subscriptions, see the [Slack app setup](docs/site/src/content/docs/install/slack-app.md#for-the-a2a-gateway) page. Its manifest is short enough to paste into Slack's **Create New App → From a manifest** dialog. `./scripts/installer/print_instructions_slack.sh` prints the gateway's checklist and the page's address.
- **User Allowlist:** Check `spec.integration.slack.allowedUsers` on the `PlatformAgent` CR (or `SLACK_ALLOWED_USERS` in `install.env`). The A2A gateway answers an unlisted user once with a notice naming their member ID. An empty allowlist admits all members in the workspace. The A2A gateway refuses a message from a member of another workspace (a Slack Connect guest) before consulting the list, unless the list names that member as `T…:U…` (their workspace ID, a colon, their member ID). See the site's [ChatOps guide](docs/site/src/content/docs/concepts/chatops.md#slack) and the [PlatformAgent CRD reference](docs/site/src/content/docs/operator/platformagent-crd.md#specintegration).
- **Single-Workspace vs Multi-Workspace:** The A2A gateway takes a single workspace bot token. If your secret holds a comma-separated list of tokens, Slack rejects it at `auth.test`; the gateway pod stays Running and Ready, retrying the Slack backend on a backoff, and Slack has no consumer until the secret holds one workspace's token or Slack is turned off. Because the operator arms on the CR alone, it does not reject the secret at reconcile time; after two consecutive five-minute usage polls reading `kubeagents_a2a_gateway_slack_connected` as `0`, the CR's `.status` reports `SlackConnected=False` (`ConnectionFailed`) and `Degraded=True` (`SlackConnectionFailed`) without changing `Ready` or `phase`, while the gateway pod's log carries the `invalid_auth` error.

[Slack app setup](docs/site/src/content/docs/install/slack-app.md#verify) maps the A2A gateway's log lines to causes and fixes.

**Which logs to read:**

- **Slack on the A2A gateway:**
  - Check the A2A gateway pod for Socket Mode connection, token errors, and session spawning:
    ```bash
    kubectl logs -n kubeagents-system deploy/platform-agent-a2a-gateway
    ```
  - Check the `PlatformAgent` CR status for gateway enablement:
    ```bash
    kubectl get platformagent platform-agent -n kubeagents-system -o yaml
    ```
    (The gateway runs on every install, on the console door alone when no chat backend is configured. The `A2AGateway` condition is present only on an install upgraded from an operator that ran no gateway without a chat backend: `status: False` with reason `NoChatBackend` (written by the older operator). A gateway that operator scaled to zero comes back with the condition as `WaitingForReplica` until its replica is ready; on an install where it never created one, the condition clears on the first pass and `Ready` waits on the new gateway. Otherwise it is absent, and that is the healthy reading. With `googleChat` enabled too, the same gateway holds Slack, and these checks apply unchanged.)

### 6. Tracing Where a Chat Message Stops

When the checks in the entry above pass and a message still gets no reply, follow it to the component that should answer.

- Find out which component answers chat. Google Chat and Slack, either or both, are on the A2A gateway, and so is Microsoft Teams while the gateway serves it; the deprecated `spec.mode` reads `next` or nothing:
  ```bash
  kubectl get platformagent platform-agent -n kubeagents-system -o jsonpath='{.spec.integration.googleChat.enabled} {.spec.integration.slack.enabled}{"\n"}'
  ```
  On Google Chat, a sender must be on `ALLOWED_USERS` (emails; empty admits everyone), and the Chat app has to publish to the install's Pub/Sub topic ([ChatOps → Google Chat](docs/site/src/content/docs/concepts/chatops.md#google-chat)).
- **Is the gateway running?** The operator runs the gateway on every install. With no chat backend configured it serves the console door alone (the PlatformAgent carries the `NoChatPlatform` condition), so chat messages reach nobody until you configure a backend: enable Google Chat or Slack on the install, enable Microsoft Teams with the gateway serving it, or create the `discord-bot` Secret. A new `discord-bot` Secret is not watched, so the gateway takes it on the operator's next pass, within 15 minutes; `kubectl rollout restart deployment/platform-agent-a2a-gateway` makes it immediate. An install upgraded from an operator that ran no gateway without a backend may briefly carry `A2AGateway=False`: `Reason: NoChatBackend` clears on the first pass where that operator never created the gateway, and a gateway it scaled to zero shows `WaitingForReplica` until its replica is ready; the [`A2AGateway` condition](docs/site/src/content/docs/operator/platformagent-crd.md#status) has the details.
  ```bash
  kubectl get platformagent platform-agent -n kubeagents-system \
    -o jsonpath='{.status.conditions[?(@.type=="A2AGateway")]}{"\n"}'
  kubectl get deploy platform-agent-a2a-gateway -n kubeagents-system
  ```
  Neither of those shows whether a backend reached the gateway: a gateway with no backend, or with one it could not use (a `discord-bot` Secret with the token under the wrong key), is healthy and Ready on the console door alone. Its start log says so:
  ```bash
  kubectl logs deploy/platform-agent-a2a-gateway -n kubeagents-system | grep console-only
  ```
  A match means no chat backend reached the gateway: check the backend's configuration (the `discord-bot` Secret's `token` key, or the CR's Google Chat, Slack or Microsoft Teams settings).
- **Read the gateway's log.** Once it is up it logs `a2a gateway starting` naming the `backends` (a startup failure is logged before that line), a Slack gateway then logs `slack connected`, and every message that becomes a task logs `ingress` and, when it ends, `task terminal`.

  ```bash
  kubectl logs -n kubeagents-system deploy/platform-agent-a2a-gateway | tail -n 100
  ```

  - The Slack lines (`dropping message from unverified sender`, `slack: ignoring a message from another workspace's member`, `chat backend stopped; restarting it, the console stays up`, and the empty-allowlist warning) and their fixes are in [Slack app setup → Verify](https://kubeagents.dev/install/slack-app/#verify). A sender the allowlist refuses was sent the `⛔ I can't verify who you are …` notice once, unless all they did was reply under one of the bot's own posts without a mention, which logs only `dropping unaddressed message from unverified sender` at info level; on Google Chat, add their email to `ALLOWED_USERS` in `install.env` and run `./upgrade.sh`.
  - `the Slack principal map maps a member to a principal carrying the reserved member-id prefix; refusing it`: that member's entry in the `a2a-slack-principal-map` Secret maps them to a value starting with `slack:`. Correct the entry ([principal map](https://kubeagents.dev/install/slack-app/#principal-map-gateway-optional)); the gateway reads the map only when it starts, so then run `kubectl rollout restart deployment/platform-agent-a2a-gateway -n kubeagents-system`.
  - `adapter` with `slack tokens look wrong` at startup: a token is not a Slack token at all (bot tokens start `xoxb-`, app tokens `xapp-`).
  - `nats connect` and a restarting pod: the gateway cannot reach the bus. Check the next point.
  - Nothing at all for the message: on Slack, a channel message that does not mention the bot, or an unmentioned thread reply more than 30 minutes after the thread's last task, is not a turn (a reply under one of the bot's own posts, such as an alert, is the exception). Mention the bot. The rules are in [ChatOps](docs/site/src/content/docs/concepts/chatops.md#which-messages-it-answers).

- **Is the bus up?** The bus refuses every new connection while no auth callout replica is ready, and the operator does not create a first gateway until one is. `Ready` reads `Provisioning` and its message names what it is waiting on; `BusCredentialsReady` reports the callout.
  ```bash
  kubectl get platformagent platform-agent -n kubeagents-system \
    -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}'
  kubectl rollout status deployment/platform-agent-a2a-callout -n kubeagents-system
  kubectl get statefulset platform-agent-a2a-nats -n kubeagents-system
  ```

### 7. A Question Gets No Answer

On Google Chat the gateway posts a status line for every task ([what a task looks like](docs/site/src/content/docs/concepts/chatops.md#what-a-task-looks-like)); where it stops says what went wrong. Slack keeps no status line, so there a task with no answer shows Working… on the thread until it ends; read the checks below by the bridge's and the gateway's logs.

- **It stays at `⏳ submitted…`.** Nothing has taken the task. (A line reading `⏳ **queued** — N requests are ahead of yours` is waiting its turn behind other conversations' tasks, which is not this. A line reading `⏳ **queued** — the <agent> agent is busy with other requests` or `… isn't starting new work right now` is an AgentProfile at capacity; the second means its breaker is open, a hand-off failed or its pool has no ready pod, and `kubectl logs -n kubeagents-system deploy/platform-agent-a2a-dispatcher` says which.) Tasks on the `platform` route are run by the `hermes-bridge` container in the agent's pod, which logs `hermes bridge consuming` when it starts and `task accepted` for each task:
  ```bash
  kubectl logs -n kubeagents-system deploy/platform-agent-gateway -c hermes-bridge | tail -n 50
  ```
  `the bus refused this bridge` means the callout is not admitting the bridge, or the bridge's identity lacks the subject named in the line's `subject` field (see the bus check in the entry above). After 10 minutes with nothing on the task's stream the gateway says so in the conversation, and your next message there starts a new task ([what it posts](docs/site/src/content/docs/concepts/chatops.md#follow-ups-while-a-task-runs)); the gateway's `kubeagents_a2a_gateway_task_terminals_total{source="gateway-never-started"}` counts these. If the `TASKS` stream was deleted and recreated, the operator restarts both readers once it's back, provided it saw the stream missing on three five-minute polls in a row, or re-ran the provision Job itself while it was missing (`A2ABusClientsRestarted` names them). After a quicker fix, restart them yourself, as the [`Ready` condition notes](docs/site/src/content/docs/operator/platformagent-crd.md#status) explain:
  ```bash
  kubectl rollout restart deployment/platform-agent-a2a-gateway deployment/platform-agent-gateway -n kubeagents-system
  ```
- **The agent says it handed the work off, and then nothing comes.** It filed a board card, and the card's report did not come back. The gateway posts a card's report into the conversation you asked in, on Slack and Google Chat alike. Check each hop:
  1. The gateway's notify route is armed. Its log says `chat.notify route armed` with `"conversations":true`. `chat.notify route not armed` with an `err` means the home channel is set but malformed: on Google Chat `spec.integration.googleChat.homeChannel` must be a space name (`spaces/<id>`), on Slack `spec.integration.slack.homeChannel` a channel id (`C…` or `G…`). Correct or remove it; with none set the route still arms for conversations. It then logs `chat.notify home posts use a learned home channel: …` when the gateway can learn one, and `chat.notify home posts not armed: … conversation posts are` when it cannot (the home channel policy is `manual`). `chat.notify route not armed; retrying` means the bus refused the route's subscription (see the bus check in the entry above).
     ```bash
     kubectl logs -n kubeagents-system deploy/platform-agent-a2a-gateway | grep -E 'chat.notify|notify'
     ```
     `notify refused` with `not a live conversation with that context` means the gateway has no session record for the conversation the report named, the record carries another context, or the record doesn't decode (logged first as `notify: session record unreadable`). A record that couldn't be read in time gets `the conversation's record couldn't be read in time; not posted` instead, which the sender retries.
  2. The bridge recorded where the conversation is. If it could not, it logs `conversation route not recorded; a card this task files cannot report back`, and the answer of a task that filed a card carries `I couldn't save this conversation's details, so the result of any work I started that's still running won't be posted here on its own. If you need it, ask me about it later.` The bridge retries the session store for two minutes when it isn't listening, so `connection refused` in that line means session-kv, a background process in the `platform-agent` container, wasn't listening for longer. Nothing restarts it, so it can be gone while the container shows no restarts: check its log, `/opt/data/logs/session_kv_server.log`, with `kubectl exec` as in step 3, and the container's restarts. When the bridge gives up on the store it logs `the session store refused connections for the whole retry window`. With the agent's API server answering, session-kv is gone while the container runs on, and each later request tries once until the bridge logs `the session store is answering again`. With the API server refusing too, the container is restarting: the line says so, and the next request retries in full (`the agent container is restarting; retrying the session store`). `grep -E 'conversation route|session store'` shows them all.
     ```bash
     kubectl logs -n kubeagents-system deploy/platform-agent-gateway -c hermes-bridge | grep 'conversation route'
     ```
  3. The card was addressed to that route. The agent logs a line ending `— a report completed on this card will not reach chat` when it was not:
     ```bash
     kubectl exec -n kubeagents-system deploy/platform-agent-gateway -c platform-agent -- \
       sh -c 'grep -rh -e "kanban event routing" -e "chat.notify" /opt/data/logs /opt/data/profiles/*/logs /opt/data/kanban/logs 2>/dev/null | tail -n 20'
     ```
     `chat.notify: route unavailable; holding deliveries for …s` there means the agent could not reach the gateway's route and is retrying.
- **`stop` answers `🤷 nothing is running`.** The conversation you sent it in has no running task. If it has run one, the reply adds that if the agent filed a card, that card keeps working until it finishes: the agent's turn ends seconds after it hands a question to a card, and by default `stop` cannot reach a card. To have `stop` stop the conversation's cards, set `CARD_STOP_ENABLED=true` in `install.env` (the chart's `operator.cardStop.enabled`), which deploys the operator with `A2A_CARD_STOP=true`; it renders the flag onto the gateway. That needs a hermes-bridge and agent image that answer the control. If one of them is older, or the stop fails or takes longer than `A2A_CARD_STOP_TIMEOUT` (75s), `stop` answers `⚠️ couldn't confirm that this conversation's cards stopped; if the agent filed a card for it, it may still be working`. The gateway logs one `card stop ended` line per stop, with `state`, `reason` and `outcome`. `state=rejected reason=no-text-parts` means the hermes-bridge is older than the card stop. `state=failed reason=card-stop-unavailable` means the bridge got no usable answer from the agent container's session-kv, or its wait for the conversation's turn ran out (the bridge's log says which), `outcome` is one of `answered` (the reply names what was stopped), `no-result` (the control completed with no result part), `not-stopped` (the bridge rejected, failed or canceled it), `timed-out` (no answer inside the timeout), `expired` (it started before a gateway restart and ran past the timeout) or `not-started` (it never reached the bus). (Top-level in a Slack DM the reply is `🤷 nothing is running here — …`, for the same reason.) On Slack, a new top-level message, in a channel or a DM, starts a new conversation, so send `stop` as a reply in the task's thread.
- **`🚦 not started: … session workers are already running (cap 10)`.** The task needed a session pod, because the conversation is on the [`/session`](docs/site/src/content/docs/concepts/chatops.md#session) route or the message started with `delegate`, and the install's session pods are all in use. Wait, `stop` a task of yours, ask without `delegate` or send `/session off` to go back to the `platform` route, or raise `spec.harness.tuning.maxSessions`.
