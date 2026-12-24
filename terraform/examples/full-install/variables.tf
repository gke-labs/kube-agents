variable "project_id" {
  description = "GCP Project ID everything is provisioned in"
  type        = string
}

variable "cluster_name" {
  description = "Name of the GKE cluster to create (or, with create_cluster = false, the existing cluster to install onto)"
  type        = string
}

variable "cluster_mode" {
  description = "Cluster shape: \"autopilot\" (default) or \"standard\". Standard builds an e2-standard-4 default pool with Dataplane V2, FQDN NetworkPolicy, and the Filestore CSI and BackupRestore addons, and is the only mode that can carry a gVisor node pool."
  type        = string
  default     = "autopilot"

  validation {
    condition     = contains(["autopilot", "standard"], var.cluster_mode)
    error_message = "cluster_mode must be \"autopilot\" or \"standard\"."
  }
}

variable "create_cluster" {
  description = "Whether to create the cluster. Set false to install onto an existing cluster: the gke-cluster module then only reads it, creates no KMS resources, and enabling CMEK on it stays a gcloud step outside Terraform. The existing cluster must already have Workload Identity enabled and enforce NetworkPolicy (Dataplane V2 or the legacy Calico addon); the module refuses the plan otherwise, the NetworkPolicy half unless accept_no_network_policy is set."
  type        = bool
  default     = true
}

variable "accept_no_network_policy" {
  description = "With create_cluster = false, install onto a cluster that enforces no NetworkPolicy instead of refusing the plan. The cluster is left as it is; every NetworkPolicy the install ships — the agent's ingress and egress confinement, the shell sandbox's deny-all, LiteLLM's, the minter's, Hindsight's, the web console's — is accepted by the API server and enforced by nothing (and web_console_enabled = true is refused when NetworkPolicy is not enforced). The choice is stamped onto the PlatformAgent as the kubeagents.x-k8s.io/network-policy-enforcement annotation so it outlives the run. The operator doesn't act on it. install.sh sets this from --accept-no-network-policy. No effect on a created cluster or one that already enforces."
  type        = bool
  default     = false
}

variable "location" {
  description = "GCP location for the cluster (and the KMS key ring when the GitHub minter is enabled): a region, or a zone for a zonal Standard or pre-existing cluster. Autopilot clusters are regional, so a zone is rejected by the gke-cluster module in autopilot mode."
  type        = string
}

variable "enable_gvisor_node_pool" {
  description = "Whether to add the dedicated GKE Sandbox (gVisor) node pool. Standard mode only; fails the plan on Autopilot, which provides the gvisor RuntimeClass natively."
  type        = bool
  default     = false
}

variable "gvisor_pool_name" {
  description = "Name of the gVisor node pool."
  type        = string
  default     = "gvisor-pool"
}

variable "sizing_profile" {
  description = "Shape of the Standard cluster's node pools when no explicit machine type or disk size is given: \"small\" (today's rendering), \"medium\" or \"fleet\"; null (the default) and \"\" (a blanked TF_VAR_ line) are \"small\" in the module; the gke-cluster module's README, \"Sizing the node pools\", has each profile's machine types and disks. An explicit standard_* or gvisor_* value wins over the profile. Null rather than \"small\" here so lifecycle.sh's guard_node_pool_shape can tell a profile the operator named from a lost TF_VAR_ line. Passed through to the gke-cluster module; Standard mode only."
  type        = string
  default     = null
}

variable "standard_machine_type" {
  description = "Machine type for the Standard cluster's default node pool; null takes the sizing_profile's. Passed through to the gke-cluster module."
  type        = string
  default     = null
}

variable "standard_node_count" {
  description = "Node count per zone the Standard cluster's default node pool is created with: the cluster's initial_node_count, ForceNew on the cluster itself, so a changed value on a live cluster plans the cluster's destruction and recreation, which lifecycle.sh's guard_standard_node_count refuses. Passed through to the gke-cluster module."
  type        = number
  default     = 1
}

variable "standard_disk_size_gb" {
  description = "Boot disk size in GB for the Standard cluster's default node pool; null takes the sizing_profile's. Passed through to the gke-cluster module."
  type        = number
  default     = null
}

variable "standard_disk_type" {
  description = "Boot disk type for the Standard cluster's default node pool (pd-standard, pd-balanced, pd-ssd or hyperdisk-balanced); null is pd-balanced. Passed through to the gke-cluster module."
  type        = string
  default     = null
}

variable "gvisor_machine_type" {
  description = "Machine type for the gVisor node pool; null takes the sizing_profile's. Passed through to the gke-cluster module."
  type        = string
  default     = null
}

variable "gvisor_min_node_count" {
  description = "Lower autoscaling bound of the gVisor node pool, per zone, and the size it is created at. Passed through to the gke-cluster module."
  type        = number
  default     = 1
}

variable "gvisor_max_node_count" {
  description = "Upper autoscaling bound of the gVisor node pool, per zone; equal to gvisor_min_node_count keeps the pool at a fixed size. Passed through to the gke-cluster module."
  type        = number
  default     = 2
}

variable "gvisor_disk_size_gb" {
  description = "Boot disk size in GB for the gVisor node pool; null takes the sizing_profile's. Passed through to the gke-cluster module."
  type        = number
  default     = null
}

variable "gvisor_disk_type" {
  description = "Boot disk type for the gVisor node pool (pd-standard, pd-balanced, pd-ssd or hyperdisk-balanced); null is pd-balanced. Passed through to the gke-cluster module."
  type        = string
  default     = null
}

variable "agent_runtime_class" {
  description = "RuntimeClass for model-executing workloads (the shell sandbox <agent>-shell, AgentProfile workers, and A2A session pods), overriding what enable_gvisor_node_pool and cluster_mode imply. Null (the default) resolves to \"gvisor\" when creating an Autopilot cluster (create_cluster = true, cluster_mode = \"autopilot\") and whenever enable_gvisor_node_pool = true on Standard, and to \"\" on Standard without a gVisor pool or adopted clusters (create_cluster = false, where cluster_mode is not authoritative — set \"gvisor\" explicitly when adopting an Autopilot cluster by hand). Set \"\" explicitly to opt out (requires enable_gvisor_node_pool = false). When the kube-agents-a2a-gateway-pod ValidatingAdmissionPolicy is enabled, A2A session pods only admit unset or \"gvisor\"; custom runtime classes require disabling or customizing that policy."
  type        = string
  default     = null
}

variable "deletion_protection" {
  description = "Whether deletion protection is enabled on the cluster. Passed through to the gke-cluster module; must be false before `terraform destroy` can remove the cluster."
  type        = bool
  default     = true
}

variable "allow_external_dns_traffic" {
  description = "Whether the cluster's DNS-based control plane endpoint serves traffic from outside the VPC. Passed through to the gke-cluster module, and false by default there so that applying an existing root does not publish an endpoint on a cluster that has none; set it true for a cluster the Platform Agent must reach from outside the VPC."
  type        = bool
  default     = false
}

variable "release_channel" {
  description = "GKE release channel for the cluster (RAPID, REGULAR, or STABLE; the gke-cluster module rejects EXTENDED, which its Autopilot clusters do not support)"
  type        = string
  default     = "REGULAR"
}

variable "enable_database_encryption" {
  description = "Whether to enable Cloud KMS database encryption for GKE etcd secrets (CMEK)"
  type        = bool
  default     = true
}

variable "kms_keyring_name" {
  description = "Name of the Cloud KMS Keyring for GKE database encryption"
  type        = string
  default     = "platform-agent-keyring"
}

variable "kms_key_name" {
  description = "Name of the Cloud KMS CryptoKey for GKE database encryption"
  type        = string
  default     = "k8s-secret-encryption-key"
}

variable "namespace" {
  description = "Kubernetes namespace the kube-agents release is installed into and the Workload Identity binding targets. Leave at the default: the agent's model-gateway endpoint is hard-wired to kubeagents-system (see the chart's values.yaml), so a release in any other namespace leaves the agent unable to reach the gateway."
  type        = string
  default     = "kubeagents-system"
}

variable "card_stop_enabled" {
  description = "Whether a chat `stop`, or Slack's Stop button, also stops the kanban cards the conversation filed: the chart's operator.cardStop.enabled, which sets A2A_CARD_STOP=true on the operator for the A2A gateway. Off by default; it needs a hermes-bridge sidecar and agent image that answer the stop."
  type        = bool
  default     = false
}

variable "helm_upgrade_install" {
  description = "Install the kube-agents release with `helm upgrade --install` semantics (opt-in), so an apply whose state lost a live release adopts it instead of failing with \"cannot re-use a name that is still in use\" (#4108). It also silently takes over a release of the same name that another Terraform state or a manual `helm install` owns in the namespace, so set it only on a long-lived environment whose own state owns the release."
  type        = bool
  default     = false
}

# With one bundle left, this no longer selects between bundles: `read-only` takes
# local.read_only_roles and `custom` requires project_roles, which wins on its own.
# It stays because it is still load-bearing in two places — installer_common.sh
# writes it into every generated terraform.tfvars, so removing the variable would
# fail every installer-driven apply on an unsupported argument, and outputs.tf
# preconditions on it to catch `custom` with no roles named. It is also the gate
# that refuses a configuration still asking for the removed admin bundle.
variable "permission_set" {
  description = "Which GCP IAM role bundle the agent's service account gets: read-only, or custom (custom requires project_roles). Ignored when project_roles is set explicitly."
  type        = string
  default     = "read-only"

  validation {
    condition     = contains(["read-only", "custom"], var.permission_set)
    error_message = "permission_set must be one of read-only or custom. The gke-admin bundle was removed: roles/container.admin authorizes the agent through IAM regardless of its Kubernetes RBAC, and the container.clusters.impersonate it carries applies to every cluster in the project. Name the roles you need in project_roles instead."
  }
}

variable "project_roles" {
  description = "Project-level IAM roles granted to the agent's service account. Leave null to take the bundle permission_set names; set explicitly (including []) to manage the roles yourself, which overrides permission_set."
  type        = list(string)
  default     = null
}

