# Supported Command-Line Flags

Defaults marked "`installer_common.sh`" reach the installer through
`scripts/installer/installer_common.sh`; the values themselves are listed in
`install.defaults.env` at the repository root, not here. Run `./install.sh --help` for the authoritative list.

Over an existing `install.env`, do not pass a chat flag (`--enable-slack`, `--enable-google-chat`, `--slack-*`, `--google-chat-allowed-users`, `--google-chat-home-channel`, `--google-chat-home-channel-policy`, `--google-chat-mode`, `--chat-topic-name`) to change a key the file sets: it is refused. Have the operator edit the key, then re-run without the flag. A key the file lacks is recorded with the value the run applies; Slack tokens never are. [`scripts/installer/README.md`](../../../../scripts/installer/README.md#the-install-configuration-installenv) has the rule.

## Flags

- `-y, --non-interactive`: Run without blocking on `/dev/tty` prompts _(Default: `false`)_
- `--dry-run`: Output plan and `terraform.tfvars` without creating resources _(Default: `false`)_
- `--generate-only`: Write `install.env` and `terraform.tfvars`, run the pre-apply checks, print the operator handoff, and exit without creating or mutating resources. Mutually exclusive with `--dry-run` _(Default: `false`)_
- `--menu, --config`: Launch the Day-2 control panel instead of installing _(Default: `false`)_
- `--gcp-project-id=ID`: Target GCP Project ID _(Default: Active `gcloud` project)_
- `--gcp-region=REGION`: Target GCP Region _(Default: `installer_common.sh` `DEFAULT_REGION`)_
- `--gke-cluster-name=NAME`: GKE Cluster Name _(Default: `installer_common.sh` `DEFAULT_CLUSTER_NAME`)_
- `--gke-cluster-mode=MODE`: Shape of a cluster this run creates: `autopilot` | `standard`. Autopilot is regional: unset at a zonal `--gcp-region` builds `standard`, explicit `autopilot` there is an error. No bearing on an existing cluster, whose live shape the generator probes _(Default: `autopilot`)_
- `--agent-namespace=NAME`: Kubernetes namespace the agent and operator are installed into _(Default: `installer_common.sh` `DEFAULT_NAMESPACE`)_
- `--sizing-profile=PROFILE`: Runtime pod sizing profile (`auto` | `small` | `medium` | `fleet`). First installs record it into `install.env` when supplied (never on `--dry-run`); against an existing `install.env`, passing `--sizing-profile` overrides that run only and warns so `PLATFORM_AGENT_SIZING_PROFILE` can be updated in `install.env` (`--menu` refuses it). On fresh non-interactive / `--dry-run` / non-TTY GKE Standard installs with 25 or more clusters in scope (with runtime in `auto` or `fleet` and neither `TF_VAR_sizing_profile` nor `TF_VAR_standard_machine_type` set), `install.sh` auto-exports `TF_VAR_sizing_profile=fleet` (and offers it interactively); account for `TF_VAR_sizing_profile=fleet` when provisioning Standard fleet nodes. _(Default: `installer_common.sh` `DEFAULT_PLATFORM_AGENT_SIZING_PROFILE` (`auto`))_
- `--image-tag=TAG`: Validated immutable release tag or full commit SHA (developer/CI only) _(Default: Developer and CI/CD testing only; end users must use official release installations. Default: inferred from baked release, bundle, or local `HEAD`)_
- `--registry-prefix=PATH`: Registry path (no URL scheme) for the first-party images this project builds _(Default: `installer_common.sh` `DEFAULT_REGISTRY_PREFIX`)_
- `--third-party-registry-prefix=PATH`: Registry path holding the mirrored third-party images (cert-manager, LiteLLM, fluent-bit, the NATS bus, Hindsight). Not implied by `--registry-prefix` _(Default: *unset* — upstream registries)_
- `--allow-unverified-source`: Provision from a dirty or mismatched checkout _(Default: `false`)_
- `--model-provider=NAME`: `gemini` | `vertex_ai` | `anthropic` | `openai` | `openai_compatible` | `sap` | any other LiteLLM provider slug _(Default: `installer_common.sh` `DEFAULT_MODEL_PROVIDER`)_
- `--vertex-location=LOCATION`: Vertex AI serving location, a region or `global`. The global endpoint gives no in-region ML processing guarantee _(Default: `installer_common.sh` `DEFAULT_VERTEX_LOCATION`)_
- `--gemini-api-key=KEY`: Gemini API key _(Default: Looked up in Secret Manager)_
- `--openai-api-key=KEY`: OpenAI API key _(Default: *unset*)_
- `--anthropic-api-key=KEY`: Anthropic API key _(Default: *unset*)_
- `--model-default-name=NAME`: Model for `model-default`; required with `openai_compatible` (the name the server serves) and with a provider slug outside the menu _(Default: *unset*)_
- `--litellm-env-secret=NAME`: Secret in the agent's namespace the gateway reads whole as environment variables; the operator creates it (SAP AI Core service key, another provider's variables, an `openai_compatible` gateway's OAuth2 client credentials, or a custom Vertex AI endpoint host) _(Default: *unset*)_
- `--openai-compatible-api-base=URL`: `openai_compatible`: the server's OpenAI-compatible base URL, including `/v1` _(Default: *unset*)_
- `--openai-compatible-target-port=PORT`: `openai_compatible`: the server pod's port, required when the URL names an in-cluster Service _(Default: *unset*)_
- `--openai-compatible-egress-cidrs=LIST`: `openai_compatible`: private CIDRs the server is reached at, when the URL is not an in-cluster Service (comma-separated) _(Default: *unset*)_
- `--openai-compatible-ca-secret-name=NAME`: `openai_compatible`: Secret (key `ca.crt`) holding the CA bundle of a server behind a private CA _(Default: *unset*)_
- `--openai-compatible-api-key=KEY`: `openai_compatible`: optional API key the server checks _(Default: *unset*)_
- `--permission-set=SET`: Agent GCP IAM set: `read-only` | `custom` _(Default: `read-only`)_
- `--custom-roles=ROLES`: Roles for `--permission-set=custom` (space- or comma-separated) _(Default: *unset*)_
- `--scope-projects=IDS`: Projects beyond the install's whose GKE clusters get a Cluster Agent (space- or comma-separated); the agent's service account gets the read roles in each. Recorded as `SCOPE_PROJECTS`; a flag on a re-run applies for that run and warns; the preflight checks the credentials Terraform applies with can create a sink in each _(Default: *unset* (the install's project alone))_
- `--scope-folders=IDS`: Numeric GCP folder IDs: every project beneath, at any depth; the read roles plus `roles/cloudasset.viewer` bound on the folder; the Cloud Asset API enabled. Recorded as `SCOPE_FOLDERS`; the preflight checks the credentials Terraform applies with can set IAM policy on each _(Default: *unset* (no container))_
- `--scope-organizations=IDS`: Numeric GCP organisation IDs, bound the same way. Wide; prefer folders. Recorded as `SCOPE_ORGANIZATIONS` _(Default: *unset* (no container))_
- `--scope-shared-vpc-hosts=IDS`: Shared VPC host project IDs: every attached service project, resolved when Terraform plans (as the identity it applies with) and granted the read roles, with `roles/compute.viewer` in the host for the lookup and the networking audit's Compute reads; a lookup that identity cannot make fails the plan before anything is applied. Recorded as `SCOPE_SHARED_VPC_HOSTS` _(Default: *unset* (no selector))_
- `--scope-metrics-scopes=IDS`: Metrics Scope scoping-project IDs: every project the scope monitors, resolved and granted the same way, the scoping project too for the lookup; a monitored project the planning identity cannot name is left out by naming its number in `--scope-exclude-projects`. Recorded as `SCOPE_METRICS_SCOPES` _(Default: *unset* (no selector))_
- `--scope-max-projects=N`: The most projects the reconcile lists per run, the management project included (`spec.scope.maxProjects`, 1 to 5000); a project past it reads over-cap. Recorded as `SCOPE_MAX_PROJECTS` _(Default: *unset* (the CRD's 100))_
- `--scope-exclude-projects=IDS`: Project IDs or shell-style globs (`*-sandbox`) to leave unmanaged _(Default: *unset*)_
- `--scope-exclude-clusters=TRIPLES`: Clusters to leave unmanaged and out of fleet answers and the per-cluster audits, each as `project/location/cluster` _(Default: *unset*)_
- `--scoped-sa-pool-enabled[=BOOL]`: Arm the scoped service account pool: one reader service account per project the plan lists in scope, created in the install's project; the credential broker selects from them and refuses a cluster in a project with none. Members hold no IAM grant yet, so leave it off. Recorded as `SCOPED_SA_POOL_ENABLED` _(Default: `false`)_
- `--scoped-sa-pool-max-accounts=N`: The most pool accounts the plan may create in the install's project, set from its free service-account quota (a whole number of at least 1); a pool past it is refused at plan. Recorded as `SCOPED_SA_POOL_MAX_ACCOUNTS` _(Default: *unset* (the module's 100))_
- `--gitops-org=ORG`: GitHub organization for the GitOps IaC repository. Not used with `--gitops-forge=gitlab`, `bitbucket` or `bitbucket-datacenter` _(Default: *unset*)_
- `--gitops-repo=REPO`: GitOps IaC repository name. With `--gitops-forge=gitlab`, the project's full path (`group/subgroup/project`) or its `https://` URL on the GitLab host. With `bitbucket`, `workspace/repo-slug`; with `bitbucket-datacenter`, `PROJECTKEY/repo-slug` (the installer reduces a clone or page URL to that form) _(Default: `gke-fleet-iac`)_
- `--gitops-forge=FORGE`: Forge that holds the GitOps repository: `github`, `gitlab` (gitlab.com or a self-managed instance), `bitbucket` (Bitbucket Cloud) or `bitbucket-datacenter`. A GitLab or Bitbucket install has no GitHub App and no token minter _(Default: `github`)_
- `--gitops-host=HOST`: The forge's hostname, with no scheme, port or path. With `github`: a GitHub Enterprise Server host; a host that GitHub operates and `gitlab.com` are refused, and `github.com` switches back to github.com. With `gitlab`: a self-managed GitLab host; a GitHub hostname is refused. With `bitbucket-datacenter`: required, the instance served at the root path on port 443. Not used with `bitbucket` _(Default: github.com or gitlab.com)_
- `--gitops-token-file=PATH`: File, `/dev/stdin` (not under `curl … | bash`) or `<(command)` that holds the forge's access token (GitLab: scopes `api` and `write_repository`; Bitbucket: see [GitOps Repository on Bitbucket](gitops-forges.md#gitops-repository-on-bitbucket)). Alias: `--gitlab-token-file`. A regular file is checked before the apply. Read into the Secret after the apply and never recorded. Without it, a non-interactive run prints the command that creates the Secret _(Default: *unset*)_
- `--gitops-token-secret=NAME`: Kubernetes Secret that holds the token. Alias: `--gitlab-token-secret` _(Default: `gitlab-forge-token` (GitLab), `bitbucket-forge-token` (Bitbucket))_
- `--gitops-identity=ID`: Bitbucket only: the account the token acts as. On `bitbucket`, the account UUID, for a workspace, project or repository access token _(Default: none)_
- `--gitops-ca-file=PATH`: Regular PEM file with the CA certificates of a self-managed GitLab, a Bitbucket Data Center or a GitHub Enterprise Server behind a private CA. Refused with `bitbucket` (Cloud). Stored in Secret `gitlab-forge-ca`, `bitbucket-forge-ca` or `github-forge-ca`, and trusted by the credential broker for that host only. Needs a self-managed `--gitops-host`. On a GitHub Enterprise Server the token minter trusts it too, and the installer restarts the minter _(Default: *unset*)_
- `--github-app-id=ID`: Numeric GitHub App ID for the token minter _(Default: *unset*)_
- `--github-pem-path=PATH`: Path to downloaded GitHub App private key (`.pem`) for initial Cloud KMS import _(Default: *unset*)_
- `--kms-keyring=NAME`: Cloud KMS Key Ring name for the token minter key _(Default: `<cluster>-minter-keyring` (new install))_
- `--kms-key=NAME`: Cloud KMS CryptoKey name for the token minter signing key _(Default: `<cluster>-minter-key` (new install))_
- `--enable-google-chat`: Enable the Google Chat integration _(Default: `false`)_
- `--google-chat-allowed-users=EMAILS`: Comma-separated chat users allowed to reach the agent; empty allows everyone _(Default: *unset*)_
- `--enable-slack[=true|false]`: Enable the Slack socket-mode relay (non-interactive runs require `--slack-bot-token` and `--slack-app-token`) _(Default: `false`)_
- `--slack-bot-token=TOKENS`: Comma-separated Slack bot tokens (`xoxb-...`), one per workspace the agent serves _(Default: *unset*)_
- `--slack-app-token=TOKEN`: Slack socket-mode app-level token (`xapp-...`) _(Default: *unset*)_
- `--slack-allowed-users=USERS`: Comma-separated Slack member IDs (`U0123ABCD`, not emails) allowed to reach the agent; empty allows everyone _(Default: *unset*)_
- `--slack-home-channel=CHANNEL`: Slack channel ID for unsolicited alerts/messages (e.g. `C01234567`) _(Default: *unset*)_
- `--slack-home-channel-name=NAME`: Display name of that channel (e.g. `#gke-alerts`) _(Default: *unset*)_
- `--google-chat-home-channel=SPACE`: Google Chat space (`spaces/<id>`) for unsolicited alerts and reports; a proactive post with no home channel is refused and kept for a digest, or goes to Slack when Slack is on too (`HomeChannelUnset`) _(Default: *unset*)_
- `--google-chat-home-channel-policy=POLICY`: `auto` or `manual`: whether the gateway learns the Google Chat home space from the first mention in a named space when no home channel is set _(Default: `auto`)_
- `--enable-stockout-investigator`: Investigate cluster-autoscaler scale-up failures and open remediation pull requests (or post read-only chat diagnostic reports when no GitOps repository is configured); also enables the Pub/Sub adapter. Recorded as `ENABLE_STOCKOUT_INVESTIGATOR` on a new `install.env`; later, turn it off in `install.env` _(Default: `false` (`--non-interactive`); interactive runs default `y` when a chat home channel is configured, else `n`)_
- `--enable-pubsub-platform`: Enable the Pub/Sub platform adapter on its own; `--enable-stockout-investigator` already implies it _(Default: `false`)_
- `--enable-gvisor=true|false`: Enable GKE Sandbox (gVisor) runtime isolation _(Default: `true`)_
- `--enable-hermes-dashboard=true|false`: Enable the Hermes Web UI on port 9119 _(Default: `false`)_
- `--enable-web-console=true|false`: Deploy the web console, a browser page for the agent reached by `kubectl port-forward`, and through the install's ingress gateway when the Helm values set `webConsole.gateway`: chat threads, event triage and scheduled checks, and usage. Requires NetworkPolicy enforcement (cannot be combined with `--accept-no-network-policy`) _(Default: `false`)_
- `--enable-gke-backup-plan=true|false`: Provision a GKE Backup Plan for the cluster _(Default: `false`)_
- `--migrate-node-pools`: Authorize migrating legacy GCE metadata server node pools to `GKE_METADATA` (recreates those nodes, restarts their workloads). Without it such a cluster is refused unchanged. The cluster's owner decides; never pass it unasked _(Default: `false`)_
- `--enable-network-policy`: Authorize enabling the legacy Calico NetworkPolicy addon on an existing Standard cluster without Dataplane V2 (may recreate nodes). One of two answers (or the only answer when `--enable-web-console` is enabled); with neither the cluster is refused unchanged. The owner decides; never pass it unasked _(Default: `false`)_
- `--accept-no-network-policy`: The other answer (unavailable when `--enable-web-console` is enabled): install without modifying the cluster. Every NetworkPolicy kube-agents ships is then inert, the agent sandbox's included; recorded in the report and on the `PlatformAgent`. The owner decides; never pass it unasked _(Default: `false`)_
- `--memory=MODE`: Long-term agent memory engine: `file` | `hindsight` | `off` _(Default: `file`)_
- `-h, --help, -?`: Output CLI usage banner and parameter details _(Default: `N/A`)_
