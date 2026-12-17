locals {
  # A zonal Standard cluster this composition creates: one node in its default
  # pool (standard_node_count is per zone), too few for a three-server A2A bus.
  # An adopted cluster's node count is not known here, so it keeps the
  # operator's default, which holds a running bus at its count.
  bus_single_server = var.create_cluster && var.cluster_mode == "standard" && can(regex("^[a-z]+-[a-z]+[0-9]+-[a-z]$", var.location))

  # RuntimeClass for model-executing workloads (<agent>-shell, AgentProfile
  # workers, and A2A session pods). Defaults to "gvisor" when creating an
  # Autopilot cluster (which ships the gvisor RuntimeClass natively) and
  # whenever a Standard gVisor node pool is enabled, aligning bare
  # `terraform apply` with install.defaults.env and charts/kube-agents/values.yaml.
  # Standard without a gVisor pool, and adopted clusters (create_cluster = false,
  # where var.cluster_mode is not authoritative), default to "" unless
  # agent_runtime_class is set explicitly (install.sh always writes it explicitly).
  sandbox_runtime_class = (
    var.agent_runtime_class != null && var.agent_runtime_class != "" ? var.agent_runtime_class :
    var.enable_gvisor_node_pool ? "gvisor" :
    var.agent_runtime_class != null ? "" :
    var.create_cluster && var.cluster_mode == "autopilot" ? "gvisor" : ""
  )

  # iam, monitoring, and logging are here because Terraform must enable every
  # API its own resources call, where gcloud enables them implicitly.
  base_apis = [
    "container.googleapis.com",
    "cloudkms.googleapis.com",
    "iam.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "monitoring.googleapis.com",
    "logging.googleapis.com",
    # The observability skill's trace helpers read Cloud Trace through the
    # credential broker's relay on the Trace role granted below; the API has
    # to be on for the grant to buy anything.
    "cloudtrace.googleapis.com",
    # The readiness report's rollout-sequence precheck lists the fleet host
    # project's RolloutSequences on the GKE Hub role granted below; the API has
    # to be on for the grant to buy anything.
    "gkehub.googleapis.com",
    # The cost and upgrade-readiness audits corroborate findings with Cloud
    # Recommender recommendations and GKE DiagnosisInsights on the Recommender
    # viewer role granted below; the API has to be on for the grant to buy
    # anything.
    "recommender.googleapis.com",
    # Unconditional: the cluster is created with the Backup for GKE agent
    # enabled whether or not a BackupPlan follows, and the addon cannot be
    # enabled without the API.
    "gkebackup.googleapis.com",
    "developerknowledge.googleapis.com",
  ]
  chat_project               = var.chat_project_id != "" ? var.chat_project_id : var.project_id
  chat_cross_project         = local.chat_project != var.project_id
  manage_chat_project        = var.enable_google_chat && var.chat_manage_project
  chat_service_account_id    = local.chat_cross_project ? var.chat_service_account_id : ""
  chat_service_account_email = var.enable_google_chat ? module.chat_pubsub[0].chat_service_account_email : ""

  pubsub_apis = ((var.enable_google_chat && !local.chat_cross_project && var.chat_manage_project) || var.enable_pubsub_platform || var.enable_stockout_investigator || var.enable_drift_pubsub) ? [
    "pubsub.googleapis.com",
  ] : []
  chat_apis = (var.enable_google_chat && !local.chat_cross_project && var.chat_manage_project) ? [
    "chat.googleapis.com",
    "gsuiteaddons.googleapis.com",
  ] : []
  chat_project_apis = (local.chat_cross_project && local.manage_chat_project) ? toset([
    "chat.googleapis.com",
    "gsuiteaddons.googleapis.com",
    "pubsub.googleapis.com",
  ]) : toset([])
  # Only when a folder or organisation is declared: the reconcile resolves a
  # container's members with one Cloud Asset Inventory search, and an install
  # that names explicit projects alone never calls the API and must not fail
  # under an organisation policy that forbids it
  # (docs/designs/multi-project-scope.md §4).
  scope_apis = length(var.scope.folders) + length(var.scope.organizations) > 0 ? [
    "cloudasset.googleapis.com",
  ] : []
  # Only when a Shared VPC host is declared: the resolver's getXpnResources read
  # at plan time and the reconcile's lookup of the host's service projects use
  # the Compute API in project_id (a Metrics Scope's reads use the Monitoring
  # and Resource Manager APIs, in base_apis). A project that hosts a GKE
  # cluster has it on already; naming it here is what makes the composition own
  # every API the selectors' reads use, as the installer's pre-enablement and
  # the documents say it does.
  selector_apis = length(var.scope.shared_vpc_hosts) > 0 ? [
    "compute.googleapis.com",
  ] : []

  use_vertex     = var.model_provider == "vertex_ai"
  vertex_project = var.vertex_project_id != "" ? var.vertex_project_id : var.project_id
  # The two resources that live in vertex_project rather than project_id. A
  # cross-project serving project is often one the applying identity holds no
  # IAM on, and the composition cannot tell that apart from a project where the
  # grant simply has not happened yet — so the operator says which it is.
  manage_vertex_serving = local.use_vertex && var.vertex_manage_serving_project
  # Not var.location: a model is only callable from a location that serves it,
  # and the cluster's is often not one — on a zonal cluster it is not even a
  # valid Vertex location. Mirrors DEFAULT_VERTEX_LOCATION in
  # scripts/installer/installer_common.sh.
  vertex_location = var.vertex_location != "" ? var.vertex_location : "global"
  litellm_ksa     = "kubeagents-litellm"

  use_openai_compatible = var.model_provider == "openai_compatible"
  # The providers the chart knows a default model for; any other slug needs
  # model_default_name, checked below so the plan fails rather than the render.
  model_provider_has_default = contains(["gemini", "anthropic", "openai", "vertex_ai", "sap"], var.model_provider)
  # The key the CA bundle Secret holds the PEM under, as for the GitLab CA.
  openai_compatible_ca_key = "ca.crt"

  # The minter chart values need the GitOps repository split into owner and
  # name. Accepts the same forms integration.github.gitRepo takes: owner/repo,
  # or a github.com URL. Anything else leaves both parts empty, which the
  # precondition on output.kube_agents_helm_values rejects when the minter is
  # enabled.
  github_repo_path  = trimsuffix(trimprefix(trimprefix(trimprefix(var.github_repo, "https://"), "http://"), "github.com/"), ".git")
  github_repo_parts = split("/", local.github_repo_path)
  github_org        = length(local.github_repo_parts) == 2 ? local.github_repo_parts[0] : ""
  github_repo_name  = length(local.github_repo_parts) == 2 ? local.github_repo_parts[1] : ""

  # A GitLab GitOps repository is declared through the forges/repositories
  # lists, never the github alias: one gitlab forge, carrying the Secret the
  # installer creates, and the repository on it as the gitops role. The
  # operator derives the broker's allowedPaths from the repository's group.
  # Two lists, each merged in on its own: one conditional carrying both would
  # have no single type to unify with its empty arm.
  gitops_is_gitlab = var.gitops_forge == "gitlab"
  gitlab_forges = [merge(
    { name = "gitlab", provider = "gitlab", credentialsRef = { name = var.gitlab_token_secret_name } },
    var.gitops_host != "" ? { host = var.gitops_host } : {},
    var.gitlab_ca_secret_name != "" ? { caBundleRef = { name = var.gitlab_ca_secret_name } } : {}
  )]
  gitlab_repositories = [{ forge = "gitlab", repository = var.gitlab_repo, role = "gitops" }]

  # A GitHub Enterprise Server GitOps repository: the github forge at
  # gitops_host, declared through the same lists, because the deprecated
  # github alias has no host and always means github.com. The organization is
  # the forge's namespace and the repository is named on it; caBundleRef names
  # the Secret with the instance's private CA, which the credential broker and
  # the chart's token minter both read. The chart points the minter at
  # https://<host>/api/v3 from this declaration. github = null removes the
  # alias from the release values. A github.com install (gitops_host empty)
  # renders the alias, as before.
  # A Bitbucket GitOps repository, Cloud or Data Center: one forge named after
  # its provider, with the token Secret, the workspace or project key as its
  # namespace, and the repository slug on it as the gitops role. Cloud has one
  # host and no CA; Data Center names its host and may name a CA Secret.
  # identity is the account an access token acts as (see gitops_identity).
  gitops_is_bitbucket = contains(["bitbucket", "bitbucket-datacenter"], var.gitops_forge)
  gitops_repo_parts   = split("/", var.gitops_repo_path)
  bitbucket_forges = [merge(
    {
      name           = var.gitops_forge
      provider       = var.gitops_forge
      namespace      = length(local.gitops_repo_parts) == 2 ? local.gitops_repo_parts[0] : ""
      credentialsRef = { name = var.gitops_token_secret_name != "" ? var.gitops_token_secret_name : "bitbucket-forge-token" }
    },
    var.gitops_forge == "bitbucket-datacenter" ? { host = var.gitops_host } : {},
    var.gitops_ca_secret_name != "" ? { caBundleRef = { name = var.gitops_ca_secret_name } } : {},
    var.gitops_identity != "" ? { identity = var.gitops_identity } : {}
  )]
  bitbucket_repositories = [{
    forge      = var.gitops_forge
    repository = length(local.gitops_repo_parts) == 2 ? local.gitops_repo_parts[1] : var.gitops_repo_path
    role       = "gitops"
  }]

  gitops_is_ghes = var.gitops_forge == "github" && var.gitops_host != ""
  ghes_forges = [merge(
    { name = "github", provider = "github", host = var.gitops_host, namespace = local.github_org },
    var.github_ca_secret_name != "" ? { caBundleRef = { name = var.github_ca_secret_name } } : {}
  )]
  ghes_repositories = [{ forge = "github", repository = local.github_repo_name, role = "gitops" }]

  # The CR's spec.integration, as one local so the tests can read it.
  platform_agent_integration = merge(
    var.enable_google_chat ? {
      googleChat = merge(
        {
          enabled          = true
          topicName        = module.chat_pubsub[0].topic_name
          subscriptionName = module.chat_pubsub[0].subscription_name
          allowedUsers     = var.google_chat_allowed_users
          homeChannel      = var.google_chat_home_channel
          mode             = var.google_chat_mode
        },
        local.chat_cross_project ? { projectId = local.chat_project } : {},
        local.chat_service_account_email != "" ? { serviceAccountEmail = local.chat_service_account_email } : {},
        var.google_chat_home_channel_policy != "" ? {
          homeChannelPolicy = var.google_chat_home_channel_policy
        } : {}
      )
    } : {},
    var.enable_slack ? {
      slack = merge({
        enabled         = true
        allowedUsers    = var.slack_allowed_users
        homeChannel     = var.slack_home_channel
        homeChannelName = var.slack_home_channel_name
        }, var.slack_home_channel_policy != "" ? {
        homeChannelPolicy = var.slack_home_channel_policy
      } : {})
    } : {},
    local.gitops_is_gitlab ? { forges = local.gitlab_forges } : {},
    local.gitops_is_gitlab ? { repositories = local.gitlab_repositories } : {},
    local.gitops_is_bitbucket ? { forges = local.bitbucket_forges } : {},
    local.gitops_is_bitbucket ? { repositories = local.bitbucket_repositories } : {},
    local.gitops_is_ghes ? { forges = local.ghes_forges } : {},
    local.gitops_is_ghes ? { repositories = local.ghes_repositories } : {},
    local.gitops_is_ghes ? { github = null } : {},
    (!local.gitops_is_gitlab && !local.gitops_is_bitbucket && !local.gitops_is_ghes && (local.github_org != "" || var.github_repo != "")) ? {
      github = merge(
        local.github_org != "" ? { org = local.github_org } : {},
        var.github_repo != "" ? { gitRepo = var.github_repo } : {}
      )
    } : {},
    var.billing_export != null ? { billingExport = local.billing_export_setting } : {}
  )

  # The billing export queries, from the one input: the CR's setting here, and
  # the tables whose datasets get the read role in module.kube_agents_iam. The
  # setting's optional keys are left out when unset, so the CRD's own rules
  # (a view needs both viewSources and partitionColumn) read what was written.
  billing_export_tables = var.billing_export == null ? [] : concat(
    [var.billing_export.standard_table],
    var.billing_export.detailed_table == null ? [] : [var.billing_export.detailed_table],
  )
  billing_export_table_values = [
    for table in local.billing_export_tables : merge(
      { table = table.table },
      length(table.view_sources) > 0 ? { viewSources = table.view_sources } : {},
      table.partition_column != null ? { partitionColumn = table.partition_column } : {},
    )
  ]
  billing_export_setting = var.billing_export == null ? null : merge(
    {
      jobProject             = var.billing_export.job_project
      location               = var.billing_export.location
      standardTable          = local.billing_export_table_values[0]
      maxBytesBilledPerQuery = var.billing_export.max_bytes_billed_per_query
      maxBytesBilledPerDay   = var.billing_export.max_bytes_billed_per_day
    },
    var.billing_export.detailed_table != null ? { detailedTable = local.billing_export_table_values[1] } : {},
    var.billing_export.acknowledge_whole_account ? { acknowledgeWholeAccount = true } : {},
  )
  billing_export_iam = var.billing_export == null ? null : {
    job_project = var.billing_export.job_project
    # The tables the setting names, and not a view's sources: the identity is
    # bound on the view's dataset alone, and BigQuery's authorised views read
    # the sources.
    tables                 = distinct([for table in local.billing_export_tables : table.table])
    manage_iam_in_projects = var.billing_export.manage_iam_in_projects
  }

  required_apis = toset(concat(local.base_apis, local.pubsub_apis, local.chat_apis, local.scope_apis, local.selector_apis))

  # The agent's GCP IAM permission-set bundle, kept verbatim so the two install
  # paths hand the agent the same authority. Kubernetes RBAC is read-only
  # alongside it; see the security-and-iam reference.
  #
  # There is deliberately one bundle and no admin one. GKE authorizes an action
  # if either IAM or Kubernetes RBAC allows it, so a role like
  # roles/container.admin authorizes the agent through IAM regardless of how
  # narrow its KSA is, and the container.clusters.impersonate it carries applies
  # to every cluster in the project. A deployment that needs broader roles names
  # them in project_roles, which puts the grant in the caller's Terraform where
  # it is reviewed.
  read_only_roles = [
    "roles/container.clusterViewer",
    "roles/container.viewer",
    "roles/compute.viewer",
    "roles/monitoring.viewer",
    "roles/logging.viewer",
    "roles/gkehub.viewer",
    "roles/recommender.viewer",
    "roles/cloudtrace.user",
    "roles/iam.serviceAccountUser",
    "roles/iam.securityReviewer",
    "roles/mcp.toolUser",
    "roles/serviceusage.serviceUsageConsumer",
  ]

  # An explicit project_roles list always wins, so an existing configuration
  # that set it keeps its roles regardless of permission_set.
  agent_project_roles = var.project_roles != null ? var.project_roles : local.read_only_roles

  # Only non-empty credential keys end up in the Secret, so an unset optional
  # provider key does not create an empty entry.
  optional_credentials = {
    for key, value in {
      # The agent API door's key (#10237): the one you pass, else one
      # generated into state, as the Session KV pair below is.
      API_SERVER_KEY = var.api_server_key != "" ? var.api_server_key : random_password.api_server_key.result
      # Generated rather than asked for: neither value means anything to an
      # operator, and both are scoped to the agent pod. Held in Terraform state
      # rather than left to the chart's own generation so that `terraform apply`
      # is idempotent without needing a cluster read — rotating the salt would
      # re-anonymise every user, breaking the link between their past sessions
      # and their future ones. The variables outrank the generation for the
      # one case state cannot cover: adopting a cluster whose Secret already
      # holds live values (the installer recovers them from it). With empty
      # state and empty variables, a fresh salt here would sever every user's
      # session history.
      SESSION_KV_API_KEY = var.session_kv_api_key != "" ? var.session_kv_api_key : random_password.session_kv_api_key.result
      SESSION_KV_SALT    = var.session_kv_salt != "" ? var.session_kv_salt : random_password.session_kv_salt.result
      # The agent's half of the shell sandbox keypair, generated for the same
      # reason: nobody has to choose its value. The chart copies the public
      # half into <name>-shell-authorized-keys for the sandbox to mount.
      SANDBOX_SSH_PRIVATE_KEY = tls_private_key.sandbox_ssh.private_key_openssh
      SANDBOX_SSH_PUBLIC_KEY  = tls_private_key.sandbox_ssh.public_key_openssh
      ANTHROPIC_API_KEY       = var.anthropic_api_key
      GEMINI_API_KEY          = var.gemini_api_key
      OPENAI_API_KEY          = var.openai_api_key
      # Read by the gateway for openai_compatible only, and sent to that
      # server alone.
      OPENAI_COMPATIBLE_API_KEY = var.openai_compatible_api_key
    } : key => value if value != ""
  }

  # Slack is the exception to that filter, and has to be: with the integration
  # enabled the CR names both keys in a secretKeyRef the operator passes
  # through verbatim (no `optional: true` — see defaultSecretRef in
  # manifest_helpers.go), so a key missing from the Secret does not disable
  # Slack, it holds the whole agent pod in CreateContainerConfigError. The
  # tokens legitimately arrive after the first apply, because creating the
  # Slack app is a manual step, so an empty value has to reach the Secret as
  # an empty value.
  slack_credentials = var.enable_slack ? {
    SLACK_BOT_TOKEN = var.slack_bot_token
    SLACK_APP_TOKEN = var.slack_app_token
  } : {}

  credentials = merge(local.optional_credentials, local.slack_credentials)

  # One resources block for all three cert-manager Deployments, kept as a
  # single local so the three copies cannot drift apart.
  cert_manager_resources = {
    requests = {
      cpu    = "10m"
      memory = "32Mi"
    }
    limits = {
      cpu    = "100m"
      memory = "128Mi"
    }
  }

  # The registry third-party images are pulled from on a mirrored install:
  # third_party_image_registry. Empty means the upstream registries.
  third_party_registry = trimsuffix(
    var.third_party_image_registry,
    "/"
  )

  # Mirrored image overrides for helm_release.cert_manager below. Destination
  # names follow images.json (<prefix>/<name>:<tag>) — the contract
  # `make mirror-images` writes. The tag stays the chart's own appVersion,
  # which is the tag half of what images.json pins for the cert-manager
  # entries. Empty when not mirroring.
  cert_manager_mirror_values = local.third_party_registry == "" ? [] : [yamlencode({
    image      = { repository = "${local.third_party_registry}/cert-manager-controller" }
    webhook    = { image = { repository = "${local.third_party_registry}/cert-manager-webhook" } }
    cainjector = { image = { repository = "${local.third_party_registry}/cert-manager-cainjector" } }
    acmesolver = { image = { repository = "${local.third_party_registry}/cert-manager-acmesolver" } }
    startupapicheck = {
      image = { repository = "${local.third_party_registry}/cert-manager-startupapicheck" }
    }
  })]

  # The cert-manager pins of images.json (tag@sha256:<digest>), by entry name.
  # The file is read by its path inside this repository or a release bundle,
  # as the chart is below.
  images_inventory_repo_path  = "images.json"
  cert_manager_name_prefix    = "cert-manager-"
  cert_manager_version_prefix = "v"
  cert_manager_pins = {
    for image in jsondecode(file("${path.module}/../../../${local.images_inventory_repo_path}")).images :
    trimprefix(image.name, local.cert_manager_name_prefix) => image.tag
    if startswith(image.name, local.cert_manager_name_prefix)
  }

  # The pins as helm_release.cert_manager's image tags, so each cert-manager
  # image is pulled by tag and digest together: the chart joins repository and
  # tag with a colon, and the kubelet resolves the digest. Empty in two cases,
  # where the chart keeps its own tag (its appVersion):
  #   - on a mirrored install, as every other third-party image is pulled from
  #     a mirror by tag alone: a copy made with `docker` has another digest;
  #   - when cert_manager_version names another version than the pins do. The
  #     digests are those of one version's images, and no other version has
  #     pins in images.json. Helm fetches the same chart for 1.2.3 as for
  #     v1.2.3, so the two are compared without that prefix.
  cert_manager_pin_values = (
    local.third_party_registry != "" ||
    anytrue([
      for pin in values(local.cert_manager_pins) :
      trimprefix(split("@", pin)[0], local.cert_manager_version_prefix) != trimprefix(var.cert_manager_version, local.cert_manager_version_prefix)
    ])
    ) ? [] : [yamlencode({
      image           = { tag = local.cert_manager_pins["controller"] }
      webhook         = { image = { tag = local.cert_manager_pins["webhook"] } }
      cainjector      = { image = { tag = local.cert_manager_pins["cainjector"] } }
      acmesolver      = { image = { tag = local.cert_manager_pins["acmesolver"] } }
      startupapicheck = { image = { tag = local.cert_manager_pins["startupapicheck"] } }
  })]

  # Whether the CR this composition renders will say the drift detector is on,
  # by either door that reaches the field. extra_helm_values is a second values
  # document Helm deep-merges over the computed one (helm_release.kube_agents
  # below), and its own description names the harness knobs as what it is for,
  # so platformAgent.harness.driftDetector.enabled set there starts the detector
  # without enable_drift_detector ever being read. The preconditions below are
  # about what the detector will then do, not about which variable asked for it,
  # so they test this rather than the flag.
  #
  # tobool inside the try, not outside: a leaf the type cannot hold ("yes", 1)
  # then fails the lookup and leaves this false, where an uncaught conversion
  # would abort the plan with a type error instead of the message the
  # precondition owes. Such a value reaches the CRD, which rejects it.
  #
  # `== true` inside the try for the same reason, against the one input that
  # is neither a boolean nor a conversion failure: null. tobool(null) does not
  # error -- it converts, and a null of type bool comes back -- so the try has
  # nothing to catch and hands a null to `||`, whose arguments may not be
  # null. The plan then aborts on this local, naming no variable, and it does
  # so whichever way enable_drift_detector is set: OpenTofu evaluates both
  # operands. That leaf is the chart's own idiom, not a typo --
  # charts/kube-agents/values.yaml ships `driftDetector.enabled: null`,
  # values.schema.json types it ["boolean","null"], and the chart README says
  # null is how a knob is omitted so the CRD's default applies -- so an
  # operator copying the block into extra_helm_values to set gitopsManagers,
  # which this composition does not expose, writes exactly that. `null == true`
  # is false rather than null, so the comparison turns the one value the
  # conversion accepts and the operator did not ask for into "not requested".
  drift_detector_requested = (
    var.enable_drift_detector ||
    try(tobool(var.extra_helm_values.platformAgent.harness.driftDetector.enabled) == true, false)
  )

  # The same leaf, read a second time, for what the local above cannot say:
  # extra_helm_values does not only ask for the detector, it can also
  # countermand enable_drift_detector. The block above renders `enabled: true`
  # into the computed document and extra_helm_values is the second one, so the
  # provider's later-document-wins merge hands whatever the leaf holds
  # straight to the CR. A null deletes the field -- Helm's coalesce drops a
  # nil user key and the chart's compactFields drops what is then missing --
  # and the CRD's default false applies; a false arrives as false. Either way
  # enable_drift_detector is true in the tfvars, the sink, topic and
  # subscription are provisioned and billing, the CR does not start the
  # detector, and nothing says so. That is the state the two preconditions
  # below already refuse, reached by a third door, and the only one of the
  # three where the operator did ask for the detector.
  #
  # `!= true` rather than a test for null, because false countermands exactly
  # as null does and arrives by the same paste. A leaf the type cannot hold
  # ("yes", "true") is refused here too, which is a better message than the
  # one values.schema.json gives for it further in and arrives before the
  # apply starts. Comparing across types is safe -- a string is not equal to a
  # bool, so it lands on `!= true` rather than raising.
  #
  # can() as well as try(), to tell a leaf that is present and null from one
  # that is absent. Absent is the ordinary case and must not be refused:
  # nothing overrides the computed document and `enabled: true` reaches the
  # CR.
  #
  # The second clause is the same door one level up: `driftDetector = null`
  # reaches the identical end state and the first clause cannot see it, because
  # attribute access on null raises and the can() that tolerates an absent leaf
  # swallows a present null parent with it. Coalesce deletes a nil-valued key
  # where the chart default is a table, and the template's `| default dict`
  # then renders no driftDetector block at all -- no enabled, and no
  # subscription either -- so the ingress bills and nothing reads it.
  #
  # The "absent" sentinel is what separates "the key is there and is null" from
  # "the key is not there": try returns the sentinel in the second case, and a
  # sentinel that is not null cannot collide with the value being tested for. A
  # non-null non-map parent is deliberately not caught here -- coalesce keeps a
  # scalar and values.schema.json types driftDetector as object, so the release
  # fails validation with a message of its own.
  extra_helm_values_countermands_detector = (
    var.enable_drift_detector && (
      (can(var.extra_helm_values.platformAgent.harness.driftDetector.enabled) &&
      try(var.extra_helm_values.platformAgent.harness.driftDetector.enabled, null) != true) ||
      try(var.extra_helm_values.platformAgent.harness.driftDetector, "absent") == null
    )
  )

  # Whether the release will deploy the web console, by either door that
  # reaches the field (web_console_enabled or extra_helm_values.webConsole.enabled).
  web_console_requested = (
    var.web_console_enabled ||
    try(tobool(var.extra_helm_values.webConsole.enabled) == true, false)
  )

  # The web console holds the Platform Agent's API key with no login of its
  # own; its deny-all-ingress NetworkPolicy is what confines access to
  # kubectl port-forward. On a cluster that enforces no NetworkPolicy
  # (create_cluster = false with accept_no_network_policy = true), any pod in
  # the cluster could reach the console Service and drive the agent. Checked
  # on helm_release.kube_agents and on output.kube_agents_helm_values: on an
  # adopted cluster's first apply, network_policy_enforced is not known at
  # plan: module.gke_cluster's depends_on (google_project_service.required,
  # all new on a first apply) defers data.google_container_cluster.existing to
  # apply, so the output's check passes the plan undecided and only the
  # release's own precondition is checked before the console is installed.
  web_console_network_policy_ok    = !local.web_console_requested || module.gke_cluster.network_policy_enforced
  web_console_network_policy_error = "the web console requires a cluster that enforces NetworkPolicy (web_console_enabled = true or webConsole.enabled in extra_helm_values cannot be used when NetworkPolicy is not enforced, such as create_cluster = false with accept_no_network_policy = true): its deny-all-ingress NetworkPolicy is what confines access to kubectl port-forward, and without enforcement any pod in the cluster can reach the console Service and drive the agent."
}