variable "enable_calendar_mode_advice" {
  description = "Create a project-level custom role carrying compute.advice.calendarMode alone (kubeAgentsCalendarModeAdvice) and bind it to the agent's service account beside its permission set. The permission is what `gcloud beta compute advice calendar-mode`, the capacity-obtainability skill's future-window probe, needs; no viewer role carries it, and the predefined roles that do carry reservation writes with it. Off by default: an install that never plans a future capacity window gets no new role."
  type        = bool
  default     = false
}

variable "billing_export" {
  description = <<-EOT
    Turn on the billing export queries: the agent's shell can then read the
    install's own Cloud Billing export in BigQuery by named query, through the
    credential broker (the PlatformAgent's spec.integration.billingExport).
    This one input sets the chart value and has the kube-agents-iam module
    create and bind the two custom roles the queries need, so both are set
    together. Null, the default, sets neither.

    job_project is where the query jobs run and are billed; location is the
    BigQuery location of the export's dataset. standard_table and
    detailed_table name the export tables as project.dataset.table; a table
    that is a view lists every table it reads in view_sources and names its
    partition column in partition_column. max_bytes_billed_per_query and
    max_bytes_billed_per_day are byte quantities (for example "1Gi", "50Gi").
    A table with no view_sources is the whole billing account's export, and
    acknowledge_whole_account must then be true.

    manage_iam_in_projects names the projects this apply administers for the
    roles; null is every project the tables and the job project name. For a
    project left out, the billing_export_grants_to_make output lists what its
    owner must create and bind.
  EOT
  type = object({
    job_project = string
    location    = string
    standard_table = object({
      table            = string
      view_sources     = optional(list(string), [])
      partition_column = optional(string)
    })
    detailed_table = optional(object({
      table            = string
      view_sources     = optional(list(string), [])
      partition_column = optional(string)
    }))
    max_bytes_billed_per_query = string
    max_bytes_billed_per_day   = string
    acknowledge_whole_account  = optional(bool, false)
    manage_iam_in_projects     = optional(list(string))
  })
  default = null

  # The two rules of the PlatformAgent's setting an operator most easily
  # misses, held here so a value the CR would refuse does not bind IAM first.
  # The setting's patterns and byte bounds stay the chart's to check.
  validation {
    condition = var.billing_export == null ? true : alltrue([
      for table in concat([var.billing_export.standard_table], var.billing_export.detailed_table == null ? [] : [var.billing_export.detailed_table]) :
      (length(table.view_sources) > 0) == (table.partition_column != null)
    ])
    error_message = "A billing_export table that is a view sets both view_sources and partition_column; a table that is the export itself sets neither."
  }

  validation {
    condition = var.billing_export == null ? true : var.billing_export.acknowledge_whole_account || alltrue([
      for table in concat([var.billing_export.standard_table], var.billing_export.detailed_table == null ? [] : [var.billing_export.detailed_table]) :
      length(table.view_sources) > 0
    ])
    error_message = "A billing_export table with no view_sources is the whole billing account's export: set acknowledge_whole_account = true, or name a view with its view_sources."
  }
}

variable "scoped_pool_enabled" {
  description = <<-EOT
    Arms the scoped service account pool: one reader service account per
    project the plan can list in `scope` (project_id, scope.projects less an
    exact exclude.projects entry, each selector's members, and, while this is
    true, each folder's and organisation's members as the scope resolver
    lists them through Cloud Asset Inventory), created in project_id by the
    kube-agents-iam module and keyed on the project id. A project created
    under a declared folder since the last apply gets its account on the next.
    False, the default, provisions no pool and leaves the agent's single
    identity in place, whatever `scope` declares.

    True does two things. It provisions the accounts, and it arms the
    credential broker: the mapping reaches the PlatformAgent CR as
    spec.security.scopedServiceAccountPool with enabled = true, and a request
    naming a cluster in a project with no account -- under a declared folder
    or organisation, or added to the scope since the last apply -- is then
    refused rather than served by a wider credential.

    The default is false because a pool member holds no IAM grant. The IAM
    Condition that scoped it grants nothing for Kubernetes object operations
    (measured 2026-08-12), and un-conditioned the same binding is project-wide
    container.viewer, so both are gone -- see the kube-agents-iam module's
    scoped_pool.tf. An armed pool therefore selects a powerless identity for
    every request and turns every cluster read into a Forbidden. Set this to
    exercise the selection, refusal and minting path; the authority arrives
    with per-cluster RBAC.
  EOT
  type        = bool
  nullable    = false
  default     = false
}

variable "scoped_pool_max_accounts" {
  description = <<-EOT
    The most pool members the plan may create in project_id, declared from
    the service-account quota headroom the project has free: the quota (100
    per project by GCP's default) is shared with the agent's own accounts and
    everything else in the project, and the plan cannot read it, so the
    default of 100 is the quota rather than the headroom. A pool past the
    declared bound is refused at plan. Read only while scoped_pool_enabled is
    true.
  EOT
  type        = number
  nullable    = false
  default     = 100
}

variable "scope" {
  description = <<-EOT
    The GCP projects beyond project_id whose GKE clusters the Cluster Agent
    reconcile enumerates, and what it leaves unmanaged: `spec.scope` on the
    PlatformAgent CR, declared once here and reaching both halves of the
    install from this one value. The kube-agents-iam module binds its read
    allowlist (scope_roles: the read subset of the default project roles,
    intersected with the roles the host project got) in each project, and the
    chart renders the same object into the CR, so the IAM and the declaration
    cannot name different projects, and the bindings exist before the CR that
    declares them is written (the module refuses the plan when the host role
    set carries neither of the two roles that list and get clusters). Ordering
    is not propagation: a first install's one-shot inventory sweep may name a
    scoped project as denied, and the hourly reconcile creates its profiles
    once the grant has propagated.

    Empty, the default, binds nothing and renders a scope block with empty
    lists, which declares that the management project alone is in scope.
    Removing a project from `projects` on a later apply revokes its bindings
    and retires its Cluster Agent profiles over the reconcile's next two clean
    runs. `exclude.projects` takes project IDs or shell-style globs;
    `exclude.clusters` names single clusters by the full triple, because a
    cluster name is unique only within a project and location. Neither
    exclusion changes IAM, except that an `exclude.projects` entry naming a
    Shared VPC service project by ID, or a monitored project by its project
    number, withholds its grant (a monitored project excluded by ID keeps
    it, for the reconcile's naming call); a glob is the reconcile's alone for
    IAM, and the drift export matches it too (drift_pubsub_source_projects). `folders`
    and `organizations` are numeric Resource
    Manager IDs: each is bound on the container itself with the same allowlist
    plus roles/cloudasset.viewer, so every project beneath it inherits the
    grant and a project created under a declared folder later is discovered
    and readable with no change here; declaring one also enables
    cloudasset.googleapis.com in project_id, which the reconcile's container
    search calls. An organisation binding reaches every project in the
    organisation; the design recommends folders until the scoped service
    account pool grants authority. `shared_vpc_hosts` and `metrics_scopes`
    are project IDs, of a Shared VPC host and of a Metrics Scope's scoping
    project: the module resolves each to the projects it reaches at plan
    time, as the identity Terraform plans with, and binds the allowlist in
    every one (and in each scoping project, and roles/compute.viewer alone in
    a host not otherwise in scope, for the reconcile's lookups),
    because nothing is inherited through either; a project attached or
    linked after the apply reads denied until the next one. A lookup the
    planning identity cannot make fails the plan with the selector named,
    before anything is applied. `max_projects` is spec.scope.maxProjects, the
    most projects the reconcile lists per run (100 by default): the module
    refuses a plan whose explicit projects and selector members exceed it
    (while a selector is declared or the cap is below its default), the
    resolver refuses a single selector past it (and a Shared VPC host past
    500 service projects, one page of the Compute API's answer, whatever the
    cap), and the chart renders it on the CR, all from this one value.
  EOT
  type = object({
    projects         = optional(list(string), [])
    folders          = optional(list(string), [])
    organizations    = optional(list(string), [])
    shared_vpc_hosts = optional(list(string), [])
    metrics_scopes   = optional(list(string), [])
    max_projects     = optional(number, 100)
    exclude = optional(object({
      projects = optional(list(string), [])
      clusters = optional(list(object({
        project_id   = string
        location     = string
        cluster_name = string
      })), [])
    }), {})
  })
  nullable = false
  default  = {}
}

variable "agent_service_account_id" {
  description = "IAM service account ID for the agent's GSA. The module default (kubeagents-platform-gsa) is one fixed name per project, so a second install in the same project must set its own — the collision otherwise surfaces as alreadyExists halfway through the second install's first apply. Null selects the module default. Two limits before relying on it: the vertex_ai and github-minter paths create their own fixed-name GSAs, named by litellm_service_account_id and github_minter_service_account_id rather than by this variable (the minter's authorization rule does track this one — the composition passes the resulting email as githubMinter.allowedServiceAccount), and the Workload Identity binding is keyed on namespace/KSA rather than on a cluster, so a distinct GSA name un-collides creation, not identity: set agent_ksa_name too, or installs sharing the agent namespace can each mint the other's tokens."
  type        = string
  default     = null
}

variable "agent_ksa_name" {
  description = "Kubernetes ServiceAccount the credential broker pod runs as, and the KSA half of its Workload Identity binding (the agent gateway pod runs as its own unannotated <name>-gateway-agent). The Workload Identity principal is project/namespace/KSA with no cluster in it, so two installs in one project that share the namespace and this name bind one principal and each agent can mint the other's GSA tokens however differently the GSAs are named; give a second install its own name here. One variable feeds both consumers — the composition passes it to the kube-agents-iam module's ksa_name and to the chart's platformAgent.security.serviceAccountName — so the binding and the pod cannot name different KSAs. The default is the name both consumers defaulted to before this variable existed, so an install that never sets it does not move. Through the installer front doors, set it as a TF_VAR_agent_ksa_name=... line in install.env: unlike agent_service_account_id, which the front doors now name with PLATFORM_AGENT_GSA_NAME, this has no install.env key of its own yet, and the generator writes no agent_ksa_name into terraform.tfvars, so the TF_VAR_ passthrough is what Terraform reads."
  type        = string
  nullable    = false
  default     = "kubeagents-platform-agent"

  # A label rather than the DNS subdomain a ServiceAccount name may be: the
  # value is interpolated into the Workload Identity member string and into
  # system:serviceaccount:<ns>:<name> principals, and a label is the subset
  # every one of those accepts.
  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.agent_ksa_name))
    error_message = "agent_ksa_name must be a DNS-1123 label: lowercase letters, digits and hyphens, 1-63 characters, starting and ending with a letter or digit."
  }

  # The suffix keeps the KSA inside the admission policy's selector. The chart
  # ships the kube-agents-agent-binding-scope ValidatingAdmissionPolicy (source:
  # k8s-operator/config/admission/agent-rbac-policy.yaml), whose binds-agent-sa
  # matchCondition selects the bindings it governs by `s.name.endsWith('-agent')`
  # on the bound ServiceAccount, and a matchCondition that evaluates false
  # removes the object from the policy rather than failing it. Today that
  # policy's one validation names developer-team-agent, and the operator's own
  # reconcile is exempt from it, so on current main no admission decision
  # changes for a platform KSA either way. What a name outside the suffix loses
  # is selection: every validation the policy gains, and every binding to this
  # KSA written by something other than the operator (a GitOps overlay, a
  # human), falls outside it with nothing reporting the gap.
  # tests/test_agent_ksa_name_guard.py holds this literal to the policy's.
  validation {
    condition     = endswith(var.agent_ksa_name, "-agent")
    error_message = "agent_ksa_name must end in \"-agent\": the kube-agents-agent-binding-scope ValidatingAdmissionPolicy (k8s-operator/config/admission/agent-rbac-policy.yaml, shipped by the chart) selects the bindings it governs by matchCondition binds-agent-sa, s.name.endsWith('-agent'), so a name outside the suffix drops this install's agent bindings out of the policy rather than failing them."
  }
}

variable "github_minter_service_account_id" {
  description = "IAM service account ID for the GitHub token minter's GSA. Null selects the module default (kubeagents-github-minter-gsa), which is one fixed name per project like agent_service_account_id, and a second install in the same project that enables the minter must set its own for the same reason."
  type        = string
  default     = null
}

variable "github_minter_ksa_name" {
  description = "Kubernetes ServiceAccount the GitHub token minter runs as, and the KSA half of its Workload Identity binding. The Workload Identity member is project/namespace/KSA with no cluster in it, so installs in one project that share the namespace and this name can each act as the other's minter GSA, however differently the GSAs are named. The installer gives a new install <cluster>-github-minter and records it as GITHUB_MINTER_KSA_NAME in install.env. One variable feeds both consumers, the github-minter module's ksa_name and the chart's githubMinter.ksaName, so the binding and the pod cannot name different KSAs. The default is the name both used before this variable existed, so an install that never sets it does not move. Distinct names stop accidental cross-use only: anyone who can create a ServiceAccount in this namespace on any cluster in the project can still create one by this name, so the boundary between installs that must not trust each other is a project of their own."
  type        = string
  nullable    = false
  default     = "kubeagents-github-minter"

  # A label, as agent_ksa_name is: the value is interpolated into the Workload
  # Identity member string.
  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.github_minter_ksa_name))
    error_message = "github_minter_ksa_name must be a DNS-1123 label: lowercase letters, digits and hyphens, 1-63 characters, starting and ending with a letter or digit."
  }
}

