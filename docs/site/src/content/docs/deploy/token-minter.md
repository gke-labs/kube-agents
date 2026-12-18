---
title: Token minter (Minty)
description: The in-cluster broker that mints short-lived GitHub App installation tokens without any long-lived secret on disk.
sidebar:
  order: 3
---

:::note
Only an install whose GitOps repository is on GitHub uses Minty. A GitLab, Gitea or Bitbucket install has no GitHub App, no token minter and no Cloud KMS key: the credential broker holds the forge's access token in a Kubernetes Secret. See [GitLab as the GitOps forge](/kube-agents/install/gitlab/), [Gitea as the GitOps forge](/kube-agents/install/gitea/) and [Bitbucket as the GitOps forge](/kube-agents/install/bitbucket/).
:::

Minty is the GitHub Token Minter — an in-cluster service that mints short-lived (1-hour) repository-scoped GitHub App installation tokens on demand for the Platform Agent's `submit-suggestion`, `fleet-audit`, and `github-issue-resolver` skills, and read-only tokens for the credential broker's own clones of the repositories registered as context. The GitHub App's private key never leaves GCP KMS.

GCP half (minter GSA, Workload Identity binding, import-only KMS signing key): [`terraform/modules/github-minter`](https://github.com/gke-labs/kube-agents/tree/main/terraform/modules/github-minter).
Kubernetes half (Deployment, Service, NetworkPolicy, KSA, rule ConfigMap, `github-app-credentials` Secret): the chart's `githubMinter.*` values; the dev copy is `make -C k8s-operator deploy-github`.
Overlay reference (the kustomize manifests behind that dev copy): [`k8s-operator/config/integrations/github/README.md`](https://github.com/gke-labs/kube-agents/blob/main/k8s-operator/config/integrations/github/README.md).

## How it works

1. **Request.** The agent calls Minty via HTTP, specifying the target org and repo. The request is authenticated with the agent's Google Service Account OIDC token (via Workload Identity).
2. **Verification.** Minty checks the request against local rules ([`configmap.yaml.template`](https://github.com/gke-labs/kube-agents/tree/main/k8s-operator/config/integrations/github)). These rules are its only policies: repository and org policy files are not consulted. It extracts the `email` claim from the OIDC token and verifies against `assertion.email`.
3. **KMS signing.** Minty asks GCP KMS to sign a JWT with the GitHub App's private key. The raw key material never touches Minty.
4. **Token exchange.** Minty exchanges the signed JWT with GitHub for a 1-hour repository-scoped installation access token.
5. **Delivery.** Minty returns the token to the credential broker, which spends it on the agent's behalf for `git push`, PR-open, and issue operations — the Platform Agent publishes audit findings as GitHub issues and reads `/remediate` comments on them, and `github-issue-resolver` triages the rest. The agent asks for the operation, never for the token.

## The GitOps repo must be owned by an organization

Minty resolves the installation with `GET /orgs/{org}/installation` ([`pkg/server/source/github.go`](https://github.com/abcxyz/github-token-minter/blob/main/pkg/server/source/github.go), `app.InstallationForOrg`). GitHub serves personal accounts from `/users/{user}/installation` instead, and Minty has no fallback to it, so a repo owned by a personal account cannot be used — every mint fails with `errors retrieving GitHub installation: … 404` no matter how the App is configured.

Create the repo under an organization, or transfer an existing one into it. A free organization is enough. Note that GitHub shares one namespace across users and organizations, so you cannot create an organization whose name matches your own username.

## Single-organization scoping boundary

Minty's rule ConfigMaps are mounted in-container at `/etc/minty/<GITHUB_ORG>`. A single PlatformAgent instance and its associated Minty deployment manage multiple repositories within the primary GitHub Organization where the GitHub App is installed. Additional repositories registered under `managed_repos` in the `gitops-state` ConfigMap must belong to this primary organization, and so must the repositories registered under its `context_repos` and `project_repos` keys. The operator renders one `<repo>.yaml` policy per same-organization repository, listing that repository alone, and the credential broker mints a write token per repository to match. A policy listing every managed repository would grow the ConfigMap with the square of the count, past the API server's object size limit.

Even one key per repository takes roughly 0.8 KB, and one ConfigMap holds at most 1 MiB of data and 256 KiB of annotations. So the policies are spread across nine ConfigMaps, which Minty reads through one projected volume:

- `github-token-minter-config`, shard 0, holds `default.yaml` and, while it has room, every repository's policy, exactly as a single ConfigMap held them before.
- `github-token-minter-config-1` to `-8`, the hashed shards, each hold the policies of the repositories whose name (in lower case) hashes to them, about one in eight. A policy on shard 0 and on its hashed shard has the same bytes on both, so the order Minty reads them in changes nothing.

The chart and the Kustomize manifests render the hashed shards with no data, and the operator fills them: chart-rendered, operator-filled. An upgrade keeps what the operator wrote. A Helm rollback to a release without them deletes them, so no copy outlives the operator that keeps it in step, and the next upgrade renders them empty again. A Kustomize install going back to such a release deletes them by hand, in the namespace it applied to: `kubectl delete configmap -n kubeagents-system github-token-minter-config-1 github-token-minter-config-2 github-token-minter-config-3 github-token-minter-config-4 github-token-minter-config-5 github-token-minter-config-6 github-token-minter-config-7 github-token-minter-config-8`.

After a rollback, either way, the repositories past shard 0's room (about 1,300) have no policy again, since the older release reads shard 0 alone and withholds them there. The operator writes only the policies it tracks on a hashed shard, and removes any other key there, so edit shard 0's `default.yaml`, never a hashed shard.

That holds about 10,000 repositories. Past 75% of the API server's limits on the ConfigMap that bounds what Minty serves (shard 0 while Minty reads it alone, else the fullest hashed shard), the PlatformAgent carries the `MinterPolicyNearLimit` condition. Past a limit, a repository that ConfigMap holds no policy for yet gets none, and `Degraded` reads `MinterPolicyOverLimit` with the count. If a hashed shard the minter reads is missing, the repositories only it would serve get none, and `Degraded` reads `MinterPolicyShardMissing` with its name. The policies it holds are still pruned, and are rewritten too unless the rewrites would not fit either.

## Read-only tokens for context repositories

A repository registered under `context_repos` — a Terraform repository an audit reads for declared intent — gets a read-only grant, not the write one. The operator renders a policy per same-organization context repository carrying the `platform-agent-read-scope` scope alone, which grants `contents: read` and nothing else. The credential broker requests a token from that scope for its own `snapshot` clone of the repository, presents it to that one `git` process, and installs it nowhere: the agent sandbox never holds it, and the broker still refuses every version-control verb but `capabilities` and `snapshot` on a context repository. For a caller of the `profile` role it refuses `capabilities` there too.

A context policy does not carry `platform-agent-sweep-scope`, which managed policies carry. A repository registered under both keys is managed and keeps its write policy.

A repository registered under `project_repos` gets the same read-only policy. The broker requests it only for the project planner's clones and snapshots and the memory curator's snapshots, and refuses every write there. A repository in `project_repos` stays read-only even when `managed_repos` lists it too, because the broker never treats it as managed.

The GitHub App must be installed on each context repository, as it must on each managed one; a private repository the App is not installed on fails to clone as before. A cross-organization entry is skipped with an operator log line. A rule ConfigMap whose `default.yaml` predates the read scope renders no context policies — upgrade the chart or the kustomize template to get it.

## GitHub Enterprise Server

When the install's GitHub forge is at a GitHub Enterprise Server host, Minty mints on that instance instead of on github.com. The chart does this from the forge declaration in `platformAgent.integration.forges`; there is no separate `githubMinter.*` value for it. An install serves one GitHub host, github.com or one GitHub Enterprise Server, so one Minty serves it.

- **API URL.** The chart sets `SOURCE_SYSTEM_API_BASE_URL=https://<host>/api/v3` on the Minty container. Minty then calls the instance's REST API, where it calls `api.github.com` on github.com. A github.com install does not get the variable.
- **Private CA.** When the GitHub forge names `caBundleRef`, the chart mounts that key of the Secret into the Minty pod at `/etc/kube-agents/minter-ca/ca.crt` and lists `/etc/kube-agents/minter-ca` in `SSL_CERT_DIR`. Minty is a Go program that uses the default HTTP transport, so it reads the system roots: the CA bundle in its image, and each certificate file in the directories that `SSL_CERT_DIR` names. Minty trusts the configured CA beside the image's bundle, for all of its outbound calls (the instance, and the Google APIs it calls). The CA is one that you trust and install. It is the same Secret that the credential broker reads, in the release namespace. The mount is optional: until the Secret exists, Minty starts, and its calls to the instance fail on TLS. Minty reads `SSL_CERT_DIR` once, when it starts, so after you create or rotate the Secret, restart it: `kubectl rollout restart deployment/github-token-minter -n kubeagents-system`. The credential broker reads the CA on each call and needs no restart; the difference is intended, because the broker reads the CA file on each call, while Go loads its system roots once per process.
- **Egress.** Minty's NetworkPolicy (`githubMinter.networkPolicy`, on by default) allows TCP port 443 to any address, private ranges included. So Minty reaches an instance on a private network on port 443, if the cluster's network can route to it. An instance on another port is not supported. A firewall or a VPC route outside the cluster is yours to open.
- **GitHub App.** Create the App on the instance, not on github.com: an App and its installation belong to one GitHub host. Give it the same repository permissions as on github.com (`Contents: Read & write`, `Pull requests: Read & write`, `Issues: Read & write`), and install it on the organization, the GitOps repository, each managed repository, each context repository and each project repository. The repository must be owned by an organization, for the reason above.
- **Key import.** `minty tools import-pk` imports the App's private key into the Cloud KMS key, and it calls only Cloud KMS, so the import is the same for an App on a GitHub Enterprise Server. `install.sh` runs it from `--github-pem-path`, as on github.com, into a key that has no `ENABLED` version yet. On the Terraform + Helm method, import the key before the apply, because the apply waits for the minter, which is not Ready without it. With the composition's default names and the minty version `install.sh` pins:

  ```bash
  git clone --depth 1 --branch v2.7.1 https://github.com/abcxyz/github-token-minter.git ~/minty
  (cd ~/minty && go run ./cmd/minty tools import-pk -project-id=PROJECT_ID -location=REGION \
    -key-ring=github-token-minter-keyring -key=github-token-minter-key -private-key=@/path/to/app.pem)
  ```

  The key ring and the import-only key must exist first; the `gcloud kms` commands that create them are in INSTALL.md. On a new key, the import makes key version `1`, the version the chart uses (`githubMinter.kms.keyVersion`, default `"1"`). When the key already exists (a switch from github.com, or a reinstall in the same project), skip the create commands, read the new version with `gcloud kms keys versions list --key=github-token-minter-key --keyring=github-token-minter-keyring --location=REGION --project=PROJECT_ID --filter=state=ENABLED --format='value(name)'` (the last path segment of the newest version is `N`), and set `githubMinter = { kms = { keyVersion = "N" } }` in `extra_helm_values`. With `install.sh`, give a new key name with `--kms-key` instead, so that the import makes version `1` of a new key.

- **Readiness.** Minty's readiness probe asks its own `/version` route, and minty `v2.7.1` calls the instance only when it mints. So the pod becomes Ready without the CA Secret or a route to the instance; a mint then fails until both are in place.
- **Extra repositories.** Register another repository on the instance by its full URL, `https://<host>/owner/name`, with `"type": "github"`. A bare `owner/name` or a github.com URL is skipped on a GitHub Enterprise Server install, by the operator's policy sync and by the agent, so it gets no policy.

- **Install.** `install.sh --gitops-host=<host>` installs it, with `--gitops-ca-file` for a private CA; `upgrade.sh` and `uninstall.sh` read the forge from `install.env`. After the apply, `install.sh` writes the CA into the Secret `github-forge-ca` and restarts the minter, which reads its CA when it starts. The Terraform + Helm method sets `gitops_host` and `github_ca_secret_name` in `terraform.tfvars`. See [GitHub Enterprise Server in INSTALL.md](https://github.com/gke-labs/kube-agents/blob/main/INSTALL.md#github-enterprise-server).

## Behind an outbound proxy

With [`platformAgent.proxy`](/kube-agents/operator/platformagent-crd/#specproxy) set, the chart gives Minty the proxy variables, adds the rules in `platformAgent.proxy.egress` to its NetworkPolicy, and, with `caBundleRef`, mounts the proxy's CA at `/etc/kube-agents/outbound-ca/ca.crt` and adds that directory to `SSL_CERT_DIR`. Minty's outside calls then go through the proxy, and the proxy must admit these hosts: `api.github.com` (or the GitHub Enterprise Server host), `cloudkms.googleapis.com`, and `accounts.google.com` and `www.googleapis.com`, which it reads to verify the caller's Google token.

Minty reads its key from Cloud KMS when it starts. If it cannot reach the proxy, or refuses its certificate, the new pods do not become ready and the rollout stops. At the default two replicas, one earlier pod keeps serving; with one replica, none does. The pod log names the cause.

A `platformAgent.proxy.egress` entry the chart's values check refuses stops `helm upgrade` before anything changes. One that only Kubernetes refuses, such as an `except` outside its range, fails the upgrade part-way: correct the value and upgrade again. List a GitHub Enterprise Server host in `noProxy` if the proxy should not carry it.

## Setup and Key Provisioning

Minty requires a GitHub App private key imported into Google Cloud KMS as an asymmetric signing key (`rsa-sign-pkcs1-2048-sha256` or `rsa-sign-pkcs1-4096-sha512`). You can either let the `kube-agents` installer import the key automatically during initial setup, or pre-provision it Ahead-Of-Time (AOT). An install that Helm made with no installer follows Path 3.

### Prerequisites Checklist

Before enabling the token minter, ensure you have:

1. **GitHub Organization:** A GitHub repo **owned by an organization** (or transferred into one). Minty queries `/orgs/{org}/installation`, so personal accounts fail token minting with HTTP 404. A free organization is sufficient.
2. **GitOps Repository:** The repository the agent opens pull requests against (e.g. `gke-fleet-iac`).
3. **GitHub App:**
   - Created in GitHub (`Settings -> Developer settings -> GitHub Apps`).
   - Repository permissions: `Contents: Read & write`, `Pull requests: Read & write`, `Issues: Read & write`.
   - Installed onto the target organization, the GitOps repository, every repository registered under `managed_repos`, and every repository registered under `context_repos` or `project_repos`.
   - If created under a personal user account, "Where can this GitHub App be installed?" must be set to "Any account (Public)".
4. **App ID:** The numeric App ID from the GitHub App settings page (**General**, "App ID", a number such as `1234567`), not the App's name or slug. The installer refuses anything else.
5. **Private Key (`.pem`):** Generated and downloaded from the GitHub App settings page (needed for initial Cloud KMS import).
6. **Host Requirements:** `go` 1.21+ on the host machine running the import — `minty tools import-pk` builds the Minty CLI, which asks for Go 1.24 and relies on 1.21 onwards fetching that toolchain on demand — and `gcloud` authenticated with Cloud KMS admin permissions on your GCP project.

### Path 1: Automated Import via `install.sh`

During initial installation, `install.sh` can create the Cloud KMS keyring/key and import the GitHub App private key automatically using the Minty CLI:

```bash
./install.sh --non-interactive \
  --gcp-project-id="YOUR_GCP_PROJECT_ID" \
  --gke-cluster-name="platform-agent-host" \
  --gcp-region="us-central1" \
  --gitops-org="YOUR_GITHUB_ORG" \
  --gitops-repo="YOUR_GITOPS_REPO" \
  --github-app-id="YOUR_GITHUB_APP_ID" \
  --github-pem-path="/path/to/app-private-key.pem"
```

In interactive mode, `install.sh` prompts for the path to the `.pem` file if the Cloud KMS key does not yet hold an `ENABLED` version.

> [!TIP]
> **Delete the `.pem` after import:** Once `install.sh` successfully imports the key into Cloud KMS, delete the local `.pem` file. Cloud KMS keys cannot be destroyed or deleted in GCP. Subsequent runs, re-installations, and upgrades automatically detect the existing `ENABLED` key version and skip the `.pem` import step.

### Path 2: Ahead-Of-Time (AOT) Pre-Provisioned Key (CI/CD & Production)

For automated CI/CD pipelines, release automation, or production environments where runners do not handle raw private keys, pre-provision the Cloud KMS key upfront following the official [GitHub Token Minter documentation](https://github.com/abcxyz/github-token-minter) and the [Google Cloud KMS key import guide](https://cloud.google.com/kms/docs/importing-a-key):

1. **Pre-provision Cloud KMS Key & Import Private Key:**
   Follow the upstream [GitHub Token Minter guide](https://github.com/abcxyz/github-token-minter) and [Google Cloud KMS documentation](https://cloud.google.com/kms/docs/importing-a-key) to configure your Cloud KMS keyring and key, and import your GitHub App's private key. On a new install, `kube-agents` expects the key ring `<cluster>-minter-keyring` and key `<cluster>-minter-key` in your cluster's region, so pass the names you pre-provisioned with `--kms-keyring` and `--kms-key`. A key you pre-provision yourself carries no owner labels. Naming it with both flags (or `KMS_KEYRING` and `KMS_KEY` in `install.env`) tells the installer to adopt it as this install's own, and the apply labels it.

   One exception: if you kept the upstream guide's default names (`github-token-minter-keyring`, `github-token-minter-key`), only the flags count, on every run, because an older `install.env` records those names whether or not it ran a minter.

2. **Deploy `kube-agents` without `.pem`:**
   Once the key holds an `ENABLED` version in Cloud KMS, invoke `install.sh` without `--github-pem-path`:
   ```bash
   ./install.sh --non-interactive \
     --gcp-project-id="YOUR_GCP_PROJECT_ID" \
     --gke-cluster-name="platform-agent-host" \
     --gcp-region="us-central1" \
     --gitops-org="YOUR_GITHUB_ORG" \
     --gitops-repo="YOUR_GITOPS_REPO" \
     --github-app-id="YOUR_GITHUB_APP_ID" \
     --kms-keyring="YOUR_KEY_RING" \
     --kms-key="YOUR_KEY"
   ```

### Path 3: Helm with no installer

`helm install` on its own renders the Kubernetes half of the minter and makes nothing in Google Cloud, and the minter is off by default. Make the items below in this order. When one of items 1 to 5 is missing, `helm install` without `--wait` shows no error: the minter does not become Ready, or each token request fails.

On the other paths, Terraform owns these objects: the [`github-minter`](https://github.com/gke-labs/kube-agents/tree/main/terraform/modules/github-minter) module owns items 2 and 3, and the [`kube-agents-iam`](https://github.com/gke-labs/kube-agents/tree/main/terraform/modules/kube-agents-iam) module owns item 5. The `github-minter` module can make items 2 and 3 on this path too; set its `namespace` when the release namespace is not `kubeagents-system`. The names below are the chart's defaults. `PROJECT_ID` is the project of the cluster that runs the agent, and `kubeagents-system` stands for the release namespace.

1. The GitHub App. Complete the [Prerequisites Checklist](#prerequisites-checklist). Install the App on the organization and on each repository that the agent uses: the GitOps repository, each managed repository, each context repository and each project repository.
2. The minter's Google service account, `kubeagents-github-minter-gsa` in `PROJECT_ID` (`githubMinter.gsaName`). Grant `roles/iam.workloadIdentityUser` on it to the member `serviceAccount:PROJECT_ID.svc.id.goog[kubeagents-system/kubeagents-github-minter]`, which is the minter's Kubernetes ServiceAccount (`githubMinter.ksaName`).
3. The Cloud KMS key ring `github-token-minter-keyring` and the import-only asymmetric signing key `github-token-minter-key`, in the cluster's region (`githubMinter.kms.keyring`, `key` and `location`). Step 1 of [Terraform + Helm, without `install.sh`](https://github.com/gke-labs/kube-agents/blob/main/INSTALL.md#terraform--helm-without-installsh) in INSTALL.md has the `gcloud` commands that make them and the import command of item 4. The commands are the same for github.com. Grant `roles/cloudkms.signerVerifier` on the key to the minter's Google service account.
4. The App's private key, imported into that key with `minty tools import-pk`. On a new key, the import makes key version `1`, the chart's default (`githubMinter.kms.keyVersion`). The version must be `ENABLED`: the minter does not pass its readiness probe before the import.
5. The agent's Google service account, `kubeagents-platform-gsa` in `PROJECT_ID`. Minty accepts only a token of a Google service account ([GSA-only auth](#gsa-only-auth)), and the credential broker gets one through Workload Identity. Grant `roles/iam.workloadIdentityUser` on the account to the member `serviceAccount:PROJECT_ID.svc.id.goog[kubeagents-system/kubeagents-platform-agent]`, which is the broker's Kubernetes ServiceAccount (`platformAgent.security.serviceAccountName`).
6. The chart values. Set them, then run `helm install` or `helm upgrade`:

   ```yaml
   platformAgent:
     harness:
       projectId: PROJECT_ID
       location: CLUSTER_LOCATION # the cluster's region or zone
       clusterName: CLUSTER_NAME
     security:
       serviceAccountAnnotations:
         iam.gke.io/gcp-service-account: kubeagents-platform-gsa@PROJECT_ID.iam.gserviceaccount.com
   githubMinter:
     enabled: true
     org: YOUR_GITHUB_ORG
     repo: YOUR_GITOPS_REPO
     appId: "YOUR_GITHUB_APP_ID"
   ```

   `githubMinter.allowedServiceAccount` is the one account that the minter's rule accepts. When it is empty, it is `kubeagents-platform-gsa@PROJECT_ID.iam.gserviceaccount.com`. If the agent's account of item 5 has another name, set its email there and in the annotation. When the two differ, the minter refuses each token request.

   If you used other names in items 2 to 4, set `githubMinter.ksaName`, `githubMinter.gsaName` and the `githubMinter.kms` values to match. When `appId` is empty, the chart renders no `github-app-credentials` Secret, and one with the key `app-id` must exist in the release namespace.

   The `githubMinter` values configure the minter only. Declare the repositories for the agent in `platformAgent.integration.forges` and `repositories` ([`spec.integration`](/kube-agents/operator/platformagent-crd/#specintegration)). Without that declaration, the minter works and the agent has no GitOps repository.

7. A check. Wait for the minter with `kubectl rollout status deployment/github-token-minter -n kubeagents-system`. Then ask it for a token as [Manual testing](#manual-testing) shows, with your release namespace and the broker's ServiceAccount name in the commands. A 200 answer with a token shows that each item is in place for that repository.

### Install variables

Paths 1 and 2 require the following variables in `install.env` or via CLI flags:

- `GITHUB_APP_ID` (`--github-app-id`) — numeric App ID.
- `GITOPS_ORG` (`--gitops-org`) — the organization hosting the GitOps repository.
- `GITOPS_REPO` (`--gitops-repo`) — GitOps repository name (default `gke-fleet-iac`).
- `GITHUB_PEM_PATH` (`--github-pem-path`) — path to `.pem` (Path 1 only; omitted when key is pre-provisioned).
- `KMS_KEYRING` (`--kms-keyring`) — Cloud KMS keyring name (default `<cluster>-minter-keyring` on a new install; an existing install keeps the name it has).
- `KMS_KEY` (`--kms-key`) — Cloud KMS key name (default `<cluster>-minter-key` on a new install, likewise).
- `MINTER_SHARED_KEY` — a key the install shares on purpose, as `<keyring>/<key>`. The installer won't adopt a key another install's owner labels claim unless this names it. A key with no owner labels is adopted as this install's own when `KMS_KEYRING` and `KMS_KEY` name it, and is refused otherwise.

  `GITOPS_ORG` and `GITOPS_REPO` were previously named `GITHUB_ORG` / `GITHUB_REPO`, which still work for one release with a
  deprecation warning.

## Why KMS instead of a Kubernetes Secret

- **No raw key material on disk.** KMS holds the key; Minty never sees it.
- **Auditable.** Every sign operation logs to Cloud Audit Logs.
- **Rotatable without touching the cluster's key material.** Import a new key version to KMS; nothing on the node ever held the old one. Rotation is not free of a redeploy, though — the Deployment names one `cryptoKeyVersions/<n>`, not the key, so a new version also needs `githubMinter.kms.keyVersion` bumped and the chart re-applied.

In the Ahead-Of-Time (AOT) model, the private key is imported into Cloud KMS upfront following the upstream documentation ([`abcxyz/github-token-minter`](https://github.com/abcxyz/github-token-minter)). Because the key material lives permanently in Cloud KMS, `kube-agents` manifests and CI pipelines never handle or stage private keys.

## GSA-only auth

Minty authenticates the caller by an OIDC token that Google issues for a **Google Service Account (GSA)**. A Kubernetes ServiceAccount token does not work, and the limit is in Minty, not in the rule. Minty's claim parser requires a `repository` claim from every issuer except `https://accounts.google.com` ([`pkg/server/claims.go`](https://github.com/abcxyz/github-token-minter/blob/main/pkg/server/claims.go), `extractRepository`). A Kubernetes ServiceAccount token has none, the projected-token API cannot add one, and Minty rejects the token with HTTP 400 before it evaluates any rule. For a Google-issued token Minty skips that claim and exposes the verified `email` to the rule; the install's rule matches it, and the organization and repositories come from the POST body.

That is why the install pre-provisions GSAs and Workload Identity bindings (the [`kube-agents-iam`](https://github.com/gke-labs/kube-agents/tree/main/terraform/modules/kube-agents-iam) and [`github-minter`](https://github.com/gke-labs/kube-agents/tree/main/terraform/modules/github-minter) modules). The chart also puts the cluster's own OIDC issuer in Minty's `ISSUER_ALLOWLIST` beside `https://accounts.google.com`. That lets Minty fetch the cluster's signing keys and verify a token's signature against them, and nothing more, because the parser then rejects the token for the missing claim. A rule keyed on the cluster issuer and a ServiceAccount subject (`assertion.sub == 'system:serviceaccount:<namespace>:<name>'`) is expressible in Minty's rule language, but no request reaches it.

An estate that grants cloud access to in-cluster workloads as `principal://` members can keep that model for everything except the GSA itself. The token the credential broker presents to Minty must be issued by `accounts.google.com` and carry a GSA's `email`, so the broker needs a GSA it can obtain an ID token for.

Two routes reach one. The default is the GKE Workload Identity binding on the broker's ServiceAccount (`kubeagents-platform-agent` by default), which `kube-agents-iam` creates, with the `iam.gke.io/gcp-service-account` annotation the operator applies ([Security and IAM](/kube-agents/reference/security-and-iam/)). The other is `spec.security.workloadIdentityFederation`, under which the broker exchanges its projected token through a Workload Identity pool and impersonates the same GSA. That route adds a second `roles/iam.workloadIdentityUser` binding on the GSA, for the `principal://` member of the broker's ServiceAccount; the default binding and the annotation stay ([Credential isolation](/kube-agents/reference/credential-isolation/#running-the-shell-in-its-own-pod)). On either route the GSA needs no project role for minting: the rule checks its email, and Minty signs with its own identity.

## The minter image

The minter runs `github-token-minter`, an image this project builds and publishes with each release. It holds one binary, `/minty`, compiled from the source of [`abcxyz/github-token-minter`](https://github.com/abcxyz/github-token-minter) at the upstream tag `v2.7.1`. The source is upstream's, unchanged.

The build differs from upstream's own image in two ways. It compiles with the Go toolchain the other images of the release use, and it links newer versions of the Go modules that minty depends on than upstream's `go.mod` names. A release therefore carries the security fixes of that toolchain and of those modules without a new upstream tag. The image build runs upstream's tests against the newer modules and fails when one does not pass.

The image follows the rules of the other images this project builds:

- The chart's `githubMinter.image.tag` is empty by default, which takes the operator image's tag, then the agent image's tag, and then the chart's `appVersion`. A digest in one of those two tags does not come across, because it names another image. Set `githubMinter.image.repository` and `githubMinter.image.tag` to pull another build.
- `global.imageRegistry` moves it to a mirror, where `make mirror-images` copies it as `github-token-minter`. `global.thirdPartyImageRegistry` does not apply to it.
- The image is published for `linux/amd64` only.

`minty -version` prints the upstream version, `2.7.1`. The commit of the tag is in the Go build information of the binary (`go version -m /minty`), beside the version of each module it links.

## Deployment details

Names and values baked into the deployment templates ([`k8s-operator/config/integrations/github/`](https://github.com/gke-labs/kube-agents/tree/main/k8s-operator/config/integrations/github)):

- **Kubernetes Service / Deployment:** `github-token-minter` (namespace `kubeagents-system`), listening on port `8080` with a `/version` health endpoint.
- **Image:** substituted from `GITHUB_MINTER_IMAGE`, run as `/minty server run`. `make deploy-github` defaults it to the `github-token-minter` repository in `images.json` at the tag `VERSION`, and refuses a floating tag such as `latest`, so name a release in `VERSION` or in `GITHUB_MINTER_IMAGE`; see [The minter image](#the-minter-image) and the [Docker images](docker-images.md) inventory.
- **Kubernetes SA:** `<cluster>-github-minter` on a new install and `kubeagents-github-minter` on an older one (the chart's `githubMinter.ksaName`), Workload-Identity-bound to the minter GSA, `<cluster>-minter` on a new install and `kubeagents-github-minter-gsa` on an older one (which holds `roles/cloudkms.signerVerifier` on the KMS key).
- **Scopes:** the ConfigMap rule exposes three. `platform-agent-scope` grants `contents: write`, `pull_requests: write`, and `issues: write`, and is what the agent's managed repositories ride. `platform-agent-read-scope` grants `contents: read` alone, and is what the credential broker requests for its clone of a context or project repository. `platform-agent-sweep-scope` grants `contents`, `pull_requests` and `issues` read, and is what the broker requests per managed repository to read the outcome of the agent's own proposals; context repository policies do not carry it. A request names one in its `scope` field.
- An install from the Kustomize bases re-applies the minter ConfigMap when it upgrades to this release: a rule without `platform-agent-sweep-scope` refuses the broker's sweep mint, and the install has no proposal readings until it carries the scope.
- The App ID is injected from the `github-app-credentials` Secret, and the KMS key reference (`projects/.../cryptoKeyVersions/<n>`) points at the configured key version (the chart's `githubMinter.kms.keyVersion`), which must be ENABLED — i.e. imported — before the Deployment passes readiness.

## Manual testing

```bash
kubectl run debug-box --rm -it \
  --image=curlimages/curl \
  --namespace=kubeagents-system \
  --overrides='{"spec":{"serviceAccountName":"kubeagents-platform-agent"}}' \
  --labels="kubeagents.x-k8s.io/has-credential-proxy=true" \
  -- sh
```

The `kubeagents.x-k8s.io/has-credential-proxy=true` label is required: Minty's `NetworkPolicy` only accepts ingress from pods carrying it, the label the operator puts on the credential proxy pod, Minty's one caller.

From inside the pod (the OIDC `audience` must match the Minty service URL, and the token is passed in the `X-OIDC-Token` header — not `Authorization`):

```sh
AUDIENCE="http://github-token-minter.kubeagents-system.svc.cluster.local:8080"
OIDC_TOKEN=$(curl -s -H "Metadata-Flavor: Google" \
  "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience=${AUDIENCE}&format=full")

curl -i -X POST http://github-token-minter.kubeagents-system.svc.cluster.local:8080/token \
  -H "Content-Type: application/json" \
  -H "X-OIDC-Token: $OIDC_TOKEN" \
  -d '{"org_name":"<org>","repositories":["<repo>"],"scope":"platform-agent-scope"}'
```

A 200 response whose body is the short-lived, repository-scoped GitHub installation token means the pipeline works end-to-end. Put `platform-agent-read-scope` in `scope` to check the read-only grant: the token returned can clone the repository and nothing more. Put `platform-agent-sweep-scope` to check the sweep's grant: the token can read the repository's pull requests and issues and write nothing.

## Where to go next

- [Declarative workflow](/kube-agents/concepts/declarative-workflow/) — the `submit-suggestion` skill that uses Minty.
- [`k8s-operator/config/integrations/github/README.md`](https://github.com/gke-labs/kube-agents/blob/main/k8s-operator/config/integrations/github/README.md) — the kustomize overlay's reference notes.