# A warning rather than a precondition: setting image_registry without
# third_party_image_registry is a valid configuration if the operator only
# intends to mirror first-party images. But third-party images (cert-manager,
# LiteLLM, fluent-bit, the NATS bus and Hindsight)
# will remain on upstream public registries. On restricted or air-gapped clusters,
# operators must be informed so deployments do not fail on ImagePullBackOff.
check "unmirrored_third_party_images" {
  assert {
    condition     = trimsuffix(var.image_registry, "/") == "" || local.third_party_registry != ""
    error_message = "var.image_registry is set (${var.image_registry}), but var.third_party_image_registry is empty. Third-party images (cert-manager, LiteLLM, fluent-bit, the NATS bus and Hindsight) will still be pulled from their upstream public registries. If this cluster is restricted or air-gapped, set var.third_party_image_registry (commonly the same prefix) to pull third-party images from your mirror too."
  }
}

# A warning rather than a precondition: a release install with another image
# tag still works, by tag. The chart pins the shipped profiles' persona and
# worker images by the digests the release recorded only when the image tag is
# the chart's appVersion (kube-agents.profileImage); image_tag is that tag.
check "profile_images_pinned_by_digest" {
  assert {
    condition     = !local.kube_agents_chart_has_digests || contains(["", local.kube_agents_chart_app_version], var.image_tag)
    error_message = "var.image_tag is ${var.image_tag}, but this chart is release ${local.kube_agents_chart_app_version} and records that release's profile image digests. The shipped profiles' persona and worker images will render by tag, not by digest. Set image_tag = \"${local.kube_agents_chart_app_version}\" to pin them."
  }
}