variable "litellm_service_account_id" {
  description = "IAM service account ID for the LiteLLM gateway's Vertex AI GSA (model_provider = vertex_ai only). One fixed name per project, so a second Vertex install in the same project must set its own. A real default rather than null: the module it reaches (kube-agents-iam) defaults to the AGENT's name, which a null would select."
  type        = string
  default     = "kubeagents-litellm-gsa"
}

variable "chat_service_account_id" {
  description = "IAM service account ID for the dedicated Google Chat service account created in chat_project_id when enable_google_chat is true and chat_project_id differs from project_id. One fixed name per Chat project, so a second install targeting the same Chat project must set its own (CHAT_GSA_NAME in install.env, or TF_VAR_chat_service_account_id / chat_service_account_id in terraform.tfvars)."
  type        = string
  default     = "kubeagents-chat-gsa"
  nullable    = false

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.chat_service_account_id))
    error_message = "chat_service_account_id must be 6–30 lowercase letters, digits, or hyphens, starting with a letter and ending with a letter or digit."
  }
}

variable "image_tag" {
  description = "Image tag for both the operator and the platform agent. Required because a checkout's Chart.yaml carries an appVersion placeholder that never matches a published image tag, so the chart's tag defaulting cannot work from a checkout. `latest` is fine for evaluation; set an `X.Y.Z` release tag for production."
  type        = string
  default     = "0.66.0"
}

variable "image_registry" {
  description = "Registry prefix for the images built from this project (operator, agent, credential proxy). Empty pulls the public ghcr.io images. Set this for a cluster that may only pull from an approved registry, after copying the images there with `make mirror-images MIRROR_PREFIX=<prefix> IMAGE_TAG=<tag>` from the repository root — the prefix here must be the same one, and that IMAGE_TAG must be the image_tag set below, since the mirror only holds the tag it was told to copy. A mirror the nodes' own credentials cannot read (an Artifact Registry in this project can be) also needs image_pull_secrets."
  type        = string
  default     = ""
}

variable "image_pull_secrets" {
  description = "Names of docker-registry Secrets in the kube-agents namespace holding credentials for image_registry, for a mirror the nodes cannot read on their own (Harbor, Artifactory). They are referenced, never created: this composition would otherwise hold registry credentials in Terraform state. Create them before `terraform apply` — and create the namespace first, since Helm has not made it yet: `kubectl create namespace <namespace>` then `kubectl create secret docker-registry <name> -n <namespace> --docker-server=... --docker-username=... --docker-password=...`, both idempotent against what Helm then finds. Does not reach helm_release.cert_manager, on the same terms as image_registry: a cluster whose registry needs authenticating to wants enable_cert_manager = false and cert-manager installed by hand."
  type        = list(string)
  default     = []

  # A blank entry renders `- name: ""` into four pod specs. The API server
  # accepts it — core PodSpec validation only rejects a name that differs from
  # its own trimmed form — and the kubelet then looks for a Secret named "",
  # fails, and pulls anonymously. That surfaces as ImagePullBackOff, several
  # layers from the tfvars typo. The operator's webhook rejects the same thing
  # on a hand-written PlatformAgent.
  validation {
    condition     = alltrue([for s in var.image_pull_secrets : trimspace(s) != ""])
    error_message = "Every image_pull_secrets entry must name a Secret."
  }
}

variable "third_party_image_registry" {
  description = "Registry prefix for the images this project does not build (cert-manager, LiteLLM, fluent-bit, the NATS bus, Hindsight). Empty leaves them on their upstream registries; set it to mirror third-party images."
  type        = string
  default     = ""
}

variable "model_provider" {
  description = "Model provider the LiteLLM gateway routes model-default to: gemini, anthropic, openai, vertex_ai, openai_compatible, sap, or any other LiteLLM provider slug. Set the matching *_api_key variable; vertex_ai takes no key and authenticates with Workload Identity instead; openai_compatible is any server speaking the OpenAI chat-completions API (vLLM, TGI, an internal gateway), set with model_default_name and the openai_compatible_* variables; sap (SAP AI Core) and any other slug read their credentials from the Secret litellm_env_secret_name names, and a slug outside that list needs model_default_name."
  type        = string
  default     = "gemini"

  validation {
    # One shape admits every provider the chart knows and every other LiteLLM
    # slug; chatgpt is the slug the chart refuses by name (a subscription needs
    # an OAuth token store it does not ship), so the plan refuses it here.
    condition     = can(regex("^[a-z][a-z0-9_]*$", var.model_provider)) && var.model_provider != "chatgpt"
    error_message = "model_provider must be gemini, anthropic, openai, vertex_ai, openai_compatible, sap, or another LiteLLM provider slug (lowercase letters, digits and underscores); chatgpt is not supported, use openai with an API key."
  }
}

