# Installer Helper Scripts

The install engine is Terraform + Helm: `terraform/examples/full-install` driven through
its `lifecycle.sh`, with the repository-root `install.sh` / `uninstall.sh` / `upgrade.sh`
as the front doors. This directory holds the helpers those front doors (and the dev
tooling) share.

These lived under `k8s-operator/scripts/` until they moved here. That was the address of
the fourteen numbered `provision_*.sh` scripts #748 deleted when Terraform + Helm became
the only engine, and the helpers stayed behind at it — serving three repository-root
scripts from inside the Go operator's directory, which is not where anyone looks for
them. `vars.sh` was the piece of that residue #1081 noticed first.

## Shared defaults live in `installer_common.sh`

`installer_common.sh` is where every installer front-end picks up the values it must
agree on; it reads them from [`install.defaults.env`](../../install.defaults.env) and
declares none itself. `install.sh`, `uninstall.sh`, and `upgrade.sh` source it rather than keeping
their own copies:

| Symbol                                                                    | What it fixes                                                                                                                                          |
| ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `DEFAULT_CLUSTER_NAME`                                                    | GKE cluster name (`platform-agent-host`)                                                                                                               |
| `DEFAULT_REGION`                                                          | GCP region (`us-central1`)                                                                                                                             |
| `DEFAULT_CLUSTER_MODE`                                                    | Shape a fresh install creates (`autopilot`); a live cluster's probed shape always wins                                                                 |
| `DEFAULT_PLATFORM_AGENT_STORAGE_SIZE`                                     | The data volume size (`50Gi`), the operator's default; it renders no `spec.storage`                                                                    |
| `DEFAULT_PLATFORM_AGENT_SIZING_PROFILE`                                   | The runtime sizing preset (`auto`), wired to `spec.deployment.sizingProfile`                                                                           |
| `DEFAULT_VERTEX_LOCATION`                                                 | Vertex AI serving location (`global`)                                                                                                                  |
| `DEFAULT_VERTEX_MANAGE_SERVING_PROJECT`                                   | Enable the API and grant the gateway's role in the serving project (`true`)                                                                            |
| `DEFAULT_CHAT_MANAGE_PROJECT`                                             | Enable the Chat/Workspace Add-ons/Pub/Sub APIs and provision the Pub/Sub topic, subscription, and Chat service account in the Chat project (`true`)    |
| `DEFAULT_MODEL_PROVIDER`                                                  | Model provider (`gemini`)                                                                                                                              |
| `DEFAULT_MODEL_GEMINI` / `_OPENAI` / `_ANTHROPIC`                         | The model each provider serves by default; the chart's `_helpers.tpl` mirrors them                                                                     |
| `DEFAULT_MODEL_MAX_TOKENS`                                                | Output tokens the gateway asks for on a request that names none (`0`: no `max_tokens`)                                                                 |
| `DEFAULT_LITELLM_REDACTION_ENABLED` / `_IP_ACTION`                        | Gateway redaction (empty: the chart default, on) and what it does with IP literals (empty: left alone, but pseudonymised under an explicit `true`)     |
| `DEFAULT_LITELLM_BUDGET_USD` / `_PERIOD`                                  | The gateway's spend ceiling (`0`: none) and its window (`1d`); `install.env` only                                                                      |
| `DEFAULT_GEMINI_API_KEY_SECRET_NAME`                                      | Secret Manager secret a Gemini key is read from when none is given (`gemini-api-key`)                                                                  |
| `DEFAULT_NAMESPACE`                                                       | Kubernetes namespace of the release (`kubeagents-system`)                                                                                              |
| `DEFAULT_PLATFORM_AGENT_GSA_NAME`                                         | The agent's GCP service account id (`kubeagents-platform-gsa`); one name per project                                                                   |
| `DEFAULT_GITHUB_MINTER_GSA_NAME`                                          | Existing installs' minter GSA (`kubeagents-github-minter-gsa`); see below                                                                              |
| `DEFAULT_GITHUB_MINTER_KSA_NAME`                                          | Existing installs' minter KSA (`kubeagents-github-minter`); see below                                                                                  |
| `DEFAULT_LITELLM_GSA_NAME`                                                | The gateway's Vertex AI service account id (`kubeagents-litellm-gsa`); one per project                                                                 |
| `DEFAULT_CHAT_GSA_NAME`                                                   | The cross-project Google Chat service account id (`kubeagents-chat-gsa`); one per Chat project                                                         |
| `DEFAULT_GKE_DB_KMS_KEYRING`                                              | Cloud KMS key ring for GKE database encryption (`platform-agent-keyring`)                                                                              |
| `DEFAULT_GKE_DB_KMS_KEY`                                                  | Cloud KMS key for GKE database encryption (`k8s-secret-encryption-key`)                                                                                |
| `DEFAULT_ENABLE_PUBSUB_PLATFORM` / `DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR` | The optional AgentPlugins (`false`; interactive `install.sh` prompts for the stockout investigator and defaults `y` with an enabled chat home channel) |
| `DEFAULT_ENABLE_CALENDAR_MODE_ADVICE`                                     | The one-permission `compute.advice.calendarMode` custom role (`false`)                                                                                 |
| `DEFAULT_ENABLE_DRIFT_DETECTOR`                                           | Out-of-band change detection: the audit-log ingress and its consumer (`true`)                                                                          |
| `DEFAULT_KUBE_AGENTS_STATE_BUCKET`                                        | The `KUBE_AGENTS_STATE_BUCKET` sentinel (`auto`) that derives the state bucket                                                                         |
| `DEFAULT_TF_STATE_BUCKET_SUFFIX` / `DEFAULT_TF_STATE_PREFIX_ROOT`         | The derived bucket `<PROJECT_ID><suffix>` and prefix `<root>/<CLUSTER_NAME>`                                                                           |
| `DEFAULT_REGISTRY_PREFIX`                                                 | Container registry prefix                                                                                                                              |
| `default_model_for_provider <provider>`                                   | The default model for a provider                                                                                                                       |
| `is_table_model_provider <provider>`                                      | The providers with a menu entry (`openai_compatible` and `sap` included)                                                                               |
| `is_valid_model_provider <provider>`                                      | Those, or any other LiteLLM provider slug (`^[a-z][a-z0-9_]*$`)                                                                                        |
| `validate_openai_compatible_inputs <provider> …`                          | The `openai_compatible` values the chart or the operator would refuse                                                                                  |
| `validate_model_provider_inputs <provider> <model>`                       | A slug outside the menu needs `MODEL_DEFAULT_NAME`                                                                                                     |
| `validate_litellm_env_secret_name <name>`                                 | `LITELLM_ENV_SECRET_NAME`: a Kubernetes Secret name, or empty                                                                                          |
| `is_valid_permission_set <set>`                                           | Accepted GCP IAM permission sets: `read-only`, `custom`                                                                                                |
| `require_supported_permission_set <set>`                                  | The same check, reporting why a rejected value is rejected                                                                                             |
| `is_valid_cluster_mode <mode>`                                            | Accepted cluster shapes: `autopilot`, `standard`                                                                                                       |
| `derive_kms_location <region>`                                            | Region for Cloud KMS (strips a zone suffix)                                                                                                            |
| `derive_chat_sub_name [topic] [sub]`                                      | Derive Google Chat Pub/Sub subscription (`<topic>-sub`) when topic is custom                                                                           |
| `tf_state_chat_subscription_name`                                         | The subscription name managed by module.chat_pubsub, or empty                                                                                          |
| `tf_state_bucket` / `tf_state_prefix`                                     | Where the install's Terraform state lives in GCS                                                                                                       |
| `kms_key_enabled_version <key> <ring> <location> <project>`               | The minter key's first ENABLED version, or nothing; one probe for three callers                                                                        |
| `tf_state_has_cluster`                                                    | Whether that state manages THIS cluster (project, location and name all match)                                                                         |
| `check_service_account_ownership`                                         | Refuses an apply that would 409 on a service account another install owns                                                                              |
| `minter_name_defaults <project> <cluster>`                                | The minter's names: its state's, else derived from the cluster                                                                                         |
| `write_tfvars_from_state <dest> [tag]`                                    | The `terraform.tfvars` generator (reads the loaded `install.env` variable set)                                                                         |
| `read_platform_agent_install_state [namespace]`                           | The CR and release reads the scope check makes                                                                                                         |
| `note_ignored_platform_agent_mode_key <file>`                             | Says once that a `PLATFORM_AGENT_MODE` the file still assigns is not read                                                                              |

**The token minter's names.** A new install gets a key ring, key, GSA and KSA named after its cluster (`<cluster>-minter-keyring`, `<cluster>-minter-key`, `<cluster>-minter`, `<cluster>-github-minter`, from `minter_derived_names`). An install whose state already holds a minter keeps those names, because a KMS key can't be deleted and renaming one plans a replacement; its KSA is the one its Workload Identity binding names. A name set in `install.env` (`KMS_KEYRING`, `KMS_KEY`, `GITHUB_MINTER_GSA_NAME`, `GITHUB_MINTER_KSA_NAME`) always wins. A per-install KSA stops installs in one project acting as each other's minter by accident; the project is still the trust boundary (see the [github-minter module](../../terraform/modules/github-minter/README.md#trust-between-installs-in-one-project)). `lifecycle.sh` refuses to adopt a minter key ring or key that another install's owner labels claim, unless `MINTER_SHARED_KEY` names it as `<keyring>/<key>`. A key with no owner labels is adopted as this install's own, and labelled, only when its names were given explicitly (`KMS_KEYRING` and `KMS_KEY`, from `install.env`, the environment or the flags); labels win over a name. The project-wide default names don't count when `install.env` records them, since a file from before per-install names records them whether or not the install ran a minter. A GitHub environment's rebuild passes them in the environment (`scripts/release/minter_environment_names.sh`), so it adopts the environment's own key.