# A warning rather than a precondition: an install that enables Slack before
# the Slack app exists is a legitimate order of operations, and the empty keys
# above keep the pod running until the tokens land. What is not legitimate is
# not being told.
check "slack_tokens_present" {
  assert {
    condition     = !var.enable_slack || (var.slack_bot_token != "" && var.slack_app_token != "")
    error_message = "enable_slack is true but slack_bot_token and/or slack_app_token is empty. The agent pod will start and Slack will stay silent until both tokens are set in the credentials Secret."
  }
}

# A warning rather than a refusal, for the same reason as slack_tokens_present:
# an exclusion written before its project joins the scope, or left after it
# leaves, is a legitimate order of operations. A misspelled one is not, and
# its only other trace is the drift_pubsub_source_projects output: the
# subtraction removes nothing, and the project's audit logs leave for the
# host topic against the operator's stated intent, with the apply green.
# An exclude.projects glob the plan cannot evaluate. regexall errors on a
# pattern RE2 rejects and on nothing else (zero matches is an empty list), so
# can() over it is false exactly for the entries the export local would
# silently match nothing with. A warning rather than a refusal, like the
# check below: the reconcile may well apply the same glob, and the operator
# has drift_pubsub_source_exclude_projects to name the project by ID.
check "drift_scope_exclude_globs_compile" {
  assert {
    condition     = alltrue([for pattern in local.drift_pubsub_scope_exclude_patterns : can(regexall(pattern, ""))])
    error_message = "scope.exclude.projects carries ${join(", ", [for i, pattern in local.drift_pubsub_scope_exclude_patterns : var.scope.exclude.projects[i] if !can(regexall(pattern, ""))])}, which the plan cannot match: its bracket class does not translate to a pattern Terraform's regex accepts (a reversed or empty range, or an unbalanced bracket). The reconcile may still drop the project it means from the scope, while the plan keeps that project's drift sink. Rewrite the entry, or name the project in drift_pubsub_source_exclude_projects."
  }
}

check "drift_source_exclusions_name_listed_projects" {
  assert {
    condition     = length(setsubtract(local.drift_pubsub_source_exclude_projects, toset(module.kube_agents_iam.scope_export_projects))) == 0
    error_message = "drift_pubsub_source_exclude_projects names ${join(", ", sort(tolist(setsubtract(local.drift_pubsub_source_exclude_projects, toset(module.kube_agents_iam.scope_export_projects)))))}, which the scope does not list beyond the host (scope_export_projects: ${join(", ", module.kube_agents_iam.scope_export_projects)}), so the entry excludes nothing. A misspelled project ID keeps its sink; check the spelling against SCOPE_PROJECTS."
  }
}