variable "litellm_env_secret_name" {
  description = "Name of a Secret, in the agent's namespace, that the LiteLLM gateway reads whole as environment variables (envFrom, optional). It carries whatever the provider reads from the environment: AICORE_SERVICE_KEY and AICORE_RESOURCE_GROUP for sap, the driver's variables for another slug, and for openai_compatible the OAuth2 client-credentials trio OPENAI_COMPATIBLE_OAUTH_TOKEN_URL, _CLIENT_ID and _CLIENT_SECRET. Empty: nothing is mounted. Terraform only names it; create the Secret yourself, and it stays out of state."
  type        = string
  default     = ""
  validation {
    condition     = var.litellm_env_secret_name == "" || (can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", var.litellm_env_secret_name)) && length(var.litellm_env_secret_name) <= 253)
    error_message = "litellm_env_secret_name must be a valid Kubernetes Secret name (lowercase DNS subdomain)."
  }
}

variable "vertex_project_id" {
  description = "Project serving the Vertex AI models when model_provider = \"vertex_ai\". Empty uses project_id. The gateway's service account is granted roles/aiplatform.user here, which works cross-project, unless vertex_manage_serving_project is false."
  type        = string
  default     = ""
}

variable "vertex_location" {
  description = "Vertex AI serving location when model_provider = \"vertex_ai\" (e.g. us-east4). Empty uses \"global\", which serves the first-party Gemini models from wherever has capacity. Set a region when you have a data-residency requirement, or when the model is a Model Garden partner model served only from specific regions."
  type        = string
  default     = ""
}

variable "vertex_manage_serving_project" {
  description = "Whether this composition enables aiplatform.googleapis.com in vertex_project_id and grants the gateway's service account roles/aiplatform.user there. Set false when vertex_project_id is a project the applying identity cannot administer; the operator then enables the API and makes that grant by hand, and the composition still creates the gateway's service account and Workload Identity binding in project_id. Meant to be chosen at the first apply: turning it off on an install whose earlier apply created the two resources destroys them on the next apply, which revokes the grant — `terraform state rm` both first to hand them over."
  type        = bool
  default     = true
}

variable "model_default_name" {
  description = "Model name behind model-default. Empty selects the chart's per-provider default (which mirrors the provisioning scripts); openai_compatible has no default and requires it."
  type        = string
  default     = ""
}

variable "model_max_tokens" {
  description = "Output tokens the LiteLLM gateway asks the provider for on a request that names none, rendered as max_tokens under every model_list alias; 0 leaves the key out. For a self-hosted backend whose prompt and output share one window. What it does and does not cap: the site's inference-gateway page, \"Setting the output-token budget\"."
  type        = number
  default     = 0

  validation {
    condition     = var.model_max_tokens >= 0 && floor(var.model_max_tokens) == var.model_max_tokens
    error_message = "model_max_tokens must be a whole number of tokens, 0 or more."
  }
}

variable "litellm_budget" {
  description = "The LiteLLM gateway's spend ceiling, the chart's litellm.budget: usd is the most the gateway spends, in US dollars as LiteLLM prices each response, in every window of period (a LiteLLM duration: a whole number and s, m, h, d, w or mo). Rendered only while usd is above 0, so an install without a ceiling keeps the gateway config it had; the chart splits the ceiling evenly across the gateway's replicas, and a replica whose share is spent refuses model calls until its window ends. What the agent sees and how to read the remaining budget: the site's inference-gateway page, \"Setting a spend ceiling\"."
  type = object({
    usd    = optional(number, 0)
    period = optional(string, "1d")
  })
  nullable = false
  default  = {}

  # The same checks as the chart's values.schema.json, so a bad value fails the
  # plan rather than the helm_release apply. The period is checked only beside
  # an amount above zero: the chart reads it then and not otherwise.
  # 0.01 is the least a ceiling can be when it is on: the chart splits the
  # amount across the gateway replicas and renders each share with four
  # decimals, refusing a share that rounds to 0 at the helm_release apply. A
  # cent keeps the share above that floor at up to 100 replicas, and the
  # refusal happens at the plan. The installer's LITELLM_BUDGET_MIN_USD and the
  # chart's values.schema.json carry the same floor.
  validation {
    condition     = var.litellm_budget.usd == 0 || var.litellm_budget.usd >= 0.01
    error_message = "litellm_budget.usd must be 0 (no ceiling) or an amount in US dollars of at least 0.01."
  }
  validation {
    condition     = var.litellm_budget.usd == 0 || can(regex("^[1-9][0-9]*(s|m|h|d|w|mo)$", var.litellm_budget.period))
    error_message = "litellm_budget.period must be a LiteLLM duration: a whole number and s, m, h, d, w or mo, such as 1d."
  }
}

variable "alert_daily_limits" {
  description = "Daily alert ceilings for the Platform Agent, one per bucket: critical, warning, info and drift. The chart renders each key that is set as ALERT_DAILY_LIMIT_<KEY> in the PlatformAgent's spec.deployment.env. A key that is not set keeps the default in the agent image, and 0 removes the cap for that bucket. Each apply that changes the env list that the chart renders replaces the full env list on the CR, and entries added to the CR by hand are lost; set those through platformAgent.deployment.env in extra_helm_values. Buckets, defaults and a sizing method: the site's chatops page, \"Daily alert ceiling\"."
  # A map, not an object type: Terraform drops an unknown attribute of an
  # object without an error, so a misspelt key would set nothing.
  type    = map(number)
  default = {}

  validation {
    condition     = alltrue([for bucket in keys(var.alert_daily_limits) : contains(["critical", "warning", "info", "drift"], bucket)])
    error_message = "Each alert_daily_limits key must be critical, warning, info or drift."
  }

  validation {
    condition     = alltrue([for limit in values(var.alert_daily_limits) : limit >= 0 && limit <= 2147483647 && floor(limit) == limit if limit != null])
    error_message = "Each alert_daily_limits value must be a whole number of alerts, from 0 to 2147483647."
  }
}

variable "openai_compatible_api_base" {
  description = "The server's OpenAI-compatible base URL, including /v1, when model_provider = \"openai_compatible\" (required with it). An in-cluster Service (<svc>, <svc>.<namespace>.svc, <svc>.<namespace>.svc.cluster.local) needs openai_compatible_target_port; any other host needs openai_compatible_egress_cidrs, unless it is a public endpoint on port 443."
  type        = string
  default     = ""

  validation {
    condition     = var.openai_compatible_api_base == "" || can(regex("^https?://", var.openai_compatible_api_base))
    error_message = "openai_compatible_api_base must be an http:// or https:// URL."
  }
}

variable "openai_compatible_target_port" {
  description = "The server pod's port when openai_compatible_api_base names an in-cluster Service: the gateway's NetworkPolicy matches the pod's port, not the Service's. 0 leaves it unset."
  type        = number
  default     = 0

  validation {
    condition     = var.openai_compatible_target_port == 0 || (floor(var.openai_compatible_target_port) == var.openai_compatible_target_port && var.openai_compatible_target_port >= 1 && var.openai_compatible_target_port <= 65535)
    error_message = "openai_compatible_target_port must be 0 (unset) or a port from 1 to 65535."
  }
}

variable "openai_compatible_egress_cidrs" {
  description = "Private ranges, in CIDR form, the gateway may reach the server at when openai_compatible_api_base is not an in-cluster Service (an internal load balancer, an on-prem address). NetworkPolicy cannot match a DNS name, so a hostname needs the ranges it resolves to. None for a public endpoint on 443, which the gateway's existing egress rule reaches. Ignored for an in-cluster Service."
  type        = list(string)
  default     = []
}

variable "openai_compatible_ca_secret_name" {
  description = "Name of the Secret, in the agent's namespace, holding the PEM CA that signed the server's TLS certificate, under the key `ca.crt`. The gateway trusts it for this server only. Empty: the gateway's default CAs. Terraform only names it; create the Secret yourself."
  type        = string
  default     = ""
  validation {
    condition     = var.openai_compatible_ca_secret_name == "" || (can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", var.openai_compatible_ca_secret_name)) && length(var.openai_compatible_ca_secret_name) <= 253)
    error_message = "openai_compatible_ca_secret_name must be a valid Kubernetes Secret name (lowercase DNS subdomain)."
  }
}

variable "litellm_redaction" {
  description = "Redaction of every request body the LiteLLM gateway forwards to a provider: the chart's litellm.redaction values, on by default as in the chart: enabled unset (null) leaves the chart default, true or false is passed to the chart, and false turns it off. ip_action is pseudonym, mask or off for IPv4 and IPv6 literals; unset (null) means off when enabled is unset, with the trace log still pseudonymising them, and pseudonym when enabled is set true explicitly, as before the default changed; allow_cidrs lists the networks the model must still see; each rule has a name, exactly one of pattern (a Python regular expression) or literal, and an action of mask (the chart's default when unset) or pseudonym. A litellm.redaction key set in extra_helm_values still wins. What is and is not redacted: the site's inference-gateway page, \"Redaction at the gateway\"."
  type = object({
    enabled     = optional(bool)
    ip_action   = optional(string)
    allow_cidrs = optional(list(string), [])
    rules = optional(list(object({
      name    = string
      pattern = optional(string)
      literal = optional(string)
      action  = optional(string)
    })), [])
  })
  nullable = false
  default  = {}

  # The same checks as the chart's templates/litellm.yaml, so a bad value fails
  # the plan rather than the helm_release apply. Only while enabled: the chart
  # reads none of these when redaction is off, and a leftover value must not
  # stop an upgrade or a destroy.
  validation {
    condition     = !coalesce(var.litellm_redaction.enabled, true) || contains(["mask", "pseudonym", "off"], var.litellm_redaction.ip_action == null ? "off" : var.litellm_redaction.ip_action)
    error_message = "litellm_redaction.ip_action must be one of mask, pseudonym, off."
  }

  validation {
    # Terraform reads 010.0.0.0/8 as 10.0.0.0/8; the redactor's ipaddress
    # refuses a leading-zero IPv4 octet and stops the gateway pod.
    condition     = !coalesce(var.litellm_redaction.enabled, true) || alltrue([for c in var.litellm_redaction.allow_cidrs : can(cidrhost(c, 0)) && (strcontains(c, ":") || !can(regex("(^|\\.)0[0-9]", c)))])
    error_message = "litellm_redaction.allow_cidrs must hold networks in CIDR form, such as 127.0.0.0/8 or fd00::/8."
  }

  validation {
    condition     = !coalesce(var.litellm_redaction.enabled, true) || alltrue([for r in var.litellm_redaction.rules : can(regex("^[A-Za-z0-9][A-Za-z0-9_.-]*$", r.name))])
    error_message = "Each litellm_redaction.rules name must start with a letter or digit and use only letters, digits, _ . -"
  }

  validation {
    condition     = !coalesce(var.litellm_redaction.enabled, true) || alltrue([for r in var.litellm_redaction.rules : (r.pattern == null) != (r.literal == null) && length(compact([r.pattern, r.literal])) == 1])
    error_message = "Each litellm_redaction.rules entry needs exactly one of pattern or literal, and it must not be empty."
  }

  validation {
    # Only null means unset: coalesce would read "" as unset too, and the
    # redactor refuses an empty action at startup.
    condition     = !coalesce(var.litellm_redaction.enabled, true) || alltrue([for r in var.litellm_redaction.rules : contains(["mask", "pseudonym"], r.action == null ? "mask" : r.action)])
    error_message = "Each litellm_redaction.rules action must be mask or pseudonym."
  }
}

variable "api_server_key" {
  description = "API_SERVER_KEY for the agent harness (required; stored in the platform-agent-secrets Secret)"
  type        = string
  sensitive   = true

  validation {
    # The chart now generates the key when none is supplied, and carries an
    # existing install's key forward (#10237), so an empty value no longer
    # breaks the agent. It stays required as this composition's hard stop
    # for an apply run without the install's secrets exported (a
    # generate-only recipe run in a new shell, a hand-run repair apply):
    # that apply would also drop every empty provider key from the Secret
    # the chart renders from local.credentials, and on a fresh install it
    # would silently take a generated door key. The composition can't tell
    # those cases apart without reading the cluster.
    condition     = length(var.api_server_key) > 0
    error_message = "api_server_key must be non-empty: an apply without it is usually one run without the install's secrets exported, which would also drop the model-provider keys from the platform-agent Secret. Export the install's secrets and apply again."
  }
}

variable "anthropic_api_key" {
  description = "ANTHROPIC_API_KEY model-provider credential (optional; omitted from the Secret when empty)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "gemini_api_key" {
  description = "GEMINI_API_KEY model-provider credential (optional; omitted from the Secret when empty)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "openai_api_key" {
  description = "OPENAI_API_KEY model-provider credential (optional; omitted from the Secret when empty)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "openai_compatible_api_key" {
  description = "The openai_compatible server's API key, stored as OPENAI_COMPATIBLE_API_KEY (optional; omitted from the Secret when empty). The gateway sends it to that server only."
  type        = string
  sensitive   = true
  default     = ""
}

variable "enable_google_chat" {
  description = "Provision the Google Chat backend (Pub/Sub topic and subscription, Chat APIs) and enable the CR's googleChat integration with the created topic/subscription."
  type        = bool
  default     = false
}

variable "chat_project_id" {
  description = "GCP project hosting the Google Workspace Chat app and its Pub/Sub topic and subscription when enable_google_chat is true. Empty (default) uses project_id. When set to a different project (including one in another GCP organization), the composition enables the Chat, Workspace Add-ons, and Pub/Sub APIs there, creates a dedicated Chat service account (chat_service_account_id, default kubeagents-chat-gsa) in that project, grants the Platform Agent GSA roles/iam.serviceAccountTokenCreator on it, and binds the Pub/Sub subscription to it unless chat_manage_project is false."
  type        = string
  default     = ""
  nullable    = false

  validation {
    condition     = var.chat_project_id == "" || can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.chat_project_id))
    error_message = "chat_project_id must be empty or a valid GCP project ID (6–30 lowercase letters, digits, or hyphens, starting with a letter and ending with a letter or digit)."
  }
}