The values themselves live in [`install.defaults.env`](../../install.defaults.env) at the
repository root, which `installer_common.sh` sources. That file does one job and holds
nothing else: every default an install gets for saying nothing, and no configuration.
Change a default there and every front door follows. Do **not** restate one in
`install.sh`, in a chart, in a `${VAR:-value}` at a point of use, or in prose — link to
this table instead. A second copy of a default is how the installer's permission-set
default once disagreed with the provisioner's. One case is not a copy and stays: a
fallback that deliberately differs from the fresh-install default because it reads an
install that already exists: `ENABLE_GVISOR`, which `resolve_existing_install_gvisor` reads
from the live install for both the control panel and `write_tfvars_from_state`. The argument
is beside it.

It is sourced **without** `set -a`, unlike `install.env`: these are the project's
defaults, not the install's configuration, so they stay shell variables rather than
entering the environment Terraform and the agent see.

`terraform/examples/full-install/lifecycle.sh` sources the same file. It never sees
`install.env` — it reads its inputs from the generated `terraform.tfvars` — but it has
to agree with the front doors on where the state lives and on the agent GSA's default
name, and reading those from the one file is what makes a hand-driven run and an
installer-driven one name the same objects.

`installer_common.sh` does declare constants of its own, and the distinction is the
point: the Helm release name, the LiteLLM, operator and agent Deployment names, the
agent container and Hermes profile inside that Deployment's pod, the
`platform-agent-secrets` Secret, and the sandbox StatefulSet, credential-proxy
Deployment and authorized-keys Secret the operator derives from the agent's name are
the chart's and the operator's fixed names, which no `install.env` key can change, so
they are `readonly` constants there (`KUBE_AGENTS_HELM_RELEASE`,
`KUBE_AGENTS_OPERATOR_DEPLOYMENT`, `PLATFORM_AGENT_DEPLOYMENT`,
`PLATFORM_AGENT_CONTAINER`, `PLATFORM_AGENT_HERMES_PROFILE`, `PLATFORM_AGENT_SECRET`,
`LITELLM_DEPLOYMENT`, `PLATFORM_AGENT_SHELL_STATEFULSET`,
`PLATFORM_AGENT_CREDENTIAL_PROXY_DEPLOYMENT`, `PLATFORM_AGENT_SHELL_AUTHORIZED_KEYS_SECRET`)
rather than defaults an install could override. So are the Helm timeouts
(`HELM_OPERATION_TIMEOUT`, `HELM_LOCK_POLL_INTERVAL`, `HELM_ROLLBACK_TIMEOUT`, each
overridable from the environment for one run) and `IMAGE_TAG_FALLBACK`, which only a
direct caller of the generator reaches because every front door rejects `latest`.
Three things a front door needs before it has a checkout to read anything from — the
clone URL, the clone directory and the Minty CLI tag — are named at the top of the
front door that needs them, and `tests/test_install_script.py` pins the URL equal
across the three.

## The install configuration: `install.env`

An install has one hand-authored input and one derived artifact, and the difference
between them is the whole model.

**`<repo>/install.env`** (git-ignored, `chmod 600`, from the checked-in
`install.env.example`) is the input. Every front door loads it — `install.sh` before its
parameter block, `upgrade.sh` and `uninstall.sh` through `load_install_env`, the Day-2
menu, and `common.sh`'s `load_state` for the dev scripts — with `set -a` so the values
reach `write_tfvars_from_state` and the `TF_VAR_*` handoff, both of which read the
environment. Order of authority is **flag, then file, then an exported variable, then
the defaults above** — `set -a` sourcing means a key the file carries overwrites an
export of the same name, so a flag is what overrides a recorded value for one run. The chat
flags are the exception: on an existing file they are held to it, as described below.
One key ignores the environment in every front door: `install.sh`, `upgrade.sh`, and
`uninstall.sh` clear a shell-exported `NAMESPACE` before reading the file, because kubectl
tooling exports that name and the value now reaches the Helm release's namespace. The file
and `--agent-namespace` are the two routes in (`common.sh`'s `load_state` clears it the
same way). `upgrade.sh` and `uninstall.sh` also clear shell-exported `PROJECT_ID`,
`CLUSTER_NAME`, and `REGION` before reading `install.env`, so ambient GCP exports in the
caller's shell cannot steer a Day-2 run at a different cluster or be mistaken for keys
recorded in `install.env` — pass `--gcp-project-id`, `--gke-cluster-name`, and `--gcp-region`
when `install.env` omits them (or when tearing down a pre-`install.env` install); when both
a flag and `install.env` name a coordinate and disagree, `upgrade.sh` and `uninstall.sh`
refuse rather than mixing two installs' settings.
`KUBE_AGENTS_INSTALL_ENV` points at a different path, which is how CI renders one from
its own variables rather than keeping install state on an ephemeral runner.

Which file that is, for a front door that has to go and find one: `KUBE_AGENTS_INSTALL_ENV`
first, then the checkout the run's own sources came from, then the working directory,
and last — when `install.sh`, `upgrade.sh`, or `uninstall.sh` runs from outside a
checkout (such as the release-pinned one-liner, which has no checkout of its own) — the install
checkout in `$HOME/kube-agents`. A checkout run of any of the three front doors never falls
through to `$HOME/kube-agents`, and on a piped run `$HOME/kube-agents` is last rather than first
so that a workstation managing two installs acts on the one whose directory the operator is
standing in, not whichever one that shared checkout belongs to. The one additional gate on
`uninstall.sh` is `--source-ref`: because that handover exists to tear down an older release
(and pre-`0.4.0` installs wrote no `install.env`), a file found only at
`$HOME/kube-agents/install.env` is skipped unless all three of `--gcp-project-id`,
`--gke-cluster-name`, and `--gcp-region` are given on the command line and match it.

`install.sh` reads it and writes to it only in these cases. The last three happen only when a run
commits (the apply, or the `--generate-only` handoff; never a declined run or `--dry-run`):

- it creates one at the end of a first install, when there is nothing there;
- it appends a chat key the file lacks, under the rule below;
- it appends `TF_VAR_sizing_profile=fleet` when a fresh Standard cluster install with 25 or more
  visible clusters selects fleet node pools and the existing file lacks `TF_VAR_sizing_profile`;