# Bearer key for the agent API door (agent-api-auth), which the web console
# presents. Generated when api_server_key is empty, and kept in state so an
# apply never rotates it (#10237).
resource "random_password" "api_server_key" {
  length  = 48
  special = false
}

# Bearer token for the pod-local Session KV server on 127.0.0.1:8699. Both the
# sandbox container (which serves and calls it) and the credential-proxy
# container (whose event watcher posts to it) read this one value.
resource "random_password" "session_kv_api_key" {
  length  = 48
  special = false
}

# HMAC salt for pseudonymising chat identities before they reach session
# metadata, audit logs, or OTel spans.
resource "random_password" "session_kv_salt" {
  length  = 48
  special = false
}

# The agent's SSH keypair for the shell sandbox (#737 Part B). The agent pod
# holds the private half and dials the sandbox with it; the sandbox authorises
# it and holds nothing else.
#
# tls_private_key rather than shelling out to ssh-keygen, which is what the
# installer scripts have to do: private_key_openssh and public_key_openssh give
# both halves in the exact encodings sshd and `ssh -i` want, with no local-exec
# and no provisioner. Held in Terraform state like the two passwords above, so
# `terraform apply` is idempotent without reading the cluster — and so a plan
# never proposes a new pair, which would lock the agent out of a running
# sandbox until that pod restarted.
resource "tls_private_key" "sandbox_ssh" {
  algorithm = "ED25519"
}