variable "chat_manage_project" {
  description = "Enable the Google Chat, Google Workspace Add-ons, and Pub/Sub APIs and provision the Pub/Sub topic, subscription, dedicated Chat service account (when chat_project_id differs from project_id), and IAM bindings in the Chat project when enable_google_chat is true. Set false when the installing identity cannot administer the Chat project and a project admin has provisioned them out of band."
  type        = bool
  default     = true
  nullable    = false
}

variable "google_chat_allowed_users" {
  description = "Google Chat users allowed to talk to the agent (empty list = all users allowed). Only used when enable_google_chat is true."
  type        = list(string)
  default     = []
}

variable "google_chat_home_channel" {
  description = "Google Chat space the agent posts unsolicited messages to (e.g. cron findings). Empty leaves it unset. Only used when enable_google_chat is true."
  type        = string
  default     = ""
}

variable "google_chat_home_channel_policy" {
  description = "\"auto\" (also empty) or \"manual\". With google_chat_home_channel empty, \"auto\" lets the A2A gateway make the space of the first top-level mention of the agent in a named space the home channel; \"manual\" leaves google_chat_home_channel alone to decide. A set google_chat_home_channel wins under either. Only used when enable_google_chat is true."
  type        = string
  default     = ""
  validation {
    condition     = contains(["", "auto", "manual"], var.google_chat_home_channel_policy)
    error_message = "google_chat_home_channel_policy must be \"\", \"auto\" or \"manual\"."
  }
}

variable "google_chat_mode" {
  description = "Google Chat output verbosity: 'default' (quiet) or 'debug' (surfaces tool progress, memory reviews, and approval cards). Mirrors GOOGLE_CHAT_MODE."
  type        = string
  default     = "default"

  validation {
    condition     = contains(["default", "debug"], var.google_chat_mode)
    error_message = "google_chat_mode must be 'default' or 'debug'."
  }
}

variable "enable_slack" {
  description = "Enable the agent's Slack integration. Slack needs no GCP resources — this only writes the bot/app tokens into the credentials Secret and turns on the CR's slack section. The Slack app itself (Socket Mode, bot scopes, workspace install) is a manual step; see INSTALL.md."
  type        = bool
  default     = false
}

variable "slack_bot_token" {
  description = "SLACK_BOT_TOKEN stored in the credentials Secret: one xoxb-... token, or several comma-separated, one per Slack workspace the agent serves. Only used when enable_slack is true."
  type        = string
  sensitive   = true
  default     = ""
}

variable "slack_app_token" {
  description = "SLACK_APP_TOKEN (xapp-...) stored in the credentials Secret. Only used when enable_slack is true."
  type        = string
  sensitive   = true
  default     = ""
}

variable "session_kv_api_key" {
  description = "Existing SESSION_KV_API_KEY to keep, for adopting a cluster whose Secret already holds one. Empty generates a fresh value (the right choice for a new install)."
  type        = string
  sensitive   = true
  default     = ""
}

variable "session_kv_salt" {
  description = "Existing SESSION_KV_SALT to keep, for adopting a cluster whose Secret already holds one. Rotating the salt re-anonymises every chat user, so an adoption must pass the live value; empty generates a fresh one."
  type        = string
  sensitive   = true
  default     = ""
}

variable "slack_allowed_users" {
  description = "Slack member IDs (e.g. U0123ABCD; not emails) allowed to talk to the agent (empty list = every workspace member allowed). Only used when enable_slack is true."
  type        = list(string)
  default     = []
}

variable "slack_home_channel" {
  description = "Slack channel ID the agent posts unsolicited messages to. Empty leaves it unset."
  type        = string
  default     = ""
}

variable "slack_home_channel_name" {
  description = "Human-readable name of the Slack home channel. Empty leaves it unset."
  type        = string
  default     = ""
}

variable "slack_home_channel_policy" {
  description = "\"auto\" (also empty) or \"manual\". With Slack on the gateway (Google Chat not enabled) and slack_home_channel empty, \"auto\" lets the A2A gateway make the channel of the first top-level mention of the agent the home channel; \"manual\" leaves slack_home_channel alone to decide. A set slack_home_channel wins under either. Only used when enable_slack is true."
  type        = string
  default     = ""
  validation {
    condition     = contains(["", "auto", "manual"], var.slack_home_channel_policy)
    error_message = "slack_home_channel_policy must be \"\", \"auto\" or \"manual\"."
  }
}

variable "chat_topic_name" {
  description = "Pub/Sub topic for Google Chat events. The default matches the chat-pubsub module and the chart."
  type        = string
  default     = "platform-agent-chat-events"
}

variable "chat_subscription_name" {
  description = "Pub/Sub subscription for Google Chat events."
  type        = string
  default     = "platform-agent-chat-events-sub"
}

variable "hermes_dashboard_enabled" {
  description = "Whether the Hermes Web UI dashboard is enabled on the agent. null leaves the field out of the CR so the CRD default (true) applies."
  type        = bool
  default     = null
}

variable "web_console_enabled" {
  description = "Whether to deploy the in-cluster web console, a browser chat page for the Platform Agent reached by kubectl port-forward. Maps to the chart's webConsole.enabled."
  type        = bool
  default     = false
}

variable "memory_enabled" {
  description = "Whether agent memory persistence is enabled. null defers to the CRD default (false)."
  type        = bool
  default     = null
}

variable "memory_provider" {
  description = "Agent memory provider (multiuser_memory, kube_agents_memory, hindsight, none, ...). Empty defers to the CRD default. Selecting a hindsight-backed provider makes the chart render the Hindsight store automatically."
  type        = string
  default     = ""
}

variable "user_profile_enabled" {
  description = "Whether per-user profiles are enabled in agent memory. null defers to the CRD default (false)."
  type        = bool
  default     = null
}

variable "github_repo" {
  description = "Target GitOps repository for the agent's GitHub integration (owner/repo or a github.com URL). On a GitHub Enterprise Server (gitops_host set), owner/repo on the instance, not a URL. Empty leaves the GitHub integration unconfigured. Independent of enable_github_minter, which only provisions the minter's GCP identity."
  type        = string
  default     = ""
}

variable "gitops_forge" {
  description = "Which forge holds the GitOps repository: github (the default; github_repo and the GitHub App minter, on github.com or, with gitops_host, on a GitHub Enterprise Server), gitlab (gitlab_repo, with the access token in the Kubernetes Secret gitlab_token_secret_name names), bitbucket (Bitbucket Cloud, at bitbucket.org) or bitbucket-datacenter (gitops_repo_path, with the token in the Secret gitops_token_secret_name names). A gitlab or Bitbucket install, and a github install with gitops_host, declare one forge and its gitops repository through spec.integration.forges/repositories. A gitlab or Bitbucket install must leave github_repo and enable_github_minter unset."
  type        = string
  default     = "github"
  validation {
    condition     = contains(["github", "gitlab", "bitbucket", "bitbucket-datacenter"], var.gitops_forge)
    error_message = "gitops_forge must be github, gitlab, bitbucket or bitbucket-datacenter."
  }
}

variable "gitops_host" {
  description = "Hostname of the forge holding the GitOps repository: with gitops_forge = github, a GitHub Enterprise Server (e.g. github.example.com); with gitops_forge = gitlab, a self-managed GitLab instance (e.g. gitlab.example.com); with gitops_forge = bitbucket-datacenter, the instance's hostname (required; the instance must serve at the root path on port 443). Bitbucket Cloud (bitbucket) takes no host. Empty is the forge's own host (github.com or gitlab.com). A bare hostname: no scheme, path or port. For github, a host that GitHub operates (github.com, githubusercontent.com, ghe.com and the like) is refused. On a GitHub Enterprise Server the composition declares the github forge at this host in spec.integration.forges, with github_repo's owner as its namespace, and the chart points the token minter at https://<host>/api/v3."
  type        = string
  default     = ""
  validation {
    condition     = var.gitops_host == "" || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.gitops_host))
    error_message = "gitops_host must be a bare lowercase hostname, with no scheme, path or port."
  }
}