- it records the GitOps keys described under [The GitOps forge](#the-gitops-forge): the forge
  keys when the run applies a different forge (apply only), and `GITOPS_ORG`, `GITOPS_REPO` and
  `GITHUB_APP_ID` when one is missing or this run applies a different value (that line only).

Every other line, and the file's comments and ordering, are left as written. The Day-2 menu's
"Save & Apply" is the path that edits any key, one at a time. That
asymmetry is deliberate: a file the documentation tells you to edit and the next run
overwrites is what made the old `vars.sh` confusing.

The chat flags are held to the file rather than overriding it for one run, because
`upgrade.sh` renders the chat integrations from the file alone and takes none of them, so a
one-run override would be undone by the next full upgrade without a word. They are
`--enable-slack`, `--enable-google-chat`, `--slack-allowed-users`, `--slack-home-channel`,
`--slack-home-channel-name`, `--slack-home-channel-policy`, `--google-chat-allowed-users`,
`--google-chat-home-channel`, `--google-chat-home-channel-policy`,
`--google-chat-mode`, `--chat-topic-name`, `--slack-bot-token` and `--slack-app-token`.
Against an existing `install.env`, a flag that disagrees with the key the file assigns is
refused before anything is applied, naming the file and the key: edit the key (or, for
`GOOGLE_CHAT_ENABLED` and the Google Chat allowlist and home channel, use the Day-2 menu) and
re-run without the flag. A home channel changed this way does not replace one that `/sethome` or
the install's first chat message already set; run `/sethome` in the new channel instead. The menu is not offered for the topic, which it does not ask about, or
for `SLACK_ENABLED`, which it turns on without asking for the tokens; to turn Slack on, set the
key and re-run with `--slack-bot-token` and `--slack-app-token`. A key with a default (the toggles, the topic, the Chat mode) that
the file sets empty counts as that default, and the two allowlists compare as the lists they
render to, so `a,b` and `a, b` agree. `--chat-topic-name=` and `--google-chat-mode=` given an
empty value are refused, as an empty toggle is, rather than read as the default, and a
`--google-chat-mode` other than `default` or `debug` is refused before the file is consulted. An
empty `--slack-bot-token=` or `--slack-app-token=` is no value, as an empty recorded token is: it
is not compared, and the token is recovered from the live Secret. `--chat-sub-name` is not held: on a running install the
subscription name comes from Terraform state, ahead of both the flag and the file. A flag
whose key the file does not assign at all is appended to the file with the value the run
applies, as the last step before the apply or the `--generate-only` (or `g`) handoff, so a run
refused, declined or failed before the apply, and a `--dry-run`, leave the file as it was; an apply that
then fails has recorded what it was applying. Answering `n` at the step-11 confirmation records
nothing, since it is as often a decline as a hand-off: it prints the `KEY=value` lines it did not
record (never a token), for an operator who goes on to run `lifecycle.sh apply` by hand to add
first, so a later `upgrade.sh` renders what they applied. A toggle recorded `true` brings the settings of
its integration the file also lacks, with the values the run applied: `SLACK_ALLOWED_USERS`,
`SLACK_HOME_CHANNEL`, `SLACK_HOME_CHANNEL_NAME` and `SLACK_HOME_CHANNEL_POLICY` for Slack; `ALLOWED_USERS`,
`CHAT_TOPIC_NAME`, `GOOGLE_CHAT_HOME_CHANNEL`, `GOOGLE_CHAT_HOME_CHANNEL_POLICY` and `GOOGLE_CHAT_MODE` for Google Chat. The
toggle is written after them, so a record cut short leaves the settings with the integration
off, never the integration on without its allowlist. Otherwise
an allowlist given at the prompt or as an export would be left out, and the next upgrade would
render the integration on with an empty allowlist, which admits everyone. A chat-less install's
file records both allowlists empty, and `install.sh` does not change a key the file assigns, so to
turn an integration on later, set its allowlist in the file beside the toggle. A file the run cannot write is refused up front
when there is a key to record. This is the one write
`install.sh` makes to a file it did not create, and only of keys the file lacks. A flag that
agrees changes nothing. The Slack tokens are never appended: their home is the live
`platform-agent-secrets` Secret, which `write_tfvars_from_state` recovers them from on every
later run, and `PERSIST_SECRETS_ON_DISK=false` keeps them out of every file. A token the file
does carry is still held to it. A file `install.sh` wrote assigns every one of these keys but
the tokens, so on it a chat flag is either refused or a no-op. A file CI renders leaves out a
key whose variable is empty, and the provisioning script derives each chat flag from the
variable that renders its key (the Google Chat allowlist flag also reads
`GOOGLE_CHAT_ALLOWED_USERS` first, which no workflow sets), so on a runner a flag either agrees
with the rendered key or is appended to the runner's copy, which goes when the runner does. The `--menu` route refuses the chat flags; it
edits the keys on its own screens.

`SLACK_HOME_CHANNEL_POLICY` (`--slack-home-channel-policy`) is `auto` (the default, also empty) or
`manual`, and renders `spec.integration.slack.homeChannelPolicy` on the PlatformAgent; the
[CRD reference](../../docs/site/src/content/docs/operator/platformagent-crd.md#specintegration)
describes the field. The interview does not ask for it: the field is an opt-out, set in the
file by the few installs that want it. `write_tfvars_from_state` refuses any other spelling before
a file is written, on every route, because the CRD accepts only those two. A shell export of the
key, like an export of any Slack key, is read only when the file does not assign it: a first
`install.sh` run records it in the `install.env` it writes, and `upgrade.sh` applies it for that
run alone. A
full or operator `upgrade.sh` applies the CRDs before the chart; a `lifecycle.sh apply` run by hand
after `--generate-only` does not, so on an install whose CRD predates the field apply
`charts/kube-agents/crds/` first, or the chart refuses the value with a message that says so.
`GOOGLE_CHAT_HOME_CHANNEL_POLICY` (`--google-chat-home-channel-policy`) is the same key for
`spec.integration.googleChat.homeChannelPolicy`, on the same terms throughout.

**`terraform/examples/full-install/terraform.tfvars`** is the derived artifact,
regenerated on every run from the loaded environment. Nobody edits it.

**`<repo>/install.defaults.env`** is checked in and holds the defaults, nothing else. It
is not configuration and not something an operator edits per install; it is where this
project decides what an install gets for saying nothing. Full precedence:

```
install.defaults.env  →  an exported environment variable  →  install.env  →  a command-line flag
```

That precedence has a sharp edge on an install that already exists. A key missing from
`install.env` is not "leave it as it is": it resolves to the default, the default is written
into `terraform.tfvars`, and `upgrade.sh --upgrade-mode=full` then plans the destruction of
whatever the default does not mention. `ENABLE_GVISOR` is the exception: absent, it is read
from the live install (the Terraform state's gVisor pool or the release's runtimeClassName,
then the cluster's node pools; Autopilot with no state keeps the sandbox), and `lifecycle.sh`
refuses an apply that would destroy a gVisor pool unless `KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true`
(`upgrade.sh --allow-node-pool-destroy`) confirms it; `MEMORY` absent falls back to `file` unless
`write_tfvars_from_state` finds a live Hindsight deployment (`hindsight-postgresql` or
`hindsight-api`) on the target cluster, in which case `kube_agents_memory` is preserved
(`--memory=file` or `MEMORY=file` is required to tear it down);
`ENABLE_GKE_BACKUP_PLAN` absent destroys the backup plan; `ENABLE_CALENDAR_MODE_ADVICE` absent
deletes the calendar-mode advice custom role and its binding; `ENABLE_STOCKOUT_INVESTIGATOR`
absent destroys the stockout log sink, its alerts topic and subscription, and their IAM
grants; `ENABLE_PUBSUB_PLATFORM` absent removes
the adapter plugin from the release (the
composition owns no Pub/Sub resource for it alone); `GOOGLE_CHAT_ENABLED` absent removes the
Chat topic and subscription; `PLATFORM_AGENT_PERMISSION_SET` absent falls back to `read-only`
and drops the custom roles; `SCOPE_PROJECTS`, `SCOPE_FOLDERS`, `SCOPE_ORGANIZATIONS`,
`SCOPE_SHARED_VPC_HOSTS` or `SCOPE_METRICS_SCOPES` absent
renders an empty list for it in the scope block, which revokes the read roles in every project,
folder, organisation or selector member it named and retires those projects' Cluster Agent profiles over the
reconcile's next two clean runs; `SCOPE_MAX_PROJECTS` absent writes no cap, so the default of 100
returns and the projects past it read `over-cap` (or the plan is refused, while a selector is declared);
`SCOPED_SA_POOL_ENABLED` absent disarms the scoped service account pool, deleting its accounts
and putting the broker back on the agent's own identity.
The file `install.sh` writes at the end of a first install carries every one of these, so
the hazard is a hand edit that deletes a line rather than setting it to `false`. Run
`./upgrade.sh --plan` before a full upgrade and read any `destroy` line as missing
configuration first and real drift second.

`ENABLE_DRIFT_DETECTOR` has the same sharp edge pointing the other way, because its absence
provisions rather than destroys. Two things have to hold for that, and most keys fail one of
them: `write_tfvars_from_state` has to resolve the key against `install.defaults.env` rather
than against a literal `false`, and the default there has to be `true`. `ENABLE_GVISOR` is
outside the rule: it reads the live install instead of any default (above). `ENABLE_GKE_BACKUP_PLAN`,
`ENABLE_PUBSUB_PLATFORM`, `ENABLE_STOCKOUT_INVESTIGATOR` and `ENABLE_CALENDAR_MODE_ADVICE` clear the first and fail the
second (`install.sh` still warns when a run passes `--enable-stockout-investigator` or answers the interactive prompt with `ENABLE_STOCKOUT_INVESTIGATOR=true` over an `install.env` that omits or disagrees with it). `VERTEX_MANAGE_SERVING_PROJECT` and `CHAT_MANAGE_PROJECT` are the only other keys where both hold: absent, `VERTEX_MANAGE_SERVING_PROJECT`
re-enables `aiplatform.googleapis.com` and re-grants `roles/aiplatform.user` in the serving
project, and `CHAT_MANAGE_PROJECT` (when `GOOGLE_CHAT_ENABLED` is `true`) enables the Chat, Workspace Add-ons and Pub/Sub APIs and provisions the Pub/Sub topic, subscription and (when `CHAT_PROJECT_ID` differs from `PROJECT_ID`) the dedicated Chat service account in the Chat project. A full
upgrade over an `install.env` written before the key existed adds the Log Router sink,
Pub/Sub topic and subscription that carry the project's, and each scoped project's, GKE audit records, and starts the
detector that reads them. That is intended — running an installer is the consent — but it
means opting out has to be a `ENABLE_DRIFT_DETECTOR=false` line in the file. Only the run
that creates `install.env` records the flag it was passed; over a file that is already
there, a `--enable-drift-detector=false` applies to the run it is passed to and is recorded
nowhere, so the next run resolves the default again, and `upgrade.sh` accepts no such flag
at all. `install.sh` warns when you pass that flag over a file that does not carry the line;
an exported `ENABLE_DRIFT_DETECTOR=false` is just as unrecorded and currently warns about
nothing, so the file is the only opt-out that survives the shell it was typed in.
Setting it to `false` is still the one boolean `write_tfvars_from_state` omits rather than
writing, so an install carrying a `TF_VAR_enable_drift_pubsub=true` line keeps its ingress
and only loses the detector — a written `false` would outrank that line and take the sinks,
topic and subscription with it, up to 31 days of retained messages included.

`MEMORY` is the only one of the keys above that the generator goes and asks the cluster
about, because it is the only one whose default deletes data rather than infrastructure
Terraform can build again. That probe has three outcomes, not two. Found and confirmed
absent behave as above; the third is "could not ask" — no `kubectl`, a context pointing at
another cluster, an expired credential, a timeout — and there `install.sh` and `upgrade.sh`
stop and say so rather than read silence as "no Hindsight here". Answer the question
instead: record `MEMORY=hindsight|file|off` in `install.env` (`install.sh` also takes
`--memory=`, and `MEMORY=…` in the environment answers for one run), or restore access to
the cluster and re-run. The recording is named first because `upgrade.sh` has no `--memory`
flag and would answer it with `Unknown parameter`. `uninstall.sh` does not stop, because a
teardown removes the store either way and an install has to keep a working way to remove
itself.

Loading the input first is also what fixes non-interactive re-runs (#1060). Every
`PARAM_X="${VAR:-}"` seed already knew how to inherit from the environment; giving it a
file to inherit from makes inheritance the default path rather than something each flag
has to remember, so the next flag added inherits too.

A key added to `install.env` also needs a row in the Upgrade page's
[Recovering `install.env`](../../docs/site/src/content/docs/install/upgrade.md#recovering-installenv)
tables. They map each key back from a live install for an operator who lost the file.

### What is deliberately not in it

Derived values are recomputed every run rather than stored, because a stored copy can
only disagree with the live answer. `PROJECT_NUMBER` comes from `gcloud projects
describe` and `KMS_LOCATION` from `derive_kms_location`. `create_cluster` and the
**effective** `CLUSTER_MODE` come from `write_tfvars_from_state`'s own probe of the live
cluster. `NO_CONFIRM` describes an invocation, not an install, and comes from
`-y`/`--non-interactive`. The identity keys (`PLATFORM_AGENT_GSA_NAME`,
`GITHUB_MINTER_GSA_NAME`, `LITELLM_GSA_NAME`, `CHAT_GSA_NAME`, `GKE_DB_KMS_KEYRING`, `GKE_DB_KMS_KEY`) are
written into a new `install.env` only when the run set them — a default copied in
would freeze at that release, and a custom name that went missing would replace the
account — and `NAMESPACE` is never copied in from the environment.

`CLUSTER_MODE` in `install.env` therefore supplies one thing: the shape of a cluster that
does not exist yet. Whenever the probe finds a cluster, that cluster's own shape wins and
the configured value is discarded — which is what stops a hand-written
`CLUSTER_MODE=standard` against a live Autopilot cluster from taking its resource count
to 0 and turning the next apply into a replacement. Nothing writes the probe's answer
back, so the file never becomes an input and an output at once.

A GitHub Enterprise Server forge is not in it either: no key selects one, and `install.sh`
writes only the github.com spelling of a GitHub forge. A GitOps repository on a GitHub
Enterprise Server is installed through the composition, with the forge in its
`extra_helm_values`: see
[GitHub Enterprise Server in INSTALL.md](../../INSTALL.md#github-enterprise-server).

### Credentials

`PERSIST_SECRETS_ON_DISK=false` keeps them out of every file the installer writes: the
generator omits them from `terraform.tfvars` and exports them as `TF_VAR_*` for the apply
instead, and later runs recover them from the live `platform-agent-secrets` Secret, through
this install's own kube context, whenever the cluster exists. A read that fails
stops `install.sh` and `upgrade.sh` rather than write the keys empty. `API_SERVER_KEY` is generated
once, when the configuration carries none and none can be recovered — not on every run,
which used to replace the Secret and restart every pod holding it.

After each fetch of the cluster's credentials, `install.sh`, `upgrade.sh` and `uninstall.sh`
run `isolate_kubeconfig`, which copies this install's context into a private kubeconfig (mode
0600, removed on exit) and points `KUBECONFIG` at it for the rest of the run, so switching the
shared kubeconfig's context mid-run cannot send the run's `kubectl` or `helm` calls to another
cluster. `upgrade.sh` stops when the context is missing after the fetch. An `upgrade.sh` run
whose target revision predates the helper warns and follows the current context instead.

### The GitOps forge

`GITOPS_FORGE` is `github` (the default), `gitlab`, `bitbucket` (Bitbucket Cloud) or
`bitbucket-datacenter`. A github.com install records none of the
forge keys. A GitHub Enterprise Server install (`--gitops-host` with the github forge) records
these keys, beside `GITOPS_ORG`, `GITOPS_REPO` and `GITHUB_APP_ID`, which name the repository and
the App on the instance:

| Key                | Value                                                                                                        |
| ------------------ | ------------------------------------------------------------------------------------------------------------ |
| `GITOPS_FORGE`     | `github`                                                                                                     |
| `GITOPS_HOST`      | The instance's hostname                                                                                      |
| `GITOPS_CA_SECRET` | The name of the Secret that holds a private CA (default `github-forge-ca`); set only with `--gitops-ca-file` |

`upgrade.sh` and `uninstall.sh` render the same forge from these keys. The generator writes
`gitops_host` and `github_ca_secret_name` into `terraform.tfvars`, and the composition declares the
github forge at that host. After the apply, `install.sh` writes the CA file into the Secret and
restarts the token minter, which reads the CA when it starts. `--gitops-host=github.com` switches the
install back to github.com and drops the three keys. The App and its KMS key belong to one GitHub
host: a switch between github.com and an instance needs the other host's App and a new KMS key
(`install.sh` refuses a change of host that keeps the recorded `GITHUB_APP_ID` or key), as
[Switch between github.com and a GitHub Enterprise Server](../../INSTALL.md#switch-between-githubcom-and-a-github-enterprise-server)
describes.

A GitLab install records these keys:

| Key                   | Value                                                                                                        |
| --------------------- | ------------------------------------------------------------------------------------------------------------ |
| `GITOPS_FORGE`        | `gitlab`                                                                                                     |
| `GITOPS_HOST`         | The self-managed instance's hostname; empty for gitlab.com                                                   |
| `GITOPS_REPO`         | The project's full path (`group/subgroup/project`)                                                           |
| `GITLAB_TOKEN_SECRET` | The name of the Secret that holds the token (default `gitlab-forge-token`)                                   |
| `GITOPS_CA_SECRET`    | The name of the Secret that holds a private CA (default `gitlab-forge-ca`); set only with `--gitops-ca-file` |

The token, and the paths of the token file and the CA file, are never recorded.
`GITLAB_TOKEN_FILE` and `GITOPS_CA_FILE` in the environment act like `--gitlab-token-file` and
`--gitops-ca-file` for one run, and are never recorded either. One difference: with gitlab.com as
the host, `install.sh` drops a `GITOPS_CA_FILE` from the environment, but refuses the flag. With
github.com, it refuses both.

`GITLAB_READ_TOKEN_FILE`, in `install.env` or the environment, is the optional path to a file that
holds a read-only GitLab token. The broker presents this token only to clone private context
repositories, never on a write. `install.sh` writes it into the `GITLAB_TOKEN_SECRET` Secret under
the key `read-token`, beside `token`, and does not record the path. Set it only for the run that
stores or replaces the read token, then remove it: a run with it set applies the file again, over a
token rotated since, and stops when the file is gone. A later run without the key keeps the stored
read token: the installer writes each key with its own server-side-apply field
manager, so the write-token apply never removes `read-token`. Use a GitLab project or group access
token with the Reporter role and only the `read_repository` scope, on the GitOps forge's host
(gitlab.com or self-managed). On GitHub, `install.sh` refuses the key.

A Bitbucket install, Cloud or Data Center, records the same keys as a GitLab install, plus one:

| Key                   | Value                                                                                                                             |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `GITOPS_FORGE`        | `bitbucket` or `bitbucket-datacenter`                                                                                             |
| `GITOPS_HOST`         | The Data Center instance's hostname; empty for Cloud                                                                              |
| `GITOPS_REPO`         | `workspace/repo-slug` (Cloud) or `PROJECTKEY/repo-slug` (Data Center)                                                             |
| `GITLAB_TOKEN_SECRET` | The name of the Secret that holds the token (default `bitbucket-forge-token`). The key keeps its GitLab name for every forge      |
| `GITOPS_CA_SECRET`    | Data Center only: the name of the Secret that holds a private CA (default `bitbucket-forge-ca`); set only with `--gitops-ca-file` |
| `GITOPS_IDENTITY`     | The account the token acts as (`--gitops-identity`): the account UUID for a Bitbucket Cloud access token. Recorded only when set  |

The neutral flags `--gitops-token-file` and `--gitops-token-secret` are the GitLab flags under new
names, and `GITOPS_TOKEN_FILE`, `GITOPS_TOKEN_SECRET` and `GITOPS_READ_TOKEN_FILE` in the
environment are aliases of the `GITLAB_*` variables. The generator writes `gitops_forge`,
`gitops_host`, `gitops_repo_path`, `gitops_token_secret_name`, and, when set,
`gitops_ca_secret_name` and `gitops_identity` into `terraform.tfvars`. A switch to another forge
drops a recorded identity, and a default token Secret name becomes the new forge's default. A
switch between two forges with a token (GitLab, Bitbucket Cloud, Bitbucket Data Center) does not
keep the recorded token Secret, which holds the old forge's token: the run must give
`--gitops-token-file` or `--gitops-token-secret`. Without one, a non-interactive run or a run with
no terminal stops, and an interactive run asks for the new token after the apply and stops if none
is entered. When the run keeps the recorded Secret without naming it with `--gitops-token-secret`, and gives no read token, the installer removes
the Secret's `read-token` key, which holds the old forge's read token. A switch to a forge with a
token drops the recorded `GITOPS_REPO` unless `--gitops-repo` gives it: a non-interactive run then
stops, and an interactive run asks. The installer records the old forge and its Secret as
`GITOPS_SWITCH_FROM_FORGE` and `GITOPS_SWITCH_FROM_SECRET` with the new forge, and removes them
only after the new token steps succeed, so a run that stops in between leaves the switch pending
for the next run. A Data Center host is asked for in an interactive run; a non-interactive run, or
a run with no terminal, needs `--gitops-host`.

- `install.sh` records these keys on a first install, and on a later run that goes on to the apply
  with a different forge, host, project or Secret name.
- A run that you decline, or that ends with `--generate-only`, does not change them in an existing
  file.
- A switch to GitLab drops `GITOPS_ORG`, `GITHUB_APP_ID` and `GITHUB_PEM_PATH`, and a recorded
  GitHub Enterprise Server host and CA Secret. A switch back to GitHub drops the GitLab keys.
- A run on GitHub that changes the GitHub host or the CA Secret rewrites `GITOPS_ORG`,
  `GITOPS_REPO`, `GITHUB_APP_ID`, `KMS_KEYRING` and `KMS_KEY` with the forge keys. It keeps
  `GITHUB_PEM_PATH` (the path, never the key): the path this run uses (from `--github-pem-path` or
  the PEM prompt), or else the recorded one. A move to another GitHub host does not keep the
  recorded path, because it is the old App's key: give the new App's key with
  `--github-pem-path`, or export `GITHUB_PEM_PATH` for the run when `install.env` records no
  path (a recorded line wins over the shell). A run that does not need the file (the KMS key already has an `ENABLED`
  version and the file is gone) records no path.
- Once `install.env` exists, `install.sh` ignores a `GITOPS_FORGE`, `GITOPS_HOST`,
  `GITLAB_TOKEN_SECRET` or `GITOPS_CA_SECRET` exported in the shell. Use the flags.

On GitHub with the token minter (`GITOPS_ORG`, `GITOPS_REPO` and `GITHUB_APP_ID` all set), a run
that goes on to the apply, or ends with the `--generate-only` handoff, records each of the three
the file lacks, and replaces one it records
with a different value (that line only). `upgrade.sh` renders from the file alone, so GitOps set
up with `--gitops-org`, `--gitops-repo` and `--github-app-id` would otherwise be rendered off by
the next full upgrade, which would destroy the minter's Cloud KMS key and service account. The
minter's names are recorded the same way (`KMS_KEYRING`, `KMS_KEY`, `GITHUB_MINTER_GSA_NAME`,
`GITHUB_MINTER_KSA_NAME`, and `MINTER_SHARED_KEY` when set), since a new install's are derived from its cluster. The PEM
path is never recorded. A declined run, or `--dry-run`, leaves the file as it was.

Each applying front door (`install.sh`, the Day-2 menu, a full `upgrade.sh`) also refuses an apply
that would render GitOps off while the minter is running, and prints the lines to set with the
live values filled in. A minter that this install did not make (one made by hand, by
`make deploy-github`, or by another Helm release: the `kube-agents` release record has
`githubMinter.enabled` false, the Deployment carries no Helm annotations for this release, and
the install's Terraform state holds no `module.github_minter`) is not something the apply removes, so the run does not ask for `GITHUB_APP_ID`. Over such a
minter, the run refuses when its `GITOPS_ORG`, `GITOPS_REPO` and `GITOPS_HOST` do not name the
PlatformAgent's live GitOps repository, or when it cannot read the PlatformAgent or that
repository, because the apply would take the repository out of the PlatformAgent or point it at
another one. It also refuses to render the chart's own minter over the other one, because Helm
does not take over objects it does not own: remove all of the other minter's objects first
(`make -C k8s-operator undeploy-github` with the same `GITHUB_MINTER_KSA_NAME` for the kustomize
path, and a `github-app-credentials` Secret made by hand), or set `GITHUB_APP_ID` empty (and, with
`install.sh`, give no `--github-app-id`). With no readable release record (a first install), these
cases get the checks above. `KUBE_AGENTS_REMOVE_GITOPS=true` skips all of these checks; the apply
then renders the repository that `GITOPS_ORG` and `GITOPS_REPO` name, or none when `GITOPS_ORG` is
empty. `install.sh --generate-only` is refused too, and removes the tfvars it
wrote, since its handoff is `lifecycle.sh apply`; `--plan` and `--dry-run` warn. A minter
Deployment that cannot be read is refused rather than read as absent. `KUBE_AGENTS_REMOVE_GITOPS=true`
in the environment removes GitOps on purpose. `GITHUB_APP_ID` must be the App's number (its
settings page, **General**, "App ID"); `install.sh`, the Day-2 menu and `upgrade.sh` (on a GitHub
install) refuse anything else.

### Projects, folders, organisations and selectors in scope

`SCOPE_PROJECTS`, `SCOPE_FOLDERS`, `SCOPE_ORGANIZATIONS`, `SCOPE_SHARED_VPC_HOSTS`,
`SCOPE_METRICS_SCOPES`, `SCOPE_MAX_PROJECTS`, `SCOPE_EXCLUDE_PROJECTS` and `SCOPE_EXCLUDE_CLUSTERS`
are the `PlatformAgent`'s `spec.scope`, declared once and reaching both halves of the install, and the drift ingress's list of projects to export, from
the same value: the generator renders them as the composition's `scope` object, the IAM module binds
the read roles in every project named, the read roles plus `roles/cloudasset.viewer` on every
folder and organisation named, and the read roles in every project a Shared VPC host or Metrics
Scope resolves to, and the chart renders the same object into the CR. The lists are space- or
comma-separated like every other list key; a folder or organisation is its bare numeric ID, and an
entry that is not one stops the run before `terraform.tfvars` is written; a Shared VPC host or
Metrics Scope is a project ID (the host's, or the scope's scoping project's); an excluded project
may be a shell-style glob; an excluded cluster is `project/location/cluster`, and an entry that
does not split into three parts stops the run the same way. The patterns, caps and repeats the CRD
enforces are checked by the module's variable validation, which fails the plan before any binding.
A folder or organisation also adds `cloudasset.googleapis.com` to the APIs the composition enables
in the host project, because the reconcile resolves a container's members through it; an install
that names explicit projects alone never enables it.

A Shared VPC host or a Metrics Scope inherits nothing, so the composition resolves it to projects
when Terraform plans (the `kube-agents-scope-resolver` module), with the same reads the reconcile
makes each run (the Compute API for a host's service projects, the Monitoring API for a scope's
monitored projects, Resource Manager to name each of those by ID) made with the google provider's
own token, and the IAM module binds the read roles in each and in the scoping project, and
`roles/compute.viewer` alone in a host not otherwise in scope, which the reconcile's lookups and the networking audit's Compute reads use. A
read that identity cannot make fails
the plan, before anything is applied, naming the selector, the status and the API's message: it
needs `compute.projects.get` on a host, to read the Metrics Scope in its scoping project with the
Monitoring API enabled there, and `resourcemanager.projects.get` on every monitored project; a
monitored project it cannot name is left out by naming its project number in
`SCOPE_EXCLUDE_PROJECTS`. That is why no shell preflight probes the two selectors' reads,
as `check_scope_container_access` probes a container's binding: the binding's failure lands inside the apply,
after the Asset API is enabled and some containers are bound, while a failed read lands in the plan
with nothing changed, `upgrade.sh --plan` included. The pool's listing of a container's members is
the exception that check probes too, while the pool is armed, because `install.sh` enables the
Asset API before that plan and a listing refused there would leave it enabled. The bindings themselves are the explicit
projects' case: a resolved project the applying identity cannot set IAM policy in fails inside the
apply, as a `SCOPE_PROJECTS` entry does, and no preflight probes either. The drift audit-log sink the
same apply creates in each `SCOPE_PROJECTS` entry is probed, by `check_scope_export_sink_access`
beside the container preflight and as the same identity: for each entry less the host, less an
exact or glob `SCOPE_EXCLUDE_PROJECTS` match and less `TF_VAR_drift_pubsub_source_exclude_projects`,
while the drift ingress is on (`ENABLE_DRIFT_DETECTOR`, or `TF_VAR_enable_drift_pubsub` on its own), it
asks the project whether the identity holds `logging.sinks.create`, and
refuses the apply naming every project that lacks it, the role that grants it
(`roles/logging.configWriter`) and the exclusion lever, because a sink that cannot be created fails
the apply at that project after the host's resources and the other projects' sinks have changed. It
warns on the routes the container preflight warns on. A denied project whose sink the install's
Terraform state already holds, live rather than tainted or deposed, is warned about rather than
refused when the identity can read it (`logging.sinks.get`, asked second), because an apply that
leaves the sink as it is needs only that read: that is how an install made by an owner is upgraded
by a narrower Day-2 identity; one that cannot read it either is refused, since the plan's read
fails. An apply that changes the sink (a release that moves its filter), recreates it or removes
it fails there all the same, since the roles that lack `logging.sinks.create` lack update and
delete too, so the warning says so per route: on `--plan` the plan that follows shows which this
apply is, and on an applying route, which goes ahead without a further prompt, the way to see first
is to stop and run `upgrade.sh --plan`. The state is read once, and only on a denial. A
selector's members are resolved in the
plan and are not probed; the project's number is read in the plan too, and its Logging service
agent's mint is left to the apply. What the selectors do not have is a container's
zero-touch onboarding: a service project attached, or a project added to the scope, after the last
full upgrade reads `denied` in the reconcile's snapshot until the next one binds it. An exclude
entry that names a Shared VPC service project by ID, or a monitored project by its project number,
keeps it out of the bindings, the one place an exclusion reaches IAM, because the member has no list
to be dropped from; a monitored project excluded by ID keeps its grant, which the reconcile's naming
call needs before the exclusion can match. The reads are billed to the management project and use
its `cloudresourcemanager` and `monitoring` APIs for a Metrics Scope and its `compute` API for a
Shared VPC host, which the composition enables in the apply that follows the plan, per selector.
So before an `install.sh` apply that carries a selector, `enable_scope_selector_apis` lists the
project's enabled APIs and enables whichever of the ones the declared selectors read is off, as
gcloud's active account, like the KMS enablement beside it: nothing is called when they are on, which is every re-run and Day-2 apply of an existing install, and a failure is a
warning, since the plan reports a disabled API with the same command as its remedy. The scoped
service account pool armed beside a folder or organisation (`SCOPED_SA_POOL_ENABLED` true with
`SCOPE_FOLDERS` or `SCOPE_ORGANIZATIONS` set) counts as a third selector kind there: the plan
lists the container's members for the pool through `cloudasset.googleapis.com`, so it is enabled
first the same way, with the pool's listing named as the reason. The
generate-only handoff prints the command above the apply, `install.sh --dry-run` skips its plan
with the command while an API a declared selector reads is off (a dry run enables nothing, and its plan would
otherwise be refused for a reason the real run does not have), and `upgrade.sh` does none of it,
because an existing install has them on. The reconcile lists at most `SCOPE_MAX_PROJECTS` projects (100 by default) of the resolved
set, the management project included, so a declaration whose management project, `SCOPE_PROJECTS`
and selector members together exceed that (once each, less an exact `SCOPE_EXCLUDE_PROJECTS` entry; a
project both in `SCOPE_PROJECTS` and excluded by its number stays counted, so drop it from `SCOPE_PROJECTS`)
is refused at plan rather than bound in full while a selector is declared or the cap is below its default (without a selector and at the default the count is the CRD's own, and such a plan is not refused for it), and a single selector past it is refused at its read.

The block is written on every run, empty lists included: an emptied `projects` list is the
declaration that drops projects, and a missing block would declare nothing, so removing a
project from `SCOPE_PROJECTS` and running `upgrade.sh --upgrade-mode=full` is how a project
leaves the scope. A file that lacks the keys declares an empty scope, like every absent key
(the list above). Only full mode applies the keys; `harness` and `operator` retags re-render
the release's recorded values and change nothing about the scope. `upgrade.sh`, `uninstall.sh`
and the Day-2 menu read the keys from `install.env` alone (`load_install_env` drops a value
inherited from the shell, as it does `NAMESPACE`, and `install.sh` does the same once an
`install.env` exists); `install.sh` also takes the `--scope-*` flags, and on a first install
the environment, and records them, and an empty `--scope-*=` is refused. A malformed
`SCOPE_EXCLUDE_CLUSTERS`, `SCOPE_FOLDERS`, `SCOPE_ORGANIZATIONS` or `SCOPE_MAX_PROJECTS` entry stops every front door but
`uninstall.sh`, retags included, until the line is fixed; there is no bypass. `SCOPE_MAX_PROJECTS` is
`spec.scope.maxProjects`, the most projects the reconcile lists per run (1 to 5000): empty, the
default, leaves the CRD's 100 in force and writes no `max_projects` into the scope block; a value
is rendered into the block, refused at plan time when the explicit projects and selector members
exceed it (while a selector is declared or the cap is below its default), and read by the live-scope
check as part of the declaration, so a cap set on the CR by
hand is reported like any hand edit until the key records it.

`SCOPED_SA_POOL_ENABLED` and `SCOPED_SA_POOL_MAX_ACCOUNTS` are the scoped service account pool,
derived from the same scope: with the switch on, the IAM module provisions one reader service
account in the management project per project the plan lists (the management project,
`SCOPE_PROJECTS` less an exact `SCOPE_EXCLUDE_PROJECTS` entry, each selector's members, and,
while the pool is armed, each declared folder's or organisation's members, which the plan lists
through the Asset API `enable_scope_selector_apis` turns on first and which get their accounts on
that apply; a project created under the container since lags to the next apply, while the
container-level grant and the reconcile's discovery of it stay zero-touch), and the chart renders the mapping into the CR as
`spec.security.scopedServiceAccountPool` with `enabled` set from the same key, so declaring
projects arms nothing on its own. Members carry the install's identity in their description
(`Pool member of <PLATFORM_AGENT_GSA_NAME> for projects/<id>`), and `check_service_account_ownership`
lists them by it before every apply, armed or not, so a member left by a lost state is refused
beside the agent's account rather than 409ing after the agent is deleted. The generator writes `scoped_pool_enabled` on every run, `false`
by default (a member holds no IAM grant yet, so an armed pool turns every cluster read into a
`Forbidden`), and `scoped_pool_max_accounts` only when the key is set: the bound on the pool, declared from the
management project's free service-account quota, 100 (GCP's default quota, not the headroom)
when unset, with a pool past it refused at plan. `install.sh` takes `--scoped-sa-pool-enabled[=BOOL]` and
`--scoped-sa-pool-max-accounts=N` and records them on a first install; a flag on a later run
applies for that run and warns that the next full upgrade regenerates from the file. A misspelt
switch, or a cap that is not a whole number of at least 1, stops every front door but
`uninstall.sh`, which exports the switch off and the cap empty before it regenerates, so a typo
cannot refuse a teardown.

`PLATFORM_AGENT_MODE` is read and ignored. It once chose the `PlatformAgent`'s `spec.mode`,
which picked between two component stacks; every install now runs the A2A stack (the NATS bus
and the A2A gateway in front of the agent), the generator writes no `platform_agent_mode`, and
the composition passes the chart no `platformAgent.mode`. An `install.env` that still assigns
the key, with any value or none, is loaded as before: `bootstrap_install_env` and
`load_install_env` unset the variable, and the run says once that the key is not read and may
be removed (`note_ignored_platform_agent_mode_key`). No front door refuses the file over it,
and `install.sh` takes no `--mode`. A release whose recorded values still carry
`platformAgent.mode` re-tags onto the chart as before: the chart keeps the key declared, and
ignored, in its schema for that reason.

`PLATFORM_AGENT_STORAGE_SIZE` is the `PlatformAgent`'s `spec.storage.size`, the size of the
agent's data claim and of the shell sandbox's. Empty takes `DEFAULT_PLATFORM_AGENT_STORAGE_SIZE`,
which equals the operator's own default. The generator writes `platform_agent_storage_size` on
every run, and the composition passes the chart nothing for the default, so the CR carries no
`storage` field. A first install records a value it inherits from the shell; after that, the file
is the only way in, because `bootstrap_install_env` and `load_install_env` drop an inherited
value: one run at a raised size followed by a run from a clean shell would drop the field again,
leaving the claims larger than the CR says. A value that is not a whole number of `Mi`, `Gi` or
`Ti` above zero and at most `64Ti` stops every front door but `uninstall.sh`, which exports it empty before it
regenerates.

`PLATFORM_AGENT_SIZING_PROFILE` is the `PlatformAgent`'s `spec.deployment.sizingProfile` preset
(`auto`, `small`, `medium`, or `fleet`). Empty takes `DEFAULT_PLATFORM_AGENT_SIZING_PROFILE`
(`auto`), which lets the operator step the credential proxy, `agent-api-auth` sidecar and
shell sandbox up as the fleet grows, under `ResourceQuota` and `LimitRange` admission checks
(the thresholds are the tier table in `docs/site/src/content/docs/deploy/fleet-sizing.md`).
Both `install.sh` (`--sizing-profile`; `--menu` refuses `--sizing-profile` and reads
`PLATFORM_AGENT_SIZING_PROFILE` from `install.env`) and `upgrade.sh` (`--sizing-profile` across
`--plan`, `full` and `harness`; `--upgrade-mode=operator` refuses `--sizing-profile`) validate it,
warn when `--sizing-profile` temporarily overrides a different value recorded in an existing
`install.env`, and run `scan_visible_clusters_in_scope` + `report_cluster_sizing_guidance` to print
runtime, Standard node-pool (`TF_VAR_sizing_profile`) and storage sizing guidance
(`upgrade.sh --dry-run` skips the scan offline, whereas `install.sh --dry-run` still scans visible
clusters, prints guidance and exports `TF_VAR_sizing_profile=fleet` when triggered without writing
`install.env`). `uninstall.sh` exports `PLATFORM_AGENT_SIZING_PROFILE=""` before regenerating so a
typo never blocks teardown.

When Slack is on, the A2A gateway holds it, with Google Chat on or off (the operator's
`a2aSlackArmed`), and `install.sh`, the menu's apply and a full upgrade refuse, before their apply,
three settings the gateway cannot use (`refuse_slack_gateway_settings`):

- a `SLACK_ALLOWED_USERS` entry with an `@`, split as the tfvars render the list. The gateway
  matches member IDs exactly.
- a `SLACK_HOME_CHANNEL` that is not a channel ID (`C` or `G`, then two or more of `A-Z0-9`).
  Its notify route does not arm.
- a `SLACK_BOT_TOKEN` that holds more than one comma-separated token, reported by count, or one
  token with a comma or space left in it. The gateway takes one token, whole.

A token that only the live Secret holds is checked after the generator recovers it. That
refusal also removes the `terraform.tfvars` just written, and in the menu restores
`install.env` as it was before the save. `upgrade.sh --plan` and `install.sh --dry-run` warn
instead of refusing. An interactive `install.sh` asks for these three in the gateway's terms
and asks again on an answer the gateway cannot use.

Before a full apply the front doors read the live `PlatformAgent` through the install's own
kubeconfig context and refuse when it carries a scope that neither the release record nor the
keys account for, printing the `SCOPE_*` lines that reproduce it; the scoped pool's switch
(`spec.security.scopedServiceAccountPool.enabled`) is weighed with the lists and the cap, so a
pool armed on the CR that `SCOPED_SA_POOL_ENABLED` does not record is refused the same way, with
that key among the lines, rather than disarmed by the apply. A read that cannot decide (no
context, an unreadable CR or release) refuses too, because the apply itself needs no kubeconfig
and would go ahead over a scope nobody read (`refuse_apply_over_undeclared_scope` in
`installer_common.sh`; `upgrade.sh --plan` warns instead). An `install.sh` re-run
and the menu apply the chart's CRDs before their apply, as `upgrade.sh` does, so the block lands on
every front door rather than being pruned by a served schema that predates the field.

When a folder or organisation is declared, a second check runs before every apply, first install
included (`check_scope_container_access`): that `cloudasset.googleapis.com` is enabled in the
host project or no enforced organisation policy (`constraints/gcp.restrictServiceUsage`, the
legacy `constraints/serviceuser.services`; a policy in dry run enforces nothing and is not read)
denies it, read through gcloud's active account, and that the identity Terraform applies with
holds `resourcemanager.folders.setIamPolicy` on each folder and
`resourcemanager.organizations.setIamPolicy` on each organisation, and, while the scoped service
account pool is armed (`SCOPED_SA_POOL_ENABLED` true beside a container),
`cloudasset.assets.searchAllResources` on each of them too, since the plan then lists the
container's members for the pool and refuses without it, after the Asset API has been enabled
(the remedy named is `roles/cloudasset.viewer` on that container), each asked through Resource
Manager's `testIamPermissions` with a token minted for the credentials the google provider will
read, in its order: `GOOGLE_OAUTH_ACCESS_TOKEN`, else `GOOGLE_CREDENTIALS`,
`GOOGLE_CLOUD_KEYFILE_JSON` or `GCLOUD_KEYFILE_JSON` (an existing path is a key file, anything
else is the key's JSON, the provider's own rule), else the Application Default Credentials, which
read `GOOGLE_APPLICATION_CREDENTIALS` first, each impersonating `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT`
when it is set. The messages name that identity, so a refusal points at the
principal that will apply rather than at whatever ADC the workstation holds, and a credential
variable's value is never printed. The token reaches `curl` on its stdin and an inline key
reaches `gcloud` through a file that exists only for the mint and is removed on any exit of it,
a signal included. Every container is probed and every failure named before the run
refuses; a probe that cannot decide (no `curl`, no token, a transport error) warns and lets the
apply report it, because an apply that cannot bind fails loudly, unlike the silent replace the
first check guards against. `upgrade.sh --plan`, `install.sh --generate-only` and the interactive
`g` answer warn instead of refusing, the first because it applies nothing and the other two
because the apply they hand to `lifecycle.sh` may run as an identity other than the one at the
keyboard; an interactive run is checked at the `(Y/n/g)` prompt, where its route is known, so a
`Y` refuses before anything is applied. The retag modes and `install.sh --dry-run` do not run it.
Declaring an organisation prints a warning on every run that reaches the check: the binding
reaches every project in it. gcloud's own credential overrides are kept out of every gcloud call
the check makes: the `CLOUDSDK_AUTH_*` variables are cleared for the mint and for the property
read that guards it, and a set `auth/impersonate_service_account` or `auth/access_token_file`
property in the active configuration file, which the provider does not read, makes the probe
undecided with the property named, unless `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT` overrides the
first explicitly.

An install that declared a folder, organisation, Shared VPC host or Metrics Scope on the
`PlatformAgent` by hand before the installer had a key for it, and had its roles bound by hand, is
refused at its next full upgrade like any hand edit, and the lines it prints include
`SCOPE_FOLDERS`, `SCOPE_ORGANIZATIONS`, `SCOPE_SHARED_VPC_HOSTS` and `SCOPE_METRICS_SCOPES`.
Recording them hands the bindings to Terraform, which creates them with the applying credentials,
so those credentials need `setIamPolicy` on the container, or in each project a selector resolves
to, even where an administrator made the hand grant, and for a selector the reads that resolve it;
the alternatives are to obtain them for the identity that applies, or to take the entry off the
`PlatformAgent`, which retires its members over the reconcile's next two clean runs, and manage
those projects through `SCOPE_PROJECTS` instead.

The bindings live in projects, folders and organisations the applying identity has to be able to
set IAM policy in. A scoped project or container that is deleted, or whose owner revokes that
permission, fails the refresh or destroy of its bindings on every later plan, full upgrade and
uninstall (a Shared VPC host or Metrics Scope this identity can no longer read fails the plan the
same way, since the lookup runs on every plan except `uninstall.sh`'s destroy, which blanks the
selector keys). Remove it from `SCOPE_PROJECTS`, `SCOPE_FOLDERS`, `SCOPE_ORGANIZATIONS`,
`SCOPE_SHARED_VPC_HOSTS` or `SCOPE_METRICS_SCOPES`, or, for a project a selector resolved to, name
it exactly in `SCOPE_EXCLUDE_PROJECTS` (a monitored project the identity can no longer name only by
its project number, since the ID is what the plan could not read; a service project by its ID), and forget
its bindings from state, from the composition directory the last `lifecycle.sh` run initialised
against the install's backend (the address is `module.kube_agents_iam.google_project_iam_member.scope_roles`,
`module.kube_agents_iam.google_folder_iam_member.scope_roles` or
`module.kube_agents_iam.google_organization_iam_member.scope_roles`, keyed `<id>/<role>`):

```bash
cd terraform/examples/full-install
terraform state list | grep 'scope_roles\["<id>/' | while IFS= read -r address; do
  terraform state rm "$address"
done
```

The grants left in the unreachable project are orphaned, not revoked. A `custom` permission set
made of custom IAM roles cannot declare a scope: a custom IAM role is never carried into scoped
projects (only the predefined read roles in `scope.tf`'s allowlist are, those of them the host
project holds), and the plan is refused until `PLATFORM_AGENT_CUSTOM_ROLES` carries
`roles/container.clusterViewer` or `roles/container.viewer`.

### Daily alert ceilings

`ALERT_DAILY_LIMIT_CRITICAL`, `ALERT_DAILY_LIMIT_WARNING`, `ALERT_DAILY_LIMIT_INFO` and
`ALERT_DAILY_LIMIT_DRIFT` set the daily alert ceilings. `write_tfvars_from_state` writes each key
that is set into `alert_daily_limits`, and the chart renders it into the `PlatformAgent`'s
`spec.deployment.env`. An empty key is not written, so the agent image keeps its default for that
bucket. For this reason, `install.defaults.env` has no entry for these keys. The generator refuses a
value that is not a whole number of 0 or more, and names the key. `install.sh` records all four
keys in a new `install.env`, empty included. No flag sets them. `uninstall.sh` blanks them, so a bad
value cannot stop a teardown. Only `install.sh`, the Day-2 menu and `upgrade.sh --upgrade-mode=full`
apply these keys. The operator and harness modes of `upgrade.sh` use the values that the release
recorded. But each `upgrade.sh` run calls the generator before it selects the mode, so a bad value
stops the run in every mode. The closing summary of an `install.sh` run that applies prints the
ceilings as `install.env` sets them. For an empty key it
prints a copy of the image default that `install.sh` holds for this text only;
`tests/test_install_script.py` holds the three copies equal to `session_kv_server.py`. The [chatops page](https://kubeagents.dev/concepts/chatops/#daily-alert-ceiling)
gives the buckets, the defaults, when the summary leaves the `GitOpsDrift` ceiling out, and what
happens to entries added to the CR by hand.

### The gateway's spend ceiling

`LITELLM_BUDGET_USD` and `LITELLM_BUDGET_PERIOD` set the gateway's spend ceiling. Empty takes
`DEFAULT_LITELLM_BUDGET_USD` (`0`, no ceiling) and `DEFAULT_LITELLM_BUDGET_PERIOD` (`1d`).
`write_tfvars_from_state` writes `litellm_budget` only while the amount is above `0`, so an install
without a ceiling keeps the file it had; the period is read, and checked, only then. The generator
refuses an amount that is not a number of `0` or more, an amount above `0` and under
`LITELLM_BUDGET_MIN_USD` (`0.01`: the chart splits the amount across the gateway replicas and renders
each share with four decimals, so a smaller amount would fail at the Helm apply), or a period that is
not a LiteLLM duration (a whole number and `s`, `m`, `h`, `d`, `w` or `mo`), and names the key. `install.sh` records both
keys in a new `install.env`, empty included. No flag sets them. `uninstall.sh` blanks them, so a bad
value cannot stop a teardown. Only `install.sh`, the Day-2 menu and `upgrade.sh --upgrade-mode=full`
apply these keys; the operator and harness modes of `upgrade.sh` use the values that the release
recorded, but each run calls the generator before it selects the mode, so a bad value stops the run
in every mode. The [inference-gateway page](https://kubeagents.dev/concepts/inference-gateway/#setting-a-spend-ceiling)
says how the chart splits the amount and what the gateway does when it is spent.

### Cluster adoption and component toggles

`SKIP_CERT_MANAGER=true` makes the generator emit `enable_cert_manager = false`, for a
cluster whose cert-manager comes from somewhere else. Without it, the generator probes an
existing cluster for a `cert-manager` Deployment and emits `false` when it finds one that
is not the composition's own; one whose release is in this install's Terraform state keeps
`true`, so a retry after a failed apply, or an `upgrade.sh` run, does not have Terraform
destroy the cert-manager it installed. A state that cannot be read also keeps `true`: the
wrong `true` fails the apply on the existing CRDs, the wrong `false` destroys silently.

A retry has one more leftover to clear. An apply that dies inside the kube-agents release
leaves it in Helm's `failed` status, with no revision that ever served and no entry in
Terraform state, and Helm refuses the retry's create with "cannot re-use a name that is
still in use". When the cluster already exists, `install.sh` uninstalls exactly that
release before the apply (`clear_failed_initial_helm_release`), and only while kubectl's
current context is that cluster's; a failed release that served before, one the state
manages, or one whose state cannot be read is left as it is.

`MIGRATE_NODE_POOLS=true` (or `--migrate-node-pools`) authorizes migrating existing node pools
using the legacy GCE metadata server to `GKE_METADATA`, which recreates the pool's nodes and restarts
workloads. Without opt-in, the install aborts before making any cluster changes because kube-agents
requires Workload Identity (`GKE_METADATA`).

`ENABLE_NETWORK_POLICY=true` (or `--enable-network-policy`) authorizes enabling the legacy Calico
NetworkPolicy addon and enforcement on pre-existing GKE Standard clusters lacking Dataplane V2.
Enabling Calico may recreate nodes and restart workloads. `ACCEPT_NO_NETWORK_POLICY=true` (or
`--accept-no-network-policy`) is the other answer: install without enforcement and leave the cluster
as it is. The generator emits it as `accept_no_network_policy` in `terraform.tfvars`, which is what
gets the plan past the gke-cluster module's postcondition, so the key has to stay in `install.env`
for `upgrade.sh` and the Day-2 menu to regenerate an applicable file. Without either, the install
aborts before making any cluster changes.

`ALLOW_UNENCRYPTED_SECRETS=true` skips the out-of-band Cloud KMS CMEK database encryption on
pre-existing clusters (testing environments only).

### The predecessor: `vars.sh`

`k8s-operator/scripts/vars.sh` was the generated state file `install.env` replaced in 0.4.0.
No front door or Python helper reads, writes, or inspects it any more; `install.env` is the
sole install configuration input, and pre-0.4.0 checkouts without `install.env` are not
supported.

One separate file of the same name remains, and it is not an install configuration: the
dev tooling under `scripts/dev/` records whether it created the throwaway Artifact Registry
(`DEV_ARTIFACT_REGISTRY_CREATED`) through `save_var`, which lands in
`scripts/installer/vars.sh` beside these helpers. That file is developer scratch state,
git-ignored, and holds nothing an install is configured from; deleting it costs at most one
redundant registry check.

Both Python readers — `scripts/live_test_lease.py` and `admin_console/project_config.py`
— match an allowlist of assignments in `install.env` with a regex and never source it,
because it holds credentials. They accept `K=V` and `export K=V` alike, since `install.env`
is a hand-authored dotenv and a hand may well write `export`.

## File directory

- **[installer_common.sh](installer_common.sh)**: the `install.env` loader, validators,
  GitHub org checks, and the `terraform.tfvars` generator (table above). Sources the
  defaults from [`install.defaults.env`](../../install.defaults.env) rather than
  declaring any itself. The front doors run `set -E` with an ERR trap that every `$(...)`
  inherits, and bash 3.2 (macOS's `/bin/bash`) runs that trap inside the subshell even
  when the caller handles the failure. Each front door's `on_error` therefore exits a
  subshell silently and leaves the banner and the report to the parent, which prints
  them only when the failure reaches it; a probe in a front door needs no guard of its
  own. This library cannot know its caller's trap, so its tolerated probes (a release,
  deployment, ref or state object that is not there: `helm_release_status`,
  `tf_state_read`) run `trap - ERR` inside their substitution as well. Process
  substitution (`< <(...)`) leaves `BASH_SUBSHELL` at 0 on bash 3.2, so a tolerated read
  through one clears the trap inline wherever it sits.
- **[common.sh](common.sh)**: utilities the dev tooling (`scripts/dev/`) and the
  `print_instructions_*` helpers use — colour output, `init_var`/`load_state`,
  the registry prefixes, cluster connection, the step runner. Sources
  `installer_common.sh`, so nothing is defined twice. `hack/ci-deploy.sh` sources
  `scripts/release/common.sh`, not this file.
- **[gke_dns_endpoint.sh](gke_dns_endpoint.sh)**: `gke_dns_endpoint_flag`, which decides whether a given cluster should be reached with `get-credentials --dns-endpoint`. The agent's runtime copy also selects `--internal-ip` for a cluster on its own VPC; this helper does not, for the reason its header gives. This is the roster the file's own header defers to: `common.sh`, `installer_common.sh`, `install.sh`, `upgrade.sh`, `hack/ci-env.sh`, `hack/ci_sweep_bench_plants.sh`, `scripts/release/common.sh`, `scripts/release/reconcile_environment.sh`, `terraform/examples/full-install/lifecycle.sh`, and the staging-workload scripts all source it. It is kept out of `common.sh` and free of every helper in this directory so that each of them can take the predicate and nothing else — `hack/ci-env.sh` and `lifecycle.sh` want no part of the state file, and `installer_common.sh` is sourced by front doors that load no other helper. It sets `GKE_DNS_ENDPOINT_FLAG` rather than echoing, so that callers do not run it in a `$(...)` subshell that would discard its memo of whether the local gcloud offers the flag at all. That answer leaves it empty — as do a cluster with no externally reachable DNS endpoint and a describe call that fails — leaving today's IP-endpoint command untouched. `installer_common.sh` and `lifecycle.sh` fall back to a stub setting the same empty value when the file is absent, as `reconcile_environment.sh` does, so a tree without it reaches every cluster with a routable IP endpoint rather than refusing to run.
- **[min_versions.sh](min_versions.sh)**: minimum tool versions, side-effect-free so
  `install.sh` can source it standalone (without `common.sh`) at startup from a checkout
  or release archive, or from the clone at step 2 on the piped `curl … | bash` path.
- **[print_instructions_gchat.sh](print_instructions_gchat.sh)** /
  **[print_instructions_slack.sh](print_instructions_slack.sh)**: post-install manual-step
  instructions, printed by `install.sh` after every apply that leaves the integration on,
  `--menu`'s Save & Apply included.
- **[check_teams_endpoint.sh](check_teams_endpoint.sh)**: `check_teams_endpoint.sh <hostname>`,
  run by hand from outside the cluster once the Microsoft Teams receiver has a public
  address. It checks that the name resolves to a public address, that the certificate
  chains to a root the machine trusts (a private or inspection CA in its store also passes)
  and is more than 14 days from its end, and that the events route is answered by the
  receiver itself. It prints a PASS, FAIL or SKIP line for each; a check that cannot run
  because an earlier one failed prints SKIP. With a public DNS answer the other checks
  connect to its first address, which the Certificate and Route lines name; with a proxy
  variable set and used, the proxy picks the address. A name that resolves only to a
  non-public address fails. It sources nothing, reads no install state and no credential,
  and no front door runs it. The site's
  [Teams page](../../docs/site/src/content/docs/install/teams-app.md#check-the-address)
  describes its use.
- **[../dev/dev_rebuild_agent.sh](../dev/dev_rebuild_agent.sh)**: fast local development utility
  that builds, pushes, and redeploys agent container images.