resource "google_project_service" "required" {
  for_each = local.required_apis

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

module "gke_cluster" {
  source = "../../modules/gke-cluster"

  project_id                 = var.project_id
  cluster_name               = var.cluster_name
  cluster_mode               = var.cluster_mode
  create_cluster             = var.create_cluster
  accept_no_network_policy   = var.accept_no_network_policy
  location                   = var.location
  deletion_protection        = var.deletion_protection
  release_channel            = var.release_channel
  enable_database_encryption = var.enable_database_encryption
  kms_keyring_name           = var.kms_keyring_name
  kms_key_name               = var.kms_key_name
  allow_external_dns_traffic = var.allow_external_dns_traffic
  enable_backup_agent        = var.enable_backup_agent
  enable_gvisor_node_pool    = var.enable_gvisor_node_pool
  gvisor_pool_name           = var.gvisor_pool_name
  sizing_profile             = var.sizing_profile
  standard_machine_type      = var.standard_machine_type
  standard_node_count        = var.standard_node_count
  standard_disk_size_gb      = var.standard_disk_size_gb
  standard_disk_type         = var.standard_disk_type
  gvisor_machine_type        = var.gvisor_machine_type
  gvisor_min_node_count      = var.gvisor_min_node_count
  gvisor_max_node_count      = var.gvisor_max_node_count
  gvisor_disk_size_gb        = var.gvisor_disk_size_gb
  gvisor_disk_type           = var.gvisor_disk_type

  resource_labels = {
    "kube-agents-host" = "true"
  }

  # The DESTROY order, not the apply one. Terraform destroys dependents before
  # dependencies, so the cluster has to depend on the drift ingress for its
  # teardown to precede the topic's deletion. The control plane emits mutating
  # audit records for as long as it is up -- measured at ~4 minutes past the
  # point the topic used to go -- and each one that lands on a missing topic
  # mails every project owner (#2426). sink_drain cannot cover that: it is a
  # fixed timer and a teardown's length varies with the cluster.
  #
  # Passed as a value rather than named in depends_on, and the difference is
  # load-bearing. A module-level depends_on defers every data source inside
  # the module while the target has a planned change. Here that would reach
  # data.google_container_cluster.existing, which exists when create_cluster
  # is false and is where cluster_endpoint comes from -- so an ordinary edit
  # to the ingress would leave provider "helm" (providers.tf) without a host,
  # and a helm provider that cannot reach the cluster reports every release as
  # absent: the plan plans helm_release.kube_agents and cert_manager as
  # creates, and the apply trips over a name still in use. An input reaches
  # only the gate the two cluster resources depend on, so the data source
  # stays outside the edge and the destroy order is unchanged.
  #
  # try(...[0]..., null), not one(...[*]...): the ingress is count-gated and
  # this has to resolve to null when it is off, but a splat over the module
  # reaches its close node and so source_projects, which comes from
  # kube-agents-iam and therefore from the cluster -- a cycle. Indexing the
  # single output depends on that output alone, which is why teardown_gate
  # has to name everything the ordering covers.
  # Include the stockout drain, grant, and topic alongside drift_pubsub's
  # teardown_gate so Terraform destroys google_logging_project_sink.stockout_alerts
  # (which reads module.gke_cluster.cluster_name), then the cluster, then the
  # drain/grant/topic -- stopping cluster autoscaler log emissions before the
  # topic or publish binding disappears, without referencing the sink (cycle).
  create_after = [
    try(module.drift_pubsub[0].teardown_gate, null),
    try(time_sleep.stockout_sink_drain[0].id, null),
    try(google_pubsub_topic_iam_member.stockout_sink_writer[0].id, null),
    try(google_pubsub_topic.stockout_alerts[0].id, null),
  ]

  depends_on = [google_project_service.required]
}

module "gke_backup_plan" {
  source = "../../modules/gke-backup-plan"
  count  = var.enable_gke_backup_plan ? 1 : 0

  project_id          = var.project_id
  cluster_name        = module.gke_cluster.cluster_name
  location            = module.gke_cluster.cluster_location
  selected_namespaces = [var.namespace]
  cron_schedule       = var.backup_cron_schedule
  backup_retain_days  = var.backup_retain_days
  encryption_key      = var.backup_encryption_key
}

# The two scope selectors that are not containers, resolved to projects at
# plan time, and -- while the scoped service account pool is armed -- each
# declared folder's and organisation's members, listed for the pool with the
# reconcile's own Asset Inventory search. Called with no depends_on and no
# input a managed resource produces, on purpose: module.kube_agents_iam below
# carries a module-level depends_on, which would defer a data source inside it
# to apply time on a first install or on any upgrade that enables an API, and
# the bindings keyed on the resolved projects would then fail the plan as
# unknown. Here the reads happen on every plan, and a read the planning
# identity cannot make fails the plan with the selector or container named,
# before anything is applied.
module "scope_resolver" {
  source = "../../modules/kube-agents-scope-resolver"

  shared_vpc_hosts = var.scope.shared_vpc_hosts
  metrics_scopes   = var.scope.metrics_scopes
  exclude_projects = var.scope.exclude.projects
  member_cap       = var.scope.max_projects
  # The containers are read for the pool alone (their grant is on the
  # container and inherited, so nothing is bound per member): listed only
  # while the pool is armed, and no container is read while it is off.
  folders                = var.scope.folders
  organizations          = var.scope.organizations
  list_container_members = var.scoped_pool_enabled
  # The consumer project of the reads: the management project, whose APIs
  # this composition enables (and install.sh pre-enables before a first apply,
  # since the reads run in the plan).
  quota_project = var.project_id
}

module "kube_agents_iam" {
  source = "../../modules/kube-agents-iam"

  project_id    = var.project_id
  namespace     = var.namespace
  project_roles = local.agent_project_roles
  # Beside the permission set, not in it: the one-permission calendar-mode
  # advice role, off unless asked for.
  calendar_mode_advice_enabled = var.enable_calendar_mode_advice
  # Beside the permission set as well: the billing export queries' two custom
  # roles, none unless the input is set.
  billing_export = local.billing_export_iam
  scope          = var.scope
  # The scoped service account pool, derived in the module from the same
  # scope object: armed by the switch alone, never by the scope.
  scoped_pool_enabled      = var.scoped_pool_enabled
  scoped_pool_max_accounts = var.scoped_pool_max_accounts
  # What the selectors resolved to, from the module above; the IAM module
  # binds these and refuses a selector with no entry.
  scope_selector_members = module.scope_resolver.members
  # What each declared container held while the pool is armed, from the same
  # module; the IAM module gives each a pool account and nothing else, and
  # refuses an armed pool beside a container with no entry. Empty while the
  # pool is off.
  scope_container_members = module.scope_resolver.container_members
  service_account_id      = var.agent_service_account_id
  # The KSA half of the Workload Identity member; the same variable is the
  # chart's platformAgent.security.serviceAccountName below. The variable's
  # description in variables.tf says why it exists and what bounds it.
  ksa_name = var.agent_ksa_name

  # module.gke_cluster, and not only the API enablements, because the module's
  # workload_identity binding names the pool as an interpolated string
  # ("serviceAccount:${var.project_id}.svc.id.goog[...]") rather than as a
  # reference to the cluster. Terraform therefore sees no edge between them and
  # starts the binding as soon as the service account exists, roughly nine
  # minutes before an Autopilot cluster finishes. The pool does not exist until
  # the project's first Workload-Identity-enabled cluster does, so on a project
  # that has never had one the apply fails with "Identity Pool does not exist".
  # It survived this long because a pool outlives the cluster that created it:
  # every project the composition had been applied to already had one.
  depends_on = [google_project_service.required, module.gke_cluster]
}

# ─── Vertex AI gateway identity (model_provider = "vertex_ai") ────────────────
# Vertex has no API key: the LiteLLM gateway calls it as this GSA through
# Workload Identity. The GSA lives in project_id; the aiplatform.user grant and
# the API enablement go to the serving project, which may be a different one —
# and when it is one the applying identity cannot administer,
# vertex_manage_serving_project = false leaves both to the operator.
resource "google_project_service" "vertex_ai" {
  count = local.manage_vertex_serving ? 1 : 0

  project            = local.vertex_project
  service            = "aiplatform.googleapis.com"
  disable_on_destroy = false
}

module "litellm_vertex_iam" {
  source = "../../modules/kube-agents-iam"
  count  = local.use_vertex ? 1 : 0

  project_id         = var.project_id
  service_account_id = var.litellm_service_account_id
  display_name       = "Kube-Agents LiteLLM Vertex AI Service Account"
  namespace          = var.namespace
  ksa_name           = local.litellm_ksa
  # Granted below instead, so a cross-project vertex_project_id works.
  project_roles = []

  # module.gke_cluster for the reason module.kube_agents_iam's depends_on
  # states in full: the module's workload_identity binding names the pool as
  # an interpolated string, so Terraform sees no edge to the cluster whose
  # creation brings the pool into existence, and on a project that has never
  # held a Workload-Identity-enabled cluster the binding fails with "Identity
  # Pool does not exist". This instantiation went without the edge for as long
  # as the pool path never set model_provider = "vertex_ai" -- the first
  # onboarding run that does (provision_ci_pool_project.sh, Step 2.1 building
  # the project's first cluster) is exactly the case that races.
  depends_on = [google_project_service.required, module.gke_cluster]
}

resource "google_project_iam_member" "litellm_vertex_user" {
  #checkov:skip=CKV_GCP_41:LiteLLM gateway uses dedicated service account for Vertex AI inference
  #checkov:skip=CKV_GCP_42:Service account is granted non-admin aiplatform.user role
  #checkov:skip=CKV_GCP_46:Dedicated custom service account used for LiteLLM workload identity
  #checkov:skip=CKV_GCP_49:LiteLLM gateway uses dedicated service account for Vertex AI inference
  #checkov:skip=CKV_GCP_117:Vertex AI user role required for LiteLLM gateway inference access
  count = local.manage_vertex_serving ? 1 : 0

  project = local.vertex_project
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${module.litellm_vertex_iam[0].service_account_email}"

  depends_on = [google_project_service.vertex_ai]
}

# When chat_project_id differs from project_id, the Google Chat app and its
# Pub/Sub topic and subscription live in chat_project_id; enable the three APIs
# there too. chat_manage_project = false leaves the Chat project to its admin.
resource "google_project_service" "chat_project" {
  for_each = local.chat_project_apis

  project            = local.chat_project
  service            = each.value
  disable_on_destroy = false
}

# The Chat project's number, which chat-pubsub derives the Workspace Add-ons
# service agent from for its publish grant. Read here rather than inside the
# module because the module's depends_on below would defer that read whenever
# either API set has a planned change, turning the ForceNew grant's member
# "(known after apply)" and replacing the grant while Google Chat keeps
# publishing to the topic. No depends_on here for that reason, with the
# first-install trade-off data.google_project.stockout states.
data "google_project" "chat_pubsub" {
  count      = local.manage_chat_project ? 1 : 0
  project_id = local.chat_project
}

module "chat_pubsub" {
  source = "../../modules/chat-pubsub"
  count  = var.enable_google_chat ? 1 : 0

  project_id                  = local.chat_project
  agent_service_account_email = module.kube_agents_iam.service_account_email
  chat_service_account_id     = local.chat_service_account_id
  manage                      = var.chat_manage_project
  topic_name                  = var.chat_topic_name
  subscription_name           = var.chat_subscription_name
  # The number from the read above, and the module's own read off: that read
  # sits inside the depends_on below. read_project_number is a literal because
  # it decides whether the module's read exists: terraform import, which
  # lifecycle.sh runs to adopt existing resources before an apply, leaves a
  # data source it has not read unknown, and a count that followed the number
  # would then fail every import.
  read_project_number = false
  project_number      = local.manage_chat_project ? data.google_project.chat_pubsub[0].number : ""

  depends_on = [
    google_project_service.required,
    google_project_service.chat_project,
  ]
}

# The drift detector's audit-log ingress: Log Router sink, drift-audit topic
# and pull subscription, and the sink-writer IAM from the module, with the
# detector's own subscription IAM below rather than inside it. The three names
# are composition variables, as the stockout trio's are, because a second
# install in the project has to be able to name its own -- lifecycle.sh's
# guard_drift_adoption refuses an apply that would otherwise find all three
# there and import them; the module's defaults decide the rest (retention, backoff, and
# the cluster scope, every GKE cluster in the project). The consumer,
# k8s-operator/cmd/drift-detector, ships in the images and starts in the
# gateway pod when the PlatformAgent sets spec.harness.driftDetector.enabled;
# this flag provisions its input and passes the subscription's name into that
# block (the harness values below), and enable_drift_detector is what starts
# the consumer (docs/designs/drift-detection.md). The two are separate so that
# the ingress can be provisioned on its own; the other order is refused by a
# precondition on output.kube_agents_helm_values, because the harness block that carries
# enabled is written only when this flag is on, so the composition would
# otherwise accept the second variable and silently do nothing with it.
# The per-project override arrives as a JSON string (the variable says why: a
# TF_VAR_ line that is blanked exports "", which a map refuses) and the module
# takes a map; "" is no override.
locals {
  # The exclusions as a set, from the comma- or space-separated string a
  # TF_VAR_ line can carry; blank is none.
  drift_pubsub_source_exclude_projects = toset([for p in split(",", replace(trimspace(var.drift_pubsub_source_exclude_projects), "/\\s+/", ",")) : p if p != ""])
  # The scope's own exclusions, globs included. scope_export_projects already
  # leaves out a project an exact scope.exclude.projects entry names; a glob
  # it cannot, because the IAM module's set is also what it binds, and a glob
  # there is the reconcile's to apply at runtime (_excluded_by in
  # agents/platform/scripts/cluster_agent_reconcile.py, fnmatchcase against
  # the project ID; docs/designs/multi-project-scope.md section 3). The export
  # list is a plan-time list of names, so a glob can be matched here, one
  # anchored regex per entry with fnmatch's * ? [seq] and [!seq] carried
  # over by substitution, and the project the reconcile drops from the scope
  # is the one that gets no sink. An exact entry matches its own regex too,
  # which changes nothing. The substitution is byte-wise, not a translation:
  # an entry whose bracket class RE2 rejects (a reversed or empty range, an
  # unbalanced bracket) compiles to nothing and would match nothing in
  # silence, so check "drift_scope_exclude_globs_compile" names it.
  drift_pubsub_scope_exclude_patterns = [
    for entry in var.scope.exclude.projects :
    "^${replace(replace(replace(entry, "*", ".*"), "?", "."), "[!", "[^")}$"
  ]
  drift_pubsub_source_projects = sort([
    for project in module.kube_agents_iam.scope_export_projects : project
    if !contains(local.drift_pubsub_source_exclude_projects, project)
    && !anytrue([for pattern in local.drift_pubsub_scope_exclude_patterns : can(regex(pattern, project))])
  ])
  drift_pubsub_source_sink_writer_identity_overrides = trimspace(var.drift_pubsub_source_sink_writer_identity_overrides) == "" ? {} : tomap(jsondecode(var.drift_pubsub_source_sink_writer_identity_overrides))
}

# The numbers drift-pubsub derives each Logging service agent from, the host's
# and each source project's, read here for the reason data.google_project.chat_pubsub
# gives: inside the module, its depends_on below deferred them on every plan
# that changed the API set, and each publish grant was replaced while its sink
# stayed live. The same first-install trade-off as data.google_project.stockout.
data "google_project" "drift_pubsub" {
  count      = var.enable_drift_pubsub ? 1 : 0
  project_id = var.project_id
}

data "google_project" "drift_pubsub_source" {
  for_each   = var.enable_drift_pubsub ? toset(local.drift_pubsub_source_projects) : toset([])
  project_id = each.key
}

module "drift_pubsub" {
  source = "../../modules/drift-pubsub"
  count  = var.enable_drift_pubsub ? 1 : 0

  project_id                     = var.project_id
  detector_service_account_email = module.kube_agents_iam.service_account_email
  topic_name                     = var.drift_pubsub_topic
  subscription_name              = var.drift_pubsub_subscription
  sink_name                      = var.drift_pubsub_sink
  topic_publishers               = var.drift_pubsub_topic_publishers

  # Exposed because the module's sink postcondition names them in its error:
  # a project whose sink reports some other writer identity fails that check on
  # every plan from then on, and the operator it tells to set the override has
  # only this composition to set it in.
  sink_writer_identity_override = var.drift_pubsub_sink_writer_identity_override
  sink_drain_duration           = var.drift_pubsub_sink_drain_duration

  # The module's two timers are both chosen margins against something GCP
  # documents no bound for, so both are exposed: an operator whose apply still
  # fails on an unbindable Logging agent, or whose teardown still mails, has
  # only this composition to lengthen them in.
  logging_identity_propagation_duration = var.drift_pubsub_logging_identity_propagation_duration
  # The drift ingress follows the scope: one sink per project the plan lists
  # in it from the declaration alone, into this install's topic, so a change
  # on a scoped project's cluster reaches the detector like one on the
  # management cluster's. scope_export_projects, not the pool's set: a
  # container member the Asset index skips for one plan would otherwise lose
  # its sink and the records until the next plan (the output's description).
  # Less the scope's own exclusions, a glob there matched here as the
  # reconcile matches it, and less drift_pubsub_source_exclude_projects, the
  # per-project way to keep
  # reading a project's clusters without exporting its logs, for a project
  # where the applying identity cannot mint the Logging agent or write the
  # sink. Empty on an install with no declared scope, where the module creates
  # the host's sink alone. The per-project override is the host's
  # sink_writer_identity_override for a source project, keyed by its ID, and
  # reaches here the same way.
  source_projects                       = local.drift_pubsub_source_projects
  source_sink_writer_identity_overrides = local.drift_pubsub_source_sink_writer_identity_overrides

  # From outside the depends_on below, which defers every data source in the
  # module whenever a member of required_apis has a planned change; read in
  # there, the numbers made each publish grant "(known after apply)" and,
  # member being ForceNew, replaced it while its sink stayed live. Narrowing
  # the depends_on to the three APIs the module needs does not help, because
  # Terraform resolves an indexed depends_on reference to the whole resource.
  # read_project_numbers is a literal, and source_project_numbers is keyed on
  # the source_projects list rather than on the data source: terraform import,
  # which lifecycle.sh runs to adopt existing resources before an apply,
  # leaves a data source with no instance in state unknown as a whole (with
  # no source projects, the drift_pubsub_source read has none), so keys taken
  # from it, or a count that followed a number, would fail every import.
  read_project_numbers   = false
  project_number         = data.google_project.drift_pubsub[0].number
  source_project_numbers = { for project in local.drift_pubsub_source_projects : project => data.google_project.drift_pubsub_source[project].number }

  depends_on = [google_project_service.required]
}

module "github_minter" {
  source = "../../modules/github-minter"
  count  = var.enable_github_minter ? 1 : 0

  project_id         = var.project_id
  location           = var.location
  namespace          = var.namespace
  service_account_id = var.github_minter_service_account_id
  ksa_name           = var.github_minter_ksa_name
  kms_keyring_name   = var.github_minter_kms_keyring
  kms_key_name       = var.github_minter_kms_key
  # The owning install, which lifecycle.sh's adoption step checks before it
  # imports a key ring or key this state doesn't hold (#3504). None on a key
  # this install shares on purpose: the labels stay its owner's. `labels` on
  # the crypto key is non-authoritative (provider 5.x), so an empty map leaves
  # the owner's labels where they are rather than removing them.
  owner_labels = var.github_minter_shared_kms_key == "${var.github_minter_kms_keyring}/${var.github_minter_kms_key}" ? {} : {
    "kube-agents-cluster"   = var.cluster_name
    "kube-agents-namespace" = var.namespace
  }
  owner_description = "kube-agents GitHub token minter for install ${var.cluster_name}/${var.namespace}"

  # module.gke_cluster for the reason module.kube_agents_iam's depends_on
  # states in full: the module's workload_identity binding names the pool as
  # an interpolated string, so Terraform sees no edge to the cluster whose
  # creation brings the pool into existence, and on a first install into a new
  # project the binding fails with "Identity Pool does not exist".
  depends_on = [google_project_service.required, module.gke_cluster]
}

# Stockout Investigator Pub/Sub Infrastructure (Topic, Subscription, Logging Sink, IAM).
# Declaratively provisioned by the composition when enable_stockout_investigator = true.
# Matches the resource names and, unless stockout_pubsub_sink_test_log_only
# narrows it, the filter configuration created imperatively by
# agentplugins/gke-stockout-investigator/install.sh, and orders the sink after
# its publish grant (and a destroy-time drain wait) so Cloud Logging never
# exports to an ungranted or deleted topic.
#
# Omit depends_on = [google_project_service.required] here deliberately: that
# for_each changes whenever a toggle or upgrade adds an API, which would defer
# this read until apply, turn member "(known after apply)" on a ForceNew IAM
# member, and replace stockout_sink_writer while the sink stays live. Existing
# GKE projects normally already have Resource Manager active (and install.sh /
# lifecycle.sh enable cloudresourcemanager.googleapis.com via google_project_service.required);
# callers on a fresh project without Resource Manager active rely on an ADC quota
# project or enabling cloudresourcemanager.googleapis.com first.
data "google_project" "stockout" {
  count      = var.enable_stockout_investigator ? 1 : 0
  project_id = var.project_id
}

locals {
  # Partitioned projects look like <partition>:<project>; legacy domain-scoped IDs look like example.com:my-project and stay in the standard universe.
  stockout_service_agent_domain          = length(split(":", var.project_id)) == 2 && !strcontains(split(":", var.project_id)[0], ".") ? "${split(":", var.project_id)[0]}-system.iam.gserviceaccount.com" : "iam.gserviceaccount.com"
  derived_stockout_sink_writer_identity  = var.enable_stockout_investigator ? "serviceAccount:service-${data.google_project.stockout[0].number}@gcp-sa-logging.${local.stockout_service_agent_domain}" : null
  expected_stockout_sink_writer_identity = var.enable_stockout_investigator ? coalesce(var.stockout_pubsub_sink_writer_identity_override, local.derived_stockout_sink_writer_identity) : null
  # The logs the sink exports: the synthetic test-stockout log and the cluster autoscaler's visibility log, as
  # install.sh of the plugin has them, or the test log alone (stockout_pubsub_sink_test_log_only).
  stockout_sink_log_clause = var.stockout_pubsub_sink_test_log_only ? "log_id(\"test-stockout\")" : "(log_id(\"test-stockout\") OR log_id(\"container.googleapis.com/cluster-autoscaler-visibility\"))"
}

resource "google_project_service_identity" "stockout_logging" {
  count    = var.enable_stockout_investigator ? 1 : 0
  provider = google-beta

  project = var.project_id
  service = "logging.googleapis.com"

  depends_on = [google_project_service.required]
}

resource "time_sleep" "stockout_logging_identity" {
  count           = var.enable_stockout_investigator ? 1 : 0
  create_duration = var.stockout_pubsub_logging_identity_propagation_duration

  triggers = {
    logging_service_identity = google_project_service_identity.stockout_logging[0].id
    duration                 = var.stockout_pubsub_logging_identity_propagation_duration
  }
}

resource "google_pubsub_topic" "stockout_alerts" {
  #checkov:skip=CKV_GCP_83:Stockout alert topic uses default Google-managed encryption keys
  count   = var.enable_stockout_investigator ? 1 : 0
  project = var.project_id
  name    = var.stockout_pubsub_topic

  depends_on = [google_project_service.required]
}

resource "google_pubsub_subscription" "stockout_alerts" {
  count   = var.enable_stockout_investigator ? 1 : 0
  project = var.project_id
  name    = var.stockout_pubsub_subscription
  topic   = google_pubsub_topic.stockout_alerts[0].id

  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"

  expiration_policy {
    ttl = ""
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }
}

# Bind on the topic ID (not name) and derive the Logging agent identity from the
# project number so the publish grant precedes the sink rather than racing it.
resource "google_pubsub_topic_iam_member" "stockout_sink_writer" {
  count   = var.enable_stockout_investigator ? 1 : 0
  project = var.project_id
  topic   = google_pubsub_topic.stockout_alerts[0].id
  role    = "roles/pubsub.publisher"
  member  = local.expected_stockout_sink_writer_identity

  depends_on = [time_sleep.stockout_logging_identity]
}

resource "time_sleep" "stockout_sink_drain" {
  count            = var.enable_stockout_investigator ? 1 : 0
  destroy_duration = var.stockout_pubsub_sink_drain_duration

  depends_on = [google_pubsub_topic_iam_member.stockout_sink_writer]
}

resource "google_logging_project_sink" "stockout_alerts" {
  count       = var.enable_stockout_investigator ? 1 : 0
  project     = var.project_id
  name        = var.stockout_pubsub_sink
  destination = "pubsub.googleapis.com/${google_pubsub_topic.stockout_alerts[0].id}"
  filter      = "${local.stockout_sink_log_clause} AND (resource.labels.cluster_name=\"${module.gke_cluster.cluster_name}\" OR jsonPayload.resource.labels.cluster_name=\"${module.gke_cluster.cluster_name}\") AND (jsonPayload.messageId:(\"scale.up.error.out.of.resources\" OR \"scale.up.error.quota.exceeded\" OR \"scale.up.error.ip.space.exhausted\" OR \"scale.up.no.scale.up\") OR jsonPayload.noDecisionStatus.noScaleUp:* OR jsonPayload.resultInfo.results.errorMsg.messageId:(\"scale.up.error.out.of.resources\" OR \"scale.up.error.quota.exceeded\" OR \"scale.up.error.ip.space.exhausted\" OR \"scale.up.no.scale.up\"))"

  unique_writer_identity = true

  lifecycle {
    postcondition {
      condition     = self.writer_identity == local.expected_stockout_sink_writer_identity
      error_message = "sink ${var.stockout_pubsub_sink} publishes as ${self.writer_identity}, not the ${local.expected_stockout_sink_writer_identity} that roles/pubsub.publisher was granted to, so it cannot write to topic ${var.stockout_pubsub_topic}. The sink already exists and is exporting: this check runs after it is created and does not remove it, so until you resolve this every export fails with topic_permission_denied and Cloud Logging mails an \"[ACTION REQUIRED] sink configuration error\" to every principal holding roles/owner on ${var.project_id}. To stop that now, either delete the sink (gcloud logging sinks delete ${var.stockout_pubsub_sink} --project=${var.project_id}) or grant roles/pubsub.publisher on ${var.stockout_pubsub_topic} to ${self.writer_identity} by hand -- the hand grant stops the mail but will NOT clear this check, which compares identities rather than grants. The fix that clears it is stockout_pubsub_sink_writer_identity_override = \"${self.writer_identity}\", which moves the grant and this check onto the identity Logging reported; through the install.sh / upgrade.sh front doors set it as a passthrough line in install.env, TF_VAR_stockout_pubsub_sink_writer_identity_override=\"${self.writer_identity}\", because those regenerate terraform.tfvars wholesale on every run and a key added there by hand is gone on the next one. A hand-driven apply sets it in terraform.tfvars instead."
    }
  }

  depends_on = [time_sleep.stockout_sink_drain]
}

resource "google_pubsub_subscription_iam_member" "stockout_agent_subscriber" {
  count        = var.enable_stockout_investigator ? 1 : 0
  project      = var.project_id
  subscription = google_pubsub_subscription.stockout_alerts[0].id
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${module.kube_agents_iam.service_account_email}"
}

resource "google_pubsub_subscription_iam_member" "stockout_agent_viewer" {
  count        = var.enable_stockout_investigator ? 1 : 0
  project      = var.project_id
  subscription = google_pubsub_subscription.stockout_alerts[0].id
  role         = "roles/pubsub.viewer"
  member       = "serviceAccount:${module.kube_agents_iam.service_account_email}"
}

# The skill calls of profile tasks, counted from the worker adapter's log: the
# start line of a tool call names the skill on a call of the harness's skill
# tool, as a skill of the task's persona or "other". The count is the worker's
# own word: a process in the worker can omit or forge a line, so no alert and
# no gate reads this metric. The filter's message and key are the adapter's
# constants, and its container and namespace suffix the operator's;
# tests/test_profile_skill_metric_filter.py holds this text to them.
resource "google_logging_metric" "profile_skill_calls" {
  count       = var.enable_profile_skill_metric ? 1 : 0
  project     = var.project_id
  name        = "${var.cluster_name}-profile-worker-reported-skill-calls"
  description = "Skill calls that profile tasks started, by skill, as the worker's own log line reports them. This is the worker's own word: a process in the worker can omit or forge a line. For trends only; no alert and no gate reads it."
  filter      = "resource.type=\"k8s_container\" AND resource.labels.cluster_name=\"${module.gke_cluster.cluster_name}\" AND resource.labels.namespace_name=\"${var.namespace}-profiles\" AND resource.labels.container_name=\"worker\" AND jsonPayload.msg=\"tool call started\" AND jsonPayload.skill:*"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"

    labels {
      key         = "skill"
      value_type  = "STRING"
      description = "The skill the call named: a skill of the task's persona, or other."
    }
  }

  label_extractors = {
    skill = "EXTRACT(jsonPayload.skill)"
  }
}

# cert-manager's values, rendered once for helm_release.cert_manager and for
# output.cert_manager_helm_release, which a pipeline that installs the charts
# itself (install_helm_releases = false) reads. Helm deep-merges the docs in
# order, so the mirror overrides (second doc, present only on a mirrored
# install) reach the image repositories, and the pins (second doc on an
# install that is not mirrored, at the version the pins name) reach the image
# tags, without disturbing the resource patches here.
locals {
  cert_manager_helm_values = concat([yamlencode({
    # cert-manager 1.15+'s spelling; 1.14 and earlier called it installCRDs.
    # Dropping cert_manager_version below 1.15.x means changing this key too.
    crds = {
      enabled = true
    }

    global = {
      leaderElection = {
        namespace = "cert-manager"
      }
    }

    # Small explicit requests: Autopilot bills what is requested, and its
    # defaults are several times these.
    resources = local.cert_manager_resources
    cainjector = {
      resources = local.cert_manager_resources
    }
    webhook = {
      resources = local.cert_manager_resources
    }
  })], local.cert_manager_mirror_values, local.cert_manager_pin_values)
}

# cert-manager, the certificate source for the operator's admission webhooks.
#
# Two deliberate choices:
#   - leader election runs in the cert-manager namespace rather than its
#     kube-system default, which Autopilot restricts. Moving the lease clears
#     that restriction without giving up the lock.
#   - pointing this at a cluster that already runs cert-manager fails on the
#     existing CRDs rather than adopting them. Set enable_cert_manager = false
#     there.
resource "helm_release" "cert_manager" {
  count = var.install_helm_releases && var.enable_cert_manager ? 1 : 0

  name             = "cert-manager"
  repository       = "https://charts.jetstack.io"
  chart            = "cert-manager"
  version          = var.cert_manager_version
  namespace        = "cert-manager"
  create_namespace = true

  # Load-bearing, not hygiene: helm_release.kube_agents renders a Certificate
  # and an Issuer, and the API server rejects both unless cert-manager's own
  # webhook is already serving. wait blocks until the three Deployments report
  # Available, which is what makes the depends_on below mean anything.
  wait    = true
  timeout = 600

  values = local.cert_manager_helm_values

  depends_on = [module.gke_cluster]
}

# The daily alert ceilings that are set. A null key keeps the default in the
# agent image, so it is not passed to the chart.
locals {
  alert_daily_limits = { for bucket, limit in var.alert_daily_limits : bucket => limit if limit != null }
}

# The operator's own data volume size (agentDataStorageSize), which is also the
# platform_agent_storage_size default. That value passes the chart nothing, so
# the CR carries no spec.storage and the operator default applies.
# tests/test_platform_agent_storage_size_defaults.py pins this local, the
# variable default and install.defaults.env to the operator constant.
locals {
  platform_agent_default_storage_size = "50Gi"
}

# The kube-agents release's values, rendered once: the release reads them when
# install_helm_releases is true, and output.kube_agents_helm_values hands the
# same documents to a pipeline that installs the chart itself when it is false.
locals {
  # The chart, by its path inside this repository or a release bundle, and
  # from this directory.
  kube_agents_chart_repo_path = "charts/kube-agents"
  kube_agents_chart_dir       = "${path.module}/../../../${local.kube_agents_chart_repo_path}"
  # The chart's own version, which the release states so the provider never
  # infers it (see helm_release.kube_agents) and the output hands on.
  kube_agents_chart_version = yamldecode(file("${local.kube_agents_chart_dir}/Chart.yaml")).version
  # The chart's appVersion, and whether the chart records its release's
  # profile image digests (the release stamp writes release-digests.yaml; a
  # checkout of main has none). Read by check.profile_images_pinned_by_digest.
  kube_agents_chart_app_version = tostring(yamldecode(file("${local.kube_agents_chart_dir}/Chart.yaml")).appVersion)
  kube_agents_chart_has_digests = fileexists("${local.kube_agents_chart_dir}/release-digests.yaml")

  kube_agents_helm_values = [yamlencode({
    # Reaches every image this release pulls, including the two the chart
    # does not render itself — the agent Deployment and the shell sandbox
    # StatefulSet the operator resolves at reconcile time (the fluent-bit
    # sidecar follows thirdPartyImageRegistry). See the chart README's
    # "Installing from a mirrored registry".
    #
    # It does NOT reach helm_release.cert_manager above: that is a separate
    # release of an upstream chart, and these values are not passed to it.
    # When third_party_image_registry is set, local.cert_manager_mirror_values
    # carries it to that release's image repositories, so a fully mirrored
    # install pulls cert-manager from the mirror too.
    global = {
      imageRegistry           = var.image_registry
      thirdPartyImageRegistry = var.third_party_image_registry
      # Secret names only. The Secrets themselves are created out of band, so
      # no registry credential is ever written to Terraform state.
      imagePullSecrets = var.image_pull_secrets
    }
    # The sandbox is built from this repository at the same commit as the
    # agent and the operator, so it takes image_tag with them. It needs its own
    # entry because the chart always names it in AGENT_SANDBOX_IMAGE, which
    # wins over the operator's own derivation: unlike the credential broker,
    # which comes from the agent image with the trailing name swapped, nothing
    # moves the sandbox with the agent image.
    # Leaving it out pins the sandbox to Chart.appVersion while everything
    # around it moves, which fails the pull rather than running the wrong code.
    agentSandbox = {
      image = {
        tag = var.image_tag
      }
    }
    operator = merge(
      {
        image = {
          tag = var.image_tag
        }
        # The composition installs cert-manager, so unlike a bare `helm install`
        # it can turn the admission webhooks on. failurePolicy stays at the
        # chart's Ignore: this release creates the PlatformAgent CR too, and Helm
        # registers the webhooks before the operator holds a certificate.
        webhooks = {
          enabled = var.enable_webhooks
        }
      },
      # Only while on, so an install that leaves it off renders the values it did.
      var.card_stop_enabled ? {
        cardStop = {
          enabled = true
        }
      } : {},
    )
    litellm = merge(
      {
        modelProvider    = var.model_provider
        modelDefaultName = var.model_default_name
        maxTokens        = var.model_max_tokens
      },
      # Only when named, so an install without one renders the values it did.
      var.litellm_env_secret_name != "" ? {
        envFromSecret = var.litellm_env_secret_name
      } : {},
      local.use_vertex ? {
        vertex = {
          serviceAccountName = local.litellm_ksa
          serviceAccountAnnotations = {
            "iam.gke.io/gcp-service-account" = module.litellm_vertex_iam[0].service_account_email
          }
          projectId = local.vertex_project
          location  = local.vertex_location
        }
      } : {},
      # Only for this provider, so every other install renders the values it
      # did before. A target port of 0 is the variable's "unset", which the
      # chart spells null.
      local.use_openai_compatible ? {
        openaiCompatible = {
          apiBase     = var.openai_compatible_api_base
          targetPort  = var.openai_compatible_target_port == 0 ? null : var.openai_compatible_target_port
          egressCIDRs = var.openai_compatible_egress_cidrs
          caBundleSecretRef = {
            name = var.openai_compatible_ca_secret_name
            key  = local.openai_compatible_ca_key
          }
        }
      } : {},
      # The chart turns redaction on by default, so off has to be said
      # (enabled = false), and enabled is rendered only when set: the chart
      # reads an explicit true as an opt-in that keeps IP pseudonymisation
      # when ip_action is unset, and an absent key as its default (IP off).
      # Two conditionals, each against {}, because the two shapes are
      # different object types and one conditional cannot return both. Unset
      # rule keys are dropped, and so is an unset ip_action: yamlencode writes
      # them as null, which the chart refuses, and an absent action is the
      # chart's own default.
      coalesce(var.litellm_redaction.enabled, true) ? {
        redaction = merge(
          var.litellm_redaction.enabled == null ? {} : { enabled = true },
          {
            ip = merge(
              { allowCidrs = var.litellm_redaction.allow_cidrs },
              var.litellm_redaction.ip_action == null ? {} : { action = var.litellm_redaction.ip_action },
            )
            rules = [for r in var.litellm_redaction.rules : { for k, v in r : k => v if v != null }]
          },
        )
      } : {},
      coalesce(var.litellm_redaction.enabled, true) ? {} : { redaction = { enabled = false } },
      # Only above zero, for the same reason: an install without a spend
      # ceiling renders the gateway ConfigMap, and its checksum, as before.
      var.litellm_budget.usd > 0 ? {
        budget = {
          usd    = var.litellm_budget.usd
          period = var.litellm_budget.period
        }
      } : {}
    )
    # merge(), so the default storage size adds no key and the CR carries no
    # spec.storage.
    platformAgent = merge({
      # The durable record of an adoption that accepted a cluster with no
      # NetworkPolicy enforcement. Derived from what the module read, not from
      # the variable that admitted it: a cluster that later gains Dataplane V2
      # drops the annotation on the next apply, and one that never lacked
      # enforcement never carries it, whatever accept_no_network_policy says.
      annotations = module.gke_cluster.network_policy_enforced ? {} : {
        "kubeagents.x-k8s.io/network-policy-enforcement" = "absent-accepted"
      }
      harness = merge(
        {
          clusterName = module.gke_cluster.cluster_name
          location    = module.gke_cluster.cluster_location
          projectId   = var.project_id
          experimental = {
            shellSandbox = {
              # Sandboxes the model-executing pods (<agent>-shell, AgentProfile
              # workers, and A2A session pods) under gVisor by default on
              # Autopilot and whenever a Standard gVisor pool is enabled.
              runtimeClassName = local.sandbox_runtime_class
            }
          }
          # null leaves a field out of the CR so the CRD default applies — the
          # chart's compactFields drops nulls and empty strings.
          hermes = {
            dashboardEnabled = var.hermes_dashboard_enabled
          }
          memory = {
            enabled            = var.memory_enabled
            provider           = var.memory_provider
            userProfileEnabled = var.user_profile_enabled
          }
        },
        # The subscription the drift detector pulls from, so a renamed
        # drift_pubsub_subscription is the one it reads: the detector's own
        # default is the module's default name and nothing else would carry a
        # rename to it. Only when the module exists -- the chart renders a
        # driftDetector block into the CR as soon as one field is set, and an
        # install that never asked for drift detection should not carry one
        # (the chart's platform-agent-cr.yaml says why).
        #
        # enabled is null rather than false when the detector is off, so the
        # CRD's own default applies and the rendered CR is byte-identical to
        # what an ingress-only install produced before this variable existed.
        # The chart's compactFields drops nulls; it does not drop false.
        var.enable_drift_pubsub ? {
          driftDetector = {
            subscription = module.drift_pubsub[0].subscription_name
            enabled      = var.enable_drift_detector ? true : null
          }
        } : {},
        # A one-server A2A bus where the cluster cannot hold three: the bus's
        # three NATS servers each need their own node, and a zonal Standard
        # cluster's default pool is one node, so the second server would wait
        # Pending and the bus would never form. extra_helm_values can still
        # set busReplicas (the second document deep-merges over this one).
        local.bus_single_server ? {
          tuning = { busReplicas = 1 }
        } : {}
      )
      deployment = merge(
        {
          image = {
            tag = var.image_tag
          }
          availability = {
            # The agent gateway pod (<agent>-gateway) does not execute
            # model-authored shell commands and holds SQLite databases whose
            # WAL mode gVisor corrupts on the gofer mount; leave its
            # RuntimeClass empty here so gVisor sandboxes the model-executing
            # pods via harness.experimental.shellSandbox instead.
            runtimeClassName = ""
          }
        },
        # Empty leaves the chart/operator default (small) in effect cleanly; the
        # composition defaults to "auto" so installs scale automatically unless
        # explicitly overridden or cleared.
        var.platform_agent_sizing_profile == "" ? {} : {
          sizingProfile = var.platform_agent_sizing_profile
        },
        # Only when a ceiling is set. A default install then keeps the
        # release values that it had before, and a re-tag to a chart without
        # the key finds no undeclared value.
        length(local.alert_daily_limits) > 0 ? {
          alertDailyLimits = local.alert_daily_limits
        } : {}
      )
      security = {
        # With annotations set, the OPERATOR creates and manages the KSA (see
        # the chart README's ServiceAccount-ownership section); this one wires
        # Workload Identity to the GSA the kube-agents-iam module created.
        # The KSA module.kube_agents_iam bound above -- one variable, so the
        # binding cannot name a KSA the pod does not run as.
        serviceAccountName = var.agent_ksa_name
        serviceAccountAnnotations = {
          "iam.gke.io/gcp-service-account" = module.kube_agents_iam.service_account_email
        }
        disallowSecretsRead = var.disallow_secrets_read
        # The mapping the credential broker selects from, one row per project
        # the module provisioned a member for. It has to reach the cluster as
        # data rather than being recomputed there: the broker refuses a
        # project it has no entry for, so a second implementation of the
        # naming rule would turn a mismatch into a refusal at request time
        # instead of a diff at plan time. `enabled` is the arming switch the
        # operator reads; the list is empty while it is false.
        scopedServiceAccountPool = {
          enabled = var.scoped_pool_enabled
          serviceAccounts = [
            for project_id in sort(keys(module.kube_agents_iam.scoped_service_accounts)) : {
              projectId           = project_id
              serviceAccountEmail = module.kube_agents_iam.scoped_service_accounts[project_id]
            }
          ]
        }
      }
      # The same object the IAM module bound above, so the CR declares no
      # project the module did not also bind. Always rendered, empty lists
      # included: the reconcile reads a present block with an empty projects
      # list as the declaration that drops projects, and an absent block as no
      # declaration at all (docs/designs/multi-project-scope.md §7), so
      # removing the last scoped project here has to reach the CR as an
      # emptied block, never as a missing one.
      scope = {
        projects       = var.scope.projects
        folders        = var.scope.folders
        organizations  = var.scope.organizations
        sharedVpcHosts = var.scope.shared_vpc_hosts
        metricsScopes  = var.scope.metrics_scopes
        maxProjects    = var.scope.max_projects
        exclude = {
          projects = var.scope.exclude.projects
          clusters = [
            for cluster in var.scope.exclude.clusters : {
              projectId   = cluster.project_id
              location    = cluster.location
              clusterName = cluster.cluster_name
            }
          ]
        }
      }
      credentials = {
        create = true
        data   = local.credentials
      }
      integration = local.platform_agent_integration
      }, var.platform_agent_storage_size == local.platform_agent_default_storage_size ? {} : {
      storage = { size = var.platform_agent_storage_size }
    })
    # The minter's Kubernetes half (Deployment, Service, NetworkPolicy, KSA,
    # minty rule ConfigMap, github-app-credentials Secret); the GCP half is
    # module.github_minter above. The App private key still has to be imported
    # into the module's KMS key before the Deployment goes Ready — see the
    # github-minter module README.
    githubMinter = merge(
      {
        enabled = var.enable_github_minter
        org     = local.github_org
        repo    = local.github_repo_name
        appId   = var.github_app_id
        # The minty rule's only gate on each of its three scopes
        # (platform-agent-scope, platform-agent-read-scope and
        # platform-agent-sweep-scope) is assertion.email
        # against this value; left unset the chart falls back to the fixed
        # kubeagents-platform-gsa name, so an install that overrides
        # agent_service_account_id would annotate one GSA and allowlist another.
        allowedServiceAccount = module.kube_agents_iam.service_account_email
        kms = {
          keyring = var.github_minter_kms_keyring
          key     = var.github_minter_kms_key
        }
      },
      # The chart annotates the minter KSA with gsaName and otherwise falls back
      # to the fixed kubeagents-github-minter-gsa, so an install that sets
      # github_minter_service_account_id would create one GSA and have the pod
      # impersonate another. Only when the module exists: a null here would
      # be a Helm null, which deletes the chart default instead of keeping it.
      # ksaName from the same variable as the module's ksa_name, so the
      # binding and the pod name one KSA.
      var.enable_github_minter ? {
        gsaName = module.github_minter[0].service_account_id
        ksaName = var.github_minter_ksa_name
      } : {}
    )
    # The browser chat page for installs with no chat platform. Its image
    # follows platformAgent.deployment.image.tag and global.imageRegistry,
    # and its Service is ClusterIP by construction. agentIdentity is what the
    # console's identity box shows: the console holds no credentials to read
    # IAM, so the agent's GSA and project roles are recorded here at apply.
    webConsole = {
      enabled = var.web_console_enabled
      agentIdentity = {
        gcpServiceAccount = module.kube_agents_iam.service_account_email
        roles             = sort(module.kube_agents_iam.agent_project_roles)
      }
    }
    plugins = {
      pubsubPlatform = merge(
        {
          enabled = var.enable_pubsub_platform || var.enable_stockout_investigator
        },
        var.image_tag != "" ? {
          image = {
            tag = var.image_tag
          }
        } : {}
      )
      stockoutInvestigator = merge(
        {
          enabled     = var.enable_stockout_investigator
          clusterName = module.gke_cluster.cluster_name
          pubsub = {
            topic        = var.stockout_pubsub_topic
            subscription = var.stockout_pubsub_subscription
            sink         = var.stockout_pubsub_sink
          }
        },
        var.image_tag != "" ? {
          image = {
            tag = var.image_tag
          }
        } : {}
      )
    }
    }),
    # Second document rather than a merge() into the first: Helm deep-merges
    # successive values documents, so a caller can reach a single leaf
    # (litellm.otel, one harness knob) without restating the block around it.
    # A merge() here would be one level deep and would silently drop the rest of
    # whichever top-level key was passed.
    yamlencode(var.extra_helm_values),
  ]
}

resource "helm_release" "kube_agents" {
  count = var.install_helm_releases ? 1 : 0

  name             = "kube-agents"
  chart            = local.kube_agents_chart_dir
  namespace        = var.namespace
  create_namespace = true

  # This wait is the install's rollout gate, and 600 is not the provider
  # default (300) restated: hindsight-api budgets 300s of startupProbe for its
  # in-process model load on top of a 1.4 GB image pull, so the provider
  # default gives up on a cold node that is loading normally. Keep it above
  # the startup budget plus a slow pull (300+240) and below hindsight-api's
  # progressDeadlineSeconds (900) — past that the Deployment reports failure
  # and waiting longer buys nothing. tests/test_hindsight_probes.py asserts
  # the ordering.
  wait    = true
  timeout = 600

  # Opt-in (HELM_UPGRADE_INSTALL in install.env). The helm provider can drop a
  # live release from state when a refresh lookup errors
  # (hashicorp/terraform-provider-helm#1669), and the next apply then plans a
  # create that fails with "cannot re-use a name that is still in use" (#4108).
  # With this on, that create runs as `helm upgrade --install` and adopts the
  # release. It adopts any release of this name in the namespace, including one
  # another Terraform state or a manual `helm install` owns, so it is only for
  # long-lived environments whose own state owns the release. Off, a conflicting
  # first install fails loudly.
  upgrade_install = var.helm_upgrade_install

  # The chart's own version, stated so the provider never infers it. With
  # upgrade_install on and version unset, the provider's plan asks the cluster
  # for the installed release's version: that fails before the cluster exists,
  # so a from-nothing install could not plan, and it plans the installed
  # version, so the apply after any chart version change fails with
  # "Provider produced inconsistent result". This is the value the provider
  # computes from the chart anyway, so it changes no existing plan.
  version = local.kube_agents_chart_version

  values = local.kube_agents_helm_values

  # The Vertex entries are no-ops when model_provider is not "vertex_ai"; without
  # them the gateway can be serving before its API and role grant land.
  # cert_manager is listed even when enable_cert_manager is false — depends_on to
  # a resource with count = 0 is satisfied immediately, so it costs nothing in
  # that case and is the ordering guarantee in the case that matters.
  # module.kube_agents_iam, so the scope's per-project bindings exist before
  # the CR that declares those projects is written; the values above already
  # depend on the module's service account, not on its bindings.
  depends_on = [
    module.gke_cluster,
    module.kube_agents_iam,
    google_project_service.vertex_ai,
    google_project_iam_member.litellm_vertex_user,
    helm_release.cert_manager,
    google_pubsub_topic.stockout_alerts,
    google_pubsub_subscription.stockout_alerts,
    google_logging_project_sink.stockout_alerts,
    google_pubsub_topic_iam_member.stockout_sink_writer,
    google_pubsub_subscription_iam_member.stockout_agent_subscriber,
    google_pubsub_subscription_iam_member.stockout_agent_viewer,
  ]

  lifecycle {
    # Repeats the web console's check on the values output so it is also
    # checked here, before the install, when it is only known at apply.
    precondition {
      condition     = local.web_console_network_policy_ok
      error_message = local.web_console_network_policy_error
    }
  }
}

# The release gained a count for install_helm_releases. An install from before
# it holds the release at the unindexed address; this moves it in state on the
# next apply rather than destroying and recreating it.
moved {
  from = helm_release.kube_agents
  to   = helm_release.kube_agents[0]
}