variable "gitlab_repo" {
  description = "The GitOps repository on GitLab, as the project's full path (group/subgroup/project) or its URL. Read only when gitops_forge is gitlab."
  type        = string
  default     = ""
}

variable "gitlab_token_secret_name" {
  description = "Name of the Kubernetes Secret, in the agent's namespace, holding the GitLab access token under the key `token`. The installer creates it from a prompt or a token file after the apply; Terraform only names it, so the token never reaches the plan or the state. Read only when gitops_forge is gitlab."
  type        = string
  default     = "gitlab-forge-token"
  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", var.gitlab_token_secret_name)) && length(var.gitlab_token_secret_name) <= 253
    error_message = "gitlab_token_secret_name must be a valid Kubernetes Secret name (lowercase DNS subdomain)."
  }
}

variable "gitlab_ca_secret_name" {
  description = "Name of the Secret, in the agent's namespace, holding the PEM CA that signed a self-managed GitLab's TLS certificate, under the key `ca.crt`. A Secret, so changing the CA needs the same rights as changing the token. The broker trusts it for the GitLab host only. Empty: the system CAs only. The installer creates it from --gitops-ca-file; Terraform only names it. Read only when gitops_forge is gitlab."
  type        = string
  default     = ""
  validation {
    condition     = var.gitlab_ca_secret_name == "" || (can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", var.gitlab_ca_secret_name)) && length(var.gitlab_ca_secret_name) <= 253)
    error_message = "gitlab_ca_secret_name must be a valid Kubernetes Secret name (lowercase DNS subdomain)."
  }
}

variable "gitops_repo_path" {
  description = "The GitOps repository on a Bitbucket forge: workspace/repo-slug on Bitbucket Cloud (bitbucket), PROJECTKEY/repo-slug on Bitbucket Data Center (bitbucket-datacenter). Read only when gitops_forge is bitbucket or bitbucket-datacenter; a GitLab install names its project in gitlab_repo."
  type        = string
  default     = ""
}

variable "gitops_token_secret_name" {
  description = "Name of the Kubernetes Secret, in the agent's namespace, holding a Bitbucket forge's token under the key `token`, and an optional read-only token for context repositories under `read-token`. Empty is bitbucket-forge-token. The installer creates it from a prompt or a token file after the apply; Terraform only names it, so the token never reaches the plan or the state. Read only when gitops_forge is bitbucket or bitbucket-datacenter."
  type        = string
  default     = ""
  validation {
    condition     = var.gitops_token_secret_name == "" || (can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", var.gitops_token_secret_name)) && length(var.gitops_token_secret_name) <= 253)
    error_message = "gitops_token_secret_name must be a valid Kubernetes Secret name (lowercase DNS subdomain)."
  }
}

variable "gitops_ca_secret_name" {
  description = "Name of the Secret, in the agent's namespace, holding the PEM CA that signed a Bitbucket Data Center instance's TLS certificate, under the key `ca.crt`. The broker trusts it for that host only. Empty: the system CAs only. Read only when gitops_forge is bitbucket-datacenter."
  type        = string
  default     = ""
  validation {
    condition     = var.gitops_ca_secret_name == "" || (can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", var.gitops_ca_secret_name)) && length(var.gitops_ca_secret_name) <= 253)
    error_message = "gitops_ca_secret_name must be a valid Kubernetes Secret name (lowercase DNS subdomain)."
  }
}

variable "gitops_identity" {
  description = "Bitbucket only: the account the forge's token acts as, written to the forge's identity field. On Bitbucket Cloud, the account UUID, needed for a workspace, project or repository access token, which cannot name its own account; an API token needs none. On Bitbucket Data Center, rarely needed: the broker reads the login from the X-AUSERNAME response header. Empty: none."
  type        = string
  default     = ""
}

variable "github_ca_secret_name" {
  description = "Name of the Secret, in the agent's namespace, holding the PEM CA that signed a GitHub Enterprise Server's TLS certificate, under the key `ca.crt`. The credential broker trusts it for the instance's host only. The chart's token minter trusts it for all of its outbound calls, and reads it when it starts, so restart the minter after the Secret changes. Empty: the system CAs only. The installer creates it from --gitops-ca-file and restarts the minter; Terraform only names it. Read only when gitops_forge is github and gitops_host is set."
  type        = string
  default     = ""
  validation {
    condition     = var.github_ca_secret_name == "" || (can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$", var.github_ca_secret_name)) && length(var.github_ca_secret_name) <= 253)
    error_message = "github_ca_secret_name must be a valid Kubernetes Secret name (lowercase DNS subdomain)."
  }
}

variable "enable_github_minter" {
  description = "Provision the GitHub token minter: its GCP resources (service account, KMS key ring and signing key) and, through the chart, its Kubernetes workload. Requires github_repo in owner/repo (or github.com URL) form. The App private key must be imported into the KMS key before the minter goes Ready. On a GitHub Enterprise Server (gitops_host set) the App is created on the instance, and the chart points the minter at the instance, with the CA that github_ca_secret_name names."
  type        = bool
  default     = false
}

variable "github_minter_kms_keyring" {
  description = "Cloud KMS key ring holding the GitHub minter's signing key."
  type        = string
  default     = "github-token-minter-keyring"
}

variable "github_minter_kms_key" {
  description = "Cloud KMS asymmetric signing key the minter signs GitHub App JWTs with. The App private key is imported into it outside Terraform."
  type        = string
  default     = "github-token-minter-key"
}

variable "github_minter_shared_kms_key" {
  description = "A minter signing key this install shares on purpose, as <keyring>/<key>: one provisioned for the project outside any install, as the CI pool projects' is. lifecycle.sh's adoption step imports a minter key ring or key that another install's labels claim, or that carries no owner labels, only when it is the one named here. Empty adopts only this install's own. When it names the key this install uses, the composition sets no owner labels on that key, so they stay its owner's."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^$|^[a-zA-Z0-9_-]{1,63}/[a-zA-Z0-9_-]{1,63}$", var.github_minter_shared_kms_key))
    error_message = "github_minter_shared_kms_key must be empty or <keyring>/<key>."
  }
}

variable "github_minter_adopt_unlabelled_kms_key" {
  description = "A minter signing key with no owner labels that this install adopts as its own, as <keyring>/<key>. The installer sets it when the key ring and key were named explicitly (KMS_KEYRING and KMS_KEY), and the apply then labels the key as this install's. A key another install's labels claim is refused whatever this says. Terraform itself reads nothing from it."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^$|^[a-zA-Z0-9_-]{1,63}/[a-zA-Z0-9_-]{1,63}$", var.github_minter_adopt_unlabelled_kms_key))
    error_message = "github_minter_adopt_unlabelled_kms_key must be empty or <keyring>/<key>."
  }
}

variable "github_app_id" {
  description = "GitHub App ID the minter signs as. Set, the chart creates the github-app-credentials Secret; empty, that Secret must already exist in the release namespace before the minter pod can start."
  type        = string
  default     = ""
}

variable "enable_backup_agent" {
  description = "Enable the Backup for GKE agent on the cluster (the BackupRestore addon). It costs nothing until a BackupPlan targets the cluster, but it must be on before enable_gke_backup_plan can work."
  type        = bool
  default     = true
}

variable "enable_gke_backup_plan" {
  description = "Create a scheduled BackupPlan for the release namespace (opt-in). Backups include Secrets and volume data and are billed per backed-up pod and per GB of snapshot storage."
  type        = bool
  default     = false
}

variable "backup_cron_schedule" {
  description = "Cron schedule for automatic backups (5 fields). Only used when enable_gke_backup_plan is true."
  type        = string
  default     = "0 2 * * *"
}

variable "backup_retain_days" {
  description = "How many days each backup is retained. Only used when enable_gke_backup_plan is true."
  type        = number
  default     = 30
}

variable "backup_encryption_key" {
  description = "Optional Cloud KMS CryptoKey path encrypting the backups (projects/P/locations/L/keyRings/R/cryptoKeys/K). Empty uses Google-managed encryption. A CMEK key cannot later be removed from an existing plan."
  type        = string
  default     = ""
}

variable "install_helm_releases" {
  description = "Install the cert-manager and kube-agents Helm releases on the cluster this configuration creates. Set to false to build only the Google Cloud side (APIs, cluster, IAM, Pub/Sub, the minter) and install the charts from a separate pipeline: the kube_agents_helm_release, kube_agents_helm_values and cert_manager_helm_release outputs carry what that pipeline needs (the values output is sensitive: it holds every credential the install was given), and the Helm provider is then never used, so this run need not reach the cluster's control plane. Turning it off on an install whose releases Terraform already manages uninstalls them on the next apply; remove them from state first (terraform state rm) to hand them to the other pipeline. install.sh and upgrade.sh always install the charts; lifecycle.sh apply works with it off, and lifecycle.sh destroy still tries to reach the cluster to delete the PlatformAgent."
  type        = bool
  default     = true
  nullable    = false
}

variable "enable_cert_manager" {
  description = "Install cert-manager, which issues the serving certificate for the operator's admission webhooks. Set to false when the target cluster already runs cert-manager: Terraform does not detect an existing install and the apply fails on the existing CRDs (install.sh probes for one on the existing-cluster path and sets this for you). Turning this off with enable_webhooks left on leaves the webhooks without a certificate."
  type        = bool
  default     = true
}

variable "cert_manager_version" {
  description = "cert-manager chart version. At the default, an install that is not mirrored pulls each cert-manager image by the tag and digest images.json pins; at another version it pulls the tags of that chart version, with no digest. Values below 1.15.x need the crds.enabled key in main.tf renamed back to installCRDs."
  type        = string
  default     = "v1.21.4"
}

variable "enable_webhooks" {
  description = "Enable the operator's PlatformAgent admission webhooks (defaulting, validation, delete protection). Requires cert-manager in the cluster — either enable_cert_manager or a pre-existing install."
  type        = bool
  default     = true
}

variable "enable_pubsub_platform" {
  description = "Enable the Pub/Sub platform adapter AgentPlugin (opens event listeners for Cloud Pub/Sub subscriptions)."
  type        = bool
  default     = false
}

variable "enable_stockout_investigator" {
  description = "Enable the GKE Stockout Investigator AgentPlugin (diagnoses autoscaler capacity failures and proposes GitOps PRs, or posts chat-only diagnostic reports without a GitOps repository). Automatically enables the `pubsub-platform` adapter (`AgentPlugin/pubsubplatform`) for alert ingress."
  type        = bool
  default     = false
}

variable "stockout_pubsub_topic" {
  description = "Pub/Sub topic for GKE stockout alerts. Only used when enable_stockout_investigator is true."
  type        = string
  default     = "gke-stockout-alerts-topic"
}

variable "stockout_pubsub_subscription" {
  description = "Pub/Sub subscription for GKE stockout alerts. Only used when enable_stockout_investigator is true."
  type        = string
  default     = "gke-stockout-alerts-sub"
}

variable "stockout_pubsub_sink" {
  description = "Log sink name for GKE stockout alerts. Only used when enable_stockout_investigator is true."
  type        = string
  default     = "gke-stockout-alerts-sink"
}

variable "stockout_pubsub_sink_test_log_only" {
  description = "Narrow the stockout sink to the synthetic `test-stockout` log, so it exports no cluster-autoscaler entry. Only used when enable_stockout_investigator is true. Leave it false on an install that must investigate real stockouts: with true, a capacity failure of the cluster starts no investigation. For a deployment that exercises the alert path with synthetic alerts only."
  type        = bool
  default     = false
}

variable "stockout_pubsub_sink_writer_identity_override" {
  description = "The principal to grant roles/pubsub.publisher on the stockout topic, overriding the service-<project-number>@gcp-sa-logging.iam.gserviceaccount.com derived for the sink. Include the \"serviceAccount:\" prefix. Only used when enable_stockout_investigator is true. Because the publish grant precedes the sink, a project where Logging reports some other writer identity fails the sink's postcondition until this override moves the grant and check onto the identity Logging reported (data.google_project.stockout omits depends_on on required APIs so the derived identity stays known at plan time across API changes, and setting this override pins member statically too). Through the install.sh / upgrade.sh front doors, set it as TF_VAR_stockout_pubsub_sink_writer_identity_override in install.env rather than in terraform.tfvars (the front doors regenerate terraform.tfvars wholesale on every run). A hand-driven apply sets it in terraform.tfvars instead. Leave null unless an apply has told you to set it."
  type        = string
  default     = null

  validation {
    condition     = var.stockout_pubsub_sink_writer_identity_override == null || var.stockout_pubsub_sink_writer_identity_override == "" || can(regex("^serviceAccount:.+@.+$", var.stockout_pubsub_sink_writer_identity_override))
    error_message = "stockout_pubsub_sink_writer_identity_override must carry the \"serviceAccount:\" prefix, as writer_identity does. Leave it unset, or empty, to use the derived identity."
  }
}

variable "stockout_pubsub_sink_drain_duration" {
  description = "How long a destroy waits, after deleting the stockout sink, before removing the topic and the sink's publish grant. Only used when enable_stockout_investigator is true. Cloud Logging keeps exporting for some minutes after a sink is deleted, and an export that lands in that gap mails every project owner a sink configuration error. The 120s default is a chosen margin rather than a measured convergence time; raise it if the mail still arrives (apply first so time_sleep records the new destroy_duration in state before running destroy)."
  type        = string
  default     = "120s"

  validation {
    condition     = can(regex("^[0-9]+(\\.[0-9]+)?(ms|s|m|h)$", var.stockout_pubsub_sink_drain_duration))
    error_message = "stockout_pubsub_sink_drain_duration must be a number followed by one of ms, s, m or h, e.g. 120s or 2m. time_sleep does not accept the multi-unit form (2m30s). An empty value is not the default: remove a blank TF_VAR_ line rather than exporting \"\"."
  }
}

variable "stockout_pubsub_logging_identity_propagation_duration" {
  description = "How long the apply waits, after asking Service Usage to mint the project's Logging service agent, before granting it publisher on the stockout topic. Only used when enable_stockout_investigator is true. A project that did not already have the agent cannot bind it the instant the call returns, so the wait is a timer keyed on both the minted identity and this duration. The 60s default is a chosen margin; raise it if the grant still fails with a missing service account, or lower it before the first apply that carries the wait on a project whose Logging agent already exists."
  type        = string
  default     = "60s"

  validation {
    condition     = can(regex("^[0-9]+(\\.[0-9]+)?(ms|s|m|h)$", var.stockout_pubsub_logging_identity_propagation_duration))
    error_message = "stockout_pubsub_logging_identity_propagation_duration must be a number followed by one of ms, s, m or h, e.g. 60s or 2m. time_sleep does not accept the multi-unit form (1m30s). An empty value is not the default: remove a blank TF_VAR_ line rather than exporting \"\"."
  }
}

variable "enable_profile_skill_metric" {
  description = "Create the log-based metric <cluster>-profile-worker-reported-skill-calls, which counts the skill calls of profile tasks from the worker's own log line. The applying identity needs the logging.logMetrics permissions (create, get, update and delete), which roles/editor holds. Set false for an identity without them, or for a project that already holds a metric of that name which this install did not create. Set false on an install that created the metric, the next apply deletes it."
  type        = bool
  default     = true
}

variable "enable_drift_pubsub" {
  description = "Provision the drift detector's audit-log ingress (drift-pubsub module): the GKE audit-log Log Router sink (and, on an install whose scope lists other projects, one more in each of them, routed into the same topic, which needs logging.sinks.create, the project's number and its Logging service agent there), the drift-audit Pub/Sub topic and pull subscription, and the sink-writer publisher and agent-GSA subscriber/viewer IAM. Exports every GKE cluster in the project (the module's cluster_names default) and in each project the scope lists. The three names are the drift_pubsub_topic, drift_pubsub_subscription and drift_pubsub_sink variables below; the module's retention, backoff and cluster_names knobs are not re-exposed here. Provisions the detector's input only: k8s-operator/cmd/drift-detector ships in the images and starts when the PlatformAgent sets spec.harness.driftDetector.enabled, which is the enable_drift_detector variable below; with this flag on it passes the subscription's name into that block, so a renamed subscription is the one the detector reads (docs/designs/drift-detection.md). The installer front doors write this variable into terraform.tfvars only when ENABLE_DRIFT_DETECTOR is true, so that an install already turning the ingress on through a TF_VAR_enable_drift_pubsub line in install.env keeps it: a tfvars key beats TF_VAR_, and writing false unconditionally would destroy that install's sinks, topic and subscription on its next upgrade."
  type        = bool
  default     = false
}

variable "drift_pubsub_topic" {
  description = "Pub/Sub topic the drift audit-log sink publishes to. Only used when enable_drift_pubsub is true. One fixed default per project, while Terraform state is kept per cluster, so a second install in the project meets a topic of this name that exists and is not in its state. lifecycle.sh refuses that apply (guard_drift_adoption) rather than importing it, because an import cannot tell a topic an earlier install left behind from one another live install owns, and taking over the second splits the project's audit records between the two detectors and deletes all three on this install's teardown. The second install names its own topic, subscription and sink, or deletes the leftovers; the guard prints both."
  type        = string
  default     = "platform-agent-drift-audit"
}

variable "drift_pubsub_subscription" {
  description = "Pub/Sub pull subscription the drift detector reads from. Only used when enable_drift_pubsub is true. Guarded by name the way drift_pubsub_topic is, so a second install in the project names its own. This is the one of the three whose sharing is silent while both installs are up: Pub/Sub delivers each record to ONE reader of a subscription, so two detectors on this one each see about half the project's drift and both stay Ready."
  type        = string
  default     = "platform-agent-drift-audit-sub"
}

variable "drift_pubsub_sink" {
  description = "Log Router sink exporting mutating GKE audit-log calls to the drift topic. Only used when enable_drift_pubsub is true. Guarded by name the way drift_pubsub_topic is, so a second install in the project names its own."
  type        = string
  default     = "platform-agent-drift-audit-sink"
}

variable "drift_pubsub_topic_publishers" {
  description = "IAM members granted roles/pubsub.publisher on the drift topic, on top of the sink's own writer identity. Only used when enable_drift_pubsub is true, and empty on an install: the Log Router is what should be putting audit records on this topic, and a member here can make the detector report a change nobody made. The evaluation pool sets it to its CI runners so a bench case can publish synthetic records and exercise the classifier, which it cannot reach any other way — every identity a bench run can authenticate as is a service account the classifier is right to drop. The agent's own service account does not belong here; it already reads this stream."
  type        = list(string)
  default     = []
}

variable "drift_pubsub_sink_writer_identity_override" {
  description = "The principal to grant roles/pubsub.publisher on the drift topic, overriding the service-<project-number>@gcp-sa-logging.iam.gserviceaccount.com the drift-pubsub module derives. Include the \"serviceAccount:\" prefix. Only used when enable_drift_pubsub is true. Exists because the module derives that identity rather than reading it off the sink, so the grant can precede the sink: a project where Logging reports some other writer identity fails the sink's postcondition, and with nothing to set here it would fail it on every later plan of this composition too, taking the whole apply with it. The failed apply leaves the sink created and exporting without the publish role, which mails every project owner until this is set or the sink is deleted, so it is the fix to reach for first rather than at leisure. Through the install.sh / upgrade.sh front doors, set it as a TF_VAR_drift_pubsub_sink_writer_identity_override line in install.env rather than in terraform.tfvars: write_tfvars_from_state regenerates that file wholesale on every front-door run and never writes this key, so a hand-added one is lost on the next run and the failure returns. A hand-driven apply sets it in terraform.tfvars instead. Leave null unless an apply has told you to set it; the error names the value to use."
  type        = string
  default     = null
}

variable "drift_pubsub_source_exclude_projects" {
  description = "Projects the scope lists whose audit logs the drift topic must NOT receive, comma- or space-separated project IDs. Each stays in the scope (its clusters are still read and get Cluster Agent profiles) and gets no drift audit-log sink, no Logging service agent mint and no publish grant: the lever for a project where the identity applying cannot mint the agent or write the sink, which would otherwise stop the apply at that project. Empty, the default, exports every project scope_export_projects lists that no scope.exclude.projects glob matches. Reaches a front-door install as a TF_VAR_drift_pubsub_source_exclude_projects line in install.env."
  type        = string
  default     = ""
  nullable    = false

  validation {
    condition     = alltrue([for p in split(",", replace(trimspace(var.drift_pubsub_source_exclude_projects), "/\\s+/", ",")) : p == "" || can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", p))])
    error_message = "drift_pubsub_source_exclude_projects is a comma- or space-separated list of GCP project IDs (6 to 30 characters: lowercase letters, digits and hyphens, starting with a letter)."
  }
}

variable "drift_pubsub_source_sink_writer_identity_overrides" {
  description = "Per project the scope lists, keyed by project ID, the principal to grant roles/pubsub.publisher on the drift topic instead of the service-<project-number>@gcp-sa-logging.iam.gserviceaccount.com the drift-pubsub module derives for that project's sink: drift_pubsub_sink_writer_identity_override for a source project. Only used when enable_drift_pubsub is true and the scope lists projects. A JSON object, {\"<project>\": \"serviceAccount:...\"}, rather than a map, because through the front doors it is a TF_VAR_ line in install.env (TF_VAR_drift_pubsub_source_sink_writer_identity_overrides='{\"<project>\":\"serviceAccount:...\"}') and a blanked line exports \"\", which a map-typed variable refuses as HCL and this one reads as no override, as its string sibling does. Include the \"serviceAccount:\" prefix. Set only when an apply's postcondition has told you to."
  type        = string
  default     = ""
  nullable    = false

  validation {
    condition     = trimspace(var.drift_pubsub_source_sink_writer_identity_overrides) == "" || try(alltrue([for project, member in tomap(jsondecode(var.drift_pubsub_source_sink_writer_identity_overrides)) : member == "" || can(regex("^serviceAccount:.+@.+$", member))]), false)
    error_message = "drift_pubsub_source_sink_writer_identity_overrides is a JSON object of project ID to principal, each principal carrying the \"serviceAccount:\" prefix (or empty for no override), or an empty string."
  }
}

variable "drift_pubsub_sink_drain_duration" {
  description = "How long a destroy waits, after deleting the drift sink, before removing the topic and the sink's publish grant, and how long a scope shrink waits between deleting a removed project's sink and revoking its grant. Only used when enable_drift_pubsub is true. Cloud Logging keeps exporting for some minutes after a sink is deleted, and an export that lands in that gap mails every project owner a sink configuration error. The module's 120s default is a chosen margin rather than a measured convergence time, so raise it if the mail still arrives and lower it only to trade that risk for a faster teardown. Through the install.sh / upgrade.sh front doors, set it as a TF_VAR_drift_pubsub_sink_drain_duration line in install.env; the front doors regenerate terraform.tfvars wholesale on every run and never write this key, so a hand-added one does not survive. Setting it is not enough on its own: time_sleep reads destroy_duration from state when it is destroyed, because a provider's delete is handed prior state and no configuration, and uninstall.sh runs no apply before the destroy -- so a value raised and taken straight to uninstall.sh waits the 120s already in state and the mail arrives anyway. Run upgrade.sh (or lifecycle.sh apply) in between. Raising it after a teardown has already mailed is therefore too late for that teardown; the time to set it is at install."
  type        = string
  default     = "120s"
}

variable "drift_pubsub_logging_identity_propagation_duration" {
  description = "How long the apply waits, after asking Service Usage to mint the project's Logging service agent, before granting it publisher on the drift topic. Only used when enable_drift_pubsub is true. A project that did not already have the agent cannot bind it the instant the call returns, and the apply fails with \"Service account service-<project-number>@gcp-sa-logging.iam.gserviceaccount.com does not exist\" -- about one project in five, leaving the topic created and neither the grant nor the sink. The module's 60s default is a chosen margin rather than a measured propagation time, so raise it if an apply still fails that way; the raised value is paid on the re-apply, because the module keys the wait on this value and not only on the identity. Paid on the first apply that carries the wait -- the first apply with enable_drift_pubsub on, and on an install that already had the ingress, the next apply of any kind after this version lands -- and after that only on an apply that re-mints the Logging identity or changes this value, the two things the wait is keyed on. A project whose Logging agent already exists gains nothing from it, and lowering the value before the first apply that carries the wait is how it keeps the time. Lowering it afterwards refunds nothing: the wait is keyed on this value, so the change re-creates it and pays the new lower figure once, and only later waits are shorter. Through the install.sh / upgrade.sh front doors, set it as a TF_VAR_drift_pubsub_logging_identity_propagation_duration line in install.env; the front doors regenerate terraform.tfvars wholesale on every run and never write this key, so a hand-added one does not survive."
  type        = string
  default     = "60s"
}

variable "enable_drift_detector" {
  description = "Start the drift detector. Sets spec.harness.driftDetector.enabled on the PlatformAgent, which is what makes k8s-operator/cmd/drift-detector run: the binary ships in the images and stays stopped until this is true. Requires enable_drift_pubsub, which a precondition on the kube_agents_helm_values output enforces on every plan: the harness block carrying this field is written only when the ingress is on, so without it the composition would accept this variable and render nothing — an apply that succeeds, provisions nothing and starts nothing. Also requires project_id to be the project ID rather than the project number, a second precondition, because the operator refuses to start the detector on a numeric one (driftDetectorEnabled in k8s-operator/internal/controller/platformagent_manifests.go) and the ingress would bill for a stream nothing reads. The installer front doors turn this and enable_drift_pubsub on together from one ENABLE_DRIFT_DETECTOR key; the two variables are separate so that a hand-driven apply can still provision the audit-log ingress on its own."
  type        = bool
  default     = false
}

variable "platform_agent_storage_size" {
  description = "The PlatformAgent's spec.storage.size: the request of the agent's <name>-data claim and of the shell sandbox's data claim, which the operator gives the same size. The default is the operator's own default, and passes the chart nothing, so the CR carries no storage field. Raising it expands both existing claims online where their StorageClass sets allowVolumeExpansion; elsewhere the claims keep their size and the CR's DataVolumeNotExpanded condition says so. A claim cannot shrink, so the operator's admission webhook refuses a lower value, and returning to the default never shrinks a claim. Each GiB added counts twice against the project's disk quota, once for each claim. At most 64Ti, the largest persistent disk. Mirrors PLATFORM_AGENT_STORAGE_SIZE in install.env, and its default is DEFAULT_PLATFORM_AGENT_STORAGE_SIZE in install.defaults.env."
  type        = string
  default     = "50Gi"
  nullable    = false

  validation {
    condition     = can(regex("^[1-9][0-9]*(Mi|Gi|Ti)$", var.platform_agent_storage_size))
    error_message = "platform_agent_storage_size must be a whole number of Mi, Gi or Ti above zero, for example \"80Gi\". It sets the PlatformAgent CRD's spec.storage.size."
  }

  # 67108864 Mi is 64Ti, the largest persistent disk, the limit the admission
  # webhook, the chart and the installer also take. A value the grammar above
  # refuses passes here, so it is refused once.
  validation {
    condition     = try(tonumber(regex("^[0-9]+", var.platform_agent_storage_size)) * lookup({ Mi = 1, Gi = 1024, Ti = 1048576 }, regex("[MGT]i$", var.platform_agent_storage_size)) <= 67108864, true)
    error_message = "platform_agent_storage_size must be at most 64Ti, the largest persistent disk size."
  }
}

variable "platform_agent_sizing_profile" {
  description = "The PlatformAgent's spec.deployment.sizingProfile preset: \"small\", \"medium\", \"fleet\", \"auto\" (promotes as the fleet grows, at the thresholds in the sizing guide's tier table, under namespace ResourceQuota and LimitRange admission checks), or \"\" (passes nothing, which leaves small in effect). Default is \"auto\" so Terraform- and installer-managed installs scale runtime pods automatically as clusters grow. Separate from var.sizing_profile, which sizes Standard node pools. Mirrors PLATFORM_AGENT_SIZING_PROFILE in install.env, and its default is DEFAULT_PLATFORM_AGENT_SIZING_PROFILE in install.defaults.env."
  type        = string
  default     = "auto"
  nullable    = false

  validation {
    condition     = var.platform_agent_sizing_profile == "" || contains(["small", "medium", "fleet", "auto"], var.platform_agent_sizing_profile)
    error_message = "platform_agent_sizing_profile must be \"\", \"small\", \"medium\", \"fleet\", or \"auto\"."
  }
}

variable "extra_helm_values" {
  description = "Extra values for the kube-agents Helm release, covering chart settings this composition does not expose as its own variable (telemetry.otlpEndpoint, litellm.otel, the resource blocks, the PlatformAgent harness knobs). Passed as a second values document, so Helm deep-merges it key by key over the ones computed here and anything set wins. Setting a key the composition also computes — platformAgent.harness.clusterName, say — overrides it, which is rarely what you want."
  type        = any
  default     = {}
}

variable "disallow_secrets_read" {
  description = "Omit core secrets (get, list, watch) from the reader ClusterRole (spec.security.disallowSecretsRead on the PlatformAgent CR). Null leaves the field unset on the CR so new installs omit secrets and existing installs keep their current ClusterRole permissions."
  type        = bool
  default     = null
}
