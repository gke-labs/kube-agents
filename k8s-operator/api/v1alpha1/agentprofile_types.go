/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package v1alpha1

import (
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// AgentProfile is the A2A side's profile: one kind of agent pod, described once,
// that the operator renders a ServiceAccount, a bus identity and a directory card
// from. It is not a Hermes profile (a directory under $HERMES_HOME/profiles that
// the platform agent scaffolds); those stay as they are until the Hermes-side
// profile model is retired. docs/designs/spec-subagent-profiles.md is the design
// of record, and AgentProfileSpec is its field table, field for field
// (TestAgentProfileFieldsMatchTheSpecTable).
//
// Everything an AgentProfile renders is dark unless a PlatformAgent is bound
// in its namespace.

// DefaultAgentProfileQueueTimeoutSeconds is the spec's default for
// AgentProfileSpec.QueueTimeoutSeconds.
const DefaultAgentProfileQueueTimeoutSeconds = 3600

// AgentProfileTopicPattern is a topic grant as a profile writes it:
// shared.{topic} or agent.{agent}.{topic}, each token a dot-free DNS-1123
// label. The operator adds the a2a.topics. prefix; the callout refuses
// anything else in the same position.
const AgentProfileTopicPattern = `^(shared\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?|agent\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?)$`

// AgentProfileTargetShapeNamespace is the one value of
// AgentProfileSpec.TargetShape: the mark of a profile whose tasks are for one
// namespace of a cluster (docs/designs/profile-namespace-bound.md, "The
// profile and the binding").
const AgentProfileTargetShapeNamespace = "namespace"

// The values of spec.scheduledChildren (#9485).
const (
	AgentProfileScheduledChildrenAccept = "Accept"
	AgentProfileScheduledChildrenRefuse = "Refuse"
)

// AgentProfileSpec defines the desired state of AgentProfile.
// +kubebuilder:validation:XValidation:rule="!has(self.scripts) || self.scripts.all(s, s.timeoutSeconds <= self.lifecycle.activeDeadlineSeconds)",message="each spec.scripts timeoutSeconds must be at most spec.lifecycle.activeDeadlineSeconds"
// +kubebuilder:validation:XValidation:rule="!has(self.identity) || !has(self.identity.serviceAccountName) || self.identity.serviceAccountName.size() == 0 || !has(self.allowedTiers) || size(self.allowedTiers) <= 1",message="spec.identity.serviceAccountName names one ServiceAccount, so it can serve only one tier: leave it unset (the operator creates one per tier) or allow one tier"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.clusterRef)",message="a profile with spec.targetShape may not set spec.clusterRef: it takes no cluster of its own"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.yieldToPinned) || !self.yieldToPinned",message="a profile with spec.targetShape may not set spec.yieldToPinned"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.identity) || !has(self.identity.serviceAccountName) || self.identity.serviceAccountName.size() == 0",message="a profile with spec.targetShape may not set spec.identity.serviceAccountName: the operator creates its ServiceAccounts"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.delegates) || !self.delegates",message="a profile with spec.targetShape may not set spec.delegates"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.repositoryReads) || !self.repositoryReads",message="a profile with spec.targetShape may not set spec.repositoryReads"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.bus) || ((!has(self.bus.publishTopics) || size(self.bus.publishTopics) == 0) && (!has(self.bus.subscribeTopics) || size(self.bus.subscribeTopics) == 0))",message="a profile with spec.targetShape may not set a topic in spec.bus"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.scripts) || size(self.scripts) == 0",message="a profile with spec.targetShape may not set spec.scripts"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.scriptsOnly) || !self.scriptsOnly",message="a profile with spec.targetShape may not set spec.scriptsOnly"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.allowedTiers) || !self.allowedTiers.exists(t, t == 'unattended')",message="a profile with spec.targetShape may not list the unattended tier in spec.allowedTiers"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.scheduledChildren) || self.scheduledChildren != 'Accept'",message="a profile with spec.targetShape may not set spec.scheduledChildren to Accept"
// +kubebuilder:validation:XValidation:rule="!has(self.scheduledChildren) || self.scheduledChildren != 'Accept' || !has(self.allowedTiers) || self.allowedTiers.exists(t, t == 'read')",message="spec.scheduledChildren Accept needs read in spec.allowedTiers: a scheduled run's child runs at read"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || !has(self.parameters) || !self.parameters.exists(p, p.name == 'project' || p.name == 'location' || p.name == 'cluster')",message="a profile with spec.targetShape may not declare the parameter project, location or cluster"
// +kubebuilder:validation:XValidation:rule="!has(self.targetShape) || (has(self.parameters) && self.parameters.exists(p, p.name == 'namespace' && has(p.required) && p.required))",message="a profile with spec.targetShape must declare the parameter namespace as required"
type AgentProfileSpec struct {
	// Description is the routing blurb, rendered into the A2A agent card.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=4096
	// +kubebuilder:validation:XValidation:rule="self.trim().size() > 0",message="description is the routing blurb the agent card is rendered from and must not be blank"
	// +required
	Description string `json:"description"`

	// Persona is the OCI artifact holding the persona (persona.yaml,
	// instructions.md, skills/, mcp.yaml) under its /files directory, mounted
	// read-only at /persona.
	// +required
	Persona AgentProfilePersona `json:"persona"`

	// Harness is the worker image and its model routing.
	// +required
	Harness AgentProfileHarness `json:"harness"`

	// Tools are OCI images of command-line tools for the profile's pods. Each
	// is mounted read-only at /opt/tools/<name> and its bin/ directory is put
	// at the end of PATH, in list order, so one tools image serves every
	// harness. A tools
	// image holds no credentials: a tool that needs them (kubectl or gcloud
	// against the fleet, a forge CLI) gets them from the broker, per task.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=16
	// +optional
	Tools []AgentProfileTool `json:"tools,omitempty"`

	// Bus holds topic grants beyond the task subjects every executor gets.
	// Absent or empty grants no topic at all.
	// +optional
	Bus AgentProfileBus `json:"bus,omitempty"`

	// Identity names the ServiceAccount the profile's pods run as. Absent, the
	// operator creates one with zero RBAC bindings: the token exists to
	// authenticate to the bus and the credential broker, not to talk to the
	// API server.
	// +optional
	Identity AgentProfileIdentity `json:"identity,omitempty"`

	// ClusterRef is set on cluster agents only: the cluster this profile is
	// scoped to, as structured data rather than a parsed name.
	// +optional
	ClusterRef *AgentProfileClusterRef `json:"clusterRef,omitempty"`

	// YieldToPinned hands a task addressed to this profile to the profile
	// pinned to the task's target cluster (clusterRef), when there is one
	// that doesn't set scriptsOnly.
	// Set it on the generic cluster agent, whose pinned profiles are its
	// per-cluster variants. Leave it unset on a specialist: a task addressed
	// to one by name keeps its own persona on a pinned cluster. It has no
	// effect on a pinned profile, or on one that takes no target.
	// +optional
	YieldToPinned bool `json:"yieldToPinned,omitempty"`

	// Delegates lets this profile's tasks hand tasks on to other profiles.
	// With it set, the profile's worker offers its model tasks a delegate
	// tool, and a task that delegates stays open until its children report
	// back (or its deadline nears), then answers from their reports. On a
	// profile that sets scriptsOnly, it lets a scheduled script run ask for
	// script children instead: the worker serves the running script a socket of its
	// own for that task (A2A_DELEGATE_SOCKET, with the run's targets in
	// KA_DELEGATE_TARGETS_FILE), on which the script starts a round of
	// children, each naming a script the target profile lists and carrying no
	// prompt, and waits for their results. A task that is itself a delegated
	// child gets neither the tool nor the socket. The gateway refuses a
	// delegation from a task of a profile without it, and a child it starts
	// is held to the gateway's delegation checks (tier, scope, chain, the
	// target's allow-lists) whatever this says.
	// +optional
	Delegates bool `json:"delegates,omitempty"`

	// ScheduledChildren says whether a scheduled run's delegated child may
	// run on this profile (#9485). Such a child runs at read, so the profile
	// must also list read. Accept takes them and Refuse doesn't, whatever
	// allowedTiers says. Absent keeps the earlier rule: the profile takes
	// them only when allowedTiers lists a tier of the unattended mode (the
	// built-in unattended, or a Tier resource of that mode). Whether the
	// profile runs on its own schedule is still that listed tier alone.
	// +kubebuilder:validation:Enum=Accept;Refuse
	// +optional
	ScheduledChildren string `json:"scheduledChildren,omitempty"`

	// RepositoryReads lets this profile's read-tier tasks that name no
	// cluster read the install's managed repositories. With it set, the
	// dispatcher mints such a task a repository-read credential: no target,
	// no permit, and the credential broker admits it to the version-control
	// read verbs alone (identity, clone, issue list and view, pull request
	// list and view, branch view). A task that names a cluster, carries a
	// trigger or runs at another tier is minted as before. Such a task that is
	// a person's own turn carries the requester on this credential but not
	// interactive, which it can't carry beside the repository reads. Unset, a
	// no-cluster task of this profile reaches no version-control verb.
	// +optional
	RepositoryReads bool `json:"repositoryReads,omitempty"`

	// Lifecycle bounds one task's wall clock and how long the finished Job
	// lingers.
	// +required
	Lifecycle AgentProfileLifecycle `json:"lifecycle"`

	// QueueTimeoutSeconds is how stale a queued submission may be, by its
	// JetStream server ingest time, before the dispatcher refuses to run it.
	// Absent or zero means DefaultAgentProfileQueueTimeoutSeconds.
	// +kubebuilder:validation:Minimum=0
	// +optional
	QueueTimeoutSeconds int32 `json:"queueTimeoutSeconds,omitempty"`

	// Concurrency is the most tasks of one kind this profile runs at once,
	// across its tiers: top-level tasks and delegated children are each
	// counted against it on their own. It is a cap, not a guarantee: the
	// install's ceiling and reserves, and on an interactive tier the warm
	// pool's pods, can hold a task below it.
	// +kubebuilder:validation:Minimum=1
	// +required
	Concurrency int32 `json:"concurrency"`

	// AllowedTiers are the tiers this profile may run at (#3660, "Tiers and
	// identity"). A task runs at its requester's tier, and the dispatcher
	// refuses one whose tier is not listed here; a pinned production profile
	// might allow only read. Tier is authority, so it lives on the CR, never
	// in the persona. Absent means read alone (AllowedTierList).
	//
	// Each is a tier: the built-in read or unattended, or a Tier resource in
	// the install's namespace (#3659). A name with neither is refused by the
	// operator, which reports TierUnknown. A tier name listed here is at most
	// 10 characters, the length of "unattended": it becomes part of the
	// profile's bus identity, profile-<name>-<tier>, which must fit one
	// 63-character label beside the profile's name, and of its pools' and
	// Jobs' names and labels, whose budgets assume no longer tier. It has no
	// hyphen either: the profile's durables are named
	// profile-<name>-<tier>-<kind>, and a hyphen would let profile a with tier
	// b-c and profile a-b with tier c share one. A longer or hyphenated Tier
	// resource can exist but can't be listed.
	// +listType=set
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=4
	// +kubebuilder:validation:items:MaxLength=10
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9]+$`
	// +optional
	AllowedTiers []string `json:"allowedTiers,omitempty"`

	// Parameters are the task parameters this profile's persona declares, as
	// the gateway and the dispatcher need them without reading the persona
	// image: the gateway routes cluster work to a profile that declares
	// project, location and cluster, and the dispatcher refuses a submission
	// missing a required one. Nothing compares this list with the persona's,
	// so keep the two the same.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=16
	// +optional
	Parameters []AgentProfileParameter `json:"parameters,omitempty"`

	// Scripts are the helper scripts this profile may run as a script-run
	// task (#5622): a built-in schedule's run that execs one of them, with no
	// model turn. A task names a script, and the dispatcher refuses one this
	// list doesn't name. The path comes from here, through the operator's
	// render of the dispatch config, never from the task. Absent means the
	// profile runs no scripts. Set by an admin or the chart, like the rest
	// of the spec.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=16
	// +optional
	Scripts []AgentProfileScript `json:"scripts,omitempty"`

	// ScriptsOnly, set, makes the profile run script-run tasks alone
	// (#5622): the gateway refuses any other submission to it, a chat turn,
	// a model child or a schedule run with a prompt, and the dispatcher
	// refuses one that reaches it anyway. A scheduled script run's child
	// for a script spec.scripts lists is the one child it takes, and only
	// while allowedTiers lists both unattended and read. It is an opt-in,
	// never inferred from spec.scripts, so a profile with no scripts listed
	// yet can still refuse model turns. Absent or false, the profile takes both.
	// +optional
	ScriptsOnly bool `json:"scriptsOnly,omitempty"`

	// TargetShape marks the profile for tasks whose target is one namespace
	// of a cluster, not a whole cluster. The one value is namespace. With it
	// set, the profile may set only description, persona, harness, tools,
	// lifecycle, queueTimeoutSeconds, concurrency, allowedTiers, parameters
	// and resources, with these limits: allowedTiers may not list the tier
	// name unattended, and parameters must declare namespace as required and
	// may not declare project, location or cluster. This rule reads the tier
	// name; the operator refuses a profile with the mark that lists a Tier
	// resource of the unattended mode under another name (IdentityReady is
	// False, with the reason InvalidProfile). The operator reads the mark
	// for two things: that refusal, and the warm pool, where the worker of
	// the profile ends after each task that reached its start and the
	// kubelet starts its container again. No other component reads the
	// mark yet: a task of such a profile takes no target. Absent, none of
	// this applies.
	// +kubebuilder:validation:Enum=namespace
	// +optional
	TargetShape string `json:"targetShape,omitempty"`

	// Resources is the pod resource class.
	// +required
	Resources AgentProfileResources `json:"resources"`
}

// AgentProfileParameter is one declared task parameter. The name is the
// lower-case identifier the persona declares and the worker exports as
// PROFILE_TASK_<NAME> (lib.TaskParameterNameRE).
type AgentProfileParameter struct {
	// +kubebuilder:validation:Pattern=`^[a-z][a-z0-9_]{0,62}$`
	// +required
	Name string `json:"name"`
	// Required means a submission without it is refused.
	// +optional
	Required bool `json:"required,omitempty"`
}

// AgentProfileScriptRoot is the one directory helper scripts ship in: a
// fixed path in the worker image, whose layers are root-owned. A profile's
// script path must lie under it.
const AgentProfileScriptRoot = "/opt/kube-agents/scripts/"

// AgentProfileScript is one helper script a profile allowlists.
type AgentProfileScript struct {
	// Name is how a task names the script: a DNS-1123 label, unique in the
	// list. It is a subject token on the bus, so it can't hold a dot.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`
	// +required
	Name string `json:"name"`

	// Path is the script's absolute path in the worker image, under
	// /opt/kube-agents/scripts/. Each segment starts with a letter, digit or
	// underscore and holds only those, dots and hyphens, so there is no ".."
	// or "." segment, no empty segment, and no shell metacharacter. There is
	// no args field: a script takes its input from the task's parameters.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:Pattern=`^/opt/kube-agents/scripts/[A-Za-z0-9_][-A-Za-z0-9_.]*(/[A-Za-z0-9_][-A-Za-z0-9_.]*)*$`
	// +required
	Path string `json:"path"`

	// TimeoutSeconds bounds one run of the script. It may not exceed
	// spec.lifecycle.activeDeadlineSeconds, which bounds the whole task.
	// The script sees when its run must end, this or the task's deadline if
	// sooner, as KA_SCRIPT_DEADLINE (unix seconds).
	// +kubebuilder:validation:Minimum=1
	// +required
	TimeoutSeconds int32 `json:"timeoutSeconds"`

	// Bus, true, hands the script its worker's own bus connection settings:
	// the bus URL and CA, the pod's bus token path, and the pod name as the
	// bus user (#9951), so the curator client in the worker image can
	// connect as the pod. It is honoured only on the helpers profile's
	// unattended tier, whose pods the auth callout grants the decision-memory
	// curator's subjects while the curator is rendered; elsewhere it is
	// ignored. It is a convenience, not a boundary: a script runs as the
	// worker's user and can read the pod's bus token either way, and what the
	// pod's connection may do is the callout's grant. Unrelated to spec.bus,
	// the profile's topic grants.
	// +optional
	Bus bool `json:"bus,omitempty"`
}

// AgentProfilePersona is the persona artifact.
type AgentProfilePersona struct {
	// Image is the OCI reference of the persona artifact.
	// +kubebuilder:validation:MinLength=1
	// +required
	Image string `json:"image"`
}

// AgentProfileTool is one command-line tools image.
type AgentProfileTool struct {
	// Name is the tool's directory under /opt/tools: a DNS-1123 label unique
	// in the list, at most 24 characters so the staging init container's name
	// ("stage-tool-<name>") stays within the 35 GKE Autopilot allows.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=24
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]{0,22}[a-z0-9])?$`
	// +required
	Name string `json:"name"`

	// Image is the OCI reference of the tools image. Its payload is the image's
	// /files directory, mounted at /opt/tools/<name>; binaries go in
	// /files/bin.
	// +kubebuilder:validation:MinLength=1
	// +required
	Image string `json:"image"`

	// ImagePullPolicy is the pull policy for the image. Absent means
	// IfNotPresent.
	// +kubebuilder:validation:Enum=Always;IfNotPresent;Never
	// +optional
	ImagePullPolicy *corev1.PullPolicy `json:"imagePullPolicy,omitempty"`
}

// AgentProfileHarness is the worker image and its model routing.
type AgentProfileHarness struct {
	// Image is the worker image: a harness speaking the headless CLI contract,
	// wrapped by the bus adapter.
	// +kubebuilder:validation:MinLength=1
	// +required
	Image string `json:"image"`

	// Model is the model route, via LiteLLM.
	// +optional
	Model string `json:"model,omitempty"`

	// MaxTurns is the turn budget: how many model calls one task's turn may
	// make. On core-agent the call past it is refused and the task fails
	// with error_max_turns. Unset or 0 is the worker's default, 20.
	// +kubebuilder:validation:Minimum=0
	// +optional
	MaxTurns int32 `json:"maxTurns,omitempty"`

	// Type is the harness the worker image runs. Absent is core-agent, the
	// harness the worker image carries. The operator passes it to the worker
	// as A2A_HARNESS, which the worker adapter's harness selector reads to
	// pick its stream driver, argv and env, and persona adapter. It is passed
	// only when set. It is pod configuration only: it is not on the profile's
	// card, and no bus subject or permission depends on it. claude-code is
	// still accepted so an existing profile validates, but the worker image no
	// longer carries it, and the operator refuses such a profile with a
	// condition.
	// +kubebuilder:validation:Enum=core-agent;claude-code
	// +optional
	Type string `json:"type,omitempty"`
}

// AgentProfileHarnessClaudeCode is the AgentProfile harness type for Claude
// Code, which the worker image no longer carries.
const AgentProfileHarnessClaudeCode = "claude-code"

// AgentProfileHarnessCoreAgent is the AgentProfile harness type for
// core-agent, and what an absent type means.
const AgentProfileHarnessCoreAgent = "core-agent"

// AgentProfileBus holds the profile's blackboard grants, written without the
// a2a.topics. prefix.
type AgentProfileBus struct {
	// PublishTopics are the topics the profile's pods may write.
	// +kubebuilder:validation:MaxItems=32
	// +kubebuilder:validation:items:Pattern=`^(shared\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?|agent\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?)$`
	// +kubebuilder:validation:items:MaxLength=133
	// +listType=set
	// +optional
	PublishTopics []string `json:"publishTopics,omitempty"`

	// SubscribeTopics are the topics the profile's pods may read.
	// +kubebuilder:validation:MaxItems=32
	// +kubebuilder:validation:items:Pattern=`^(shared\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?|agent\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?)$`
	// +kubebuilder:validation:items:MaxLength=133
	// +listType=set
	// +optional
	SubscribeTopics []string `json:"subscribeTopics,omitempty"`
}

// AgentProfileIdentity names the ServiceAccount the profile's pods run as.
type AgentProfileIdentity struct {
	// ServiceAccountName is an existing ServiceAccount in the profile
	// namespace (<namespace>-profiles), and it serves the profile's one
	// allowed tier; absent, the operator creates a ServiceAccount per tier
	// with no RBAC bindings. The pods' token for it authenticates them to the
	// bus and the credential broker. It never authorizes a cluster call:
	// those go through the broker and kube-proxy on a per-task credential,
	// as the broker's shared identity, or, with the PlatformAgent's
	// spec.security.tierIdentity active, as the tier's own ServiceAccount on
	// the target cluster. RBAC bound to this ServiceAccount is therefore not
	// used for them.
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$`
	// +kubebuilder:validation:XValidation:rule="!self.startsWith('agentprofile-')",message="serviceAccountName may not name an operator-created AgentProfile ServiceAccount (agentprofile-*): that ServiceAccount belongs to another profile"
	// +optional
	ServiceAccountName string `json:"serviceAccountName,omitempty"`
}

// AgentProfileClusterRef identifies one GKE cluster.
type AgentProfileClusterRef struct {
	// +kubebuilder:validation:MinLength=1
	// +required
	ProjectID string `json:"projectId"`
	// +kubebuilder:validation:MinLength=1
	// +required
	Cluster string `json:"cluster"`
	// +kubebuilder:validation:MinLength=1
	// +required
	Location string `json:"location"`
}

// AgentProfileLifecycle bounds one task's Job.
type AgentProfileLifecycle struct {
	// ActiveDeadlineSeconds is the hard ceiling on one task's wall clock,
	// enforced by Kubernetes from Job spawn.
	// +kubebuilder:validation:Minimum=1
	// +required
	ActiveDeadlineSeconds int64 `json:"activeDeadlineSeconds"`

	// TTLSecondsAfterFinished is how long a finished Job lingers for
	// inspection before garbage collection.
	// +kubebuilder:validation:Minimum=0
	// +required
	TTLSecondsAfterFinished int32 `json:"ttlSecondsAfterFinished"`
}

// AgentProfileResources is the pod resource class: cpu and memory, both
// required, for requests and limits.
type AgentProfileResources struct {
	// +required
	Requests AgentProfileResourceList `json:"requests"`
	// +required
	Limits AgentProfileResourceList `json:"limits"`
}

// AgentProfileResourceList is a cpu and memory pair.
type AgentProfileResourceList struct {
	// +required
	CPU resource.Quantity `json:"cpu"`
	// +required
	Memory resource.Quantity `json:"memory"`
}

// AgentProfile condition types.
const (
	// AgentProfileConditionIdentityReady is True when the profile's
	// ServiceAccount and its bus identity are rendered.
	AgentProfileConditionIdentityReady = "IdentityReady"
	// AgentProfileConditionCardPublished is True when the profile's agent card
	// is on the directory.
	AgentProfileConditionCardPublished = "CardPublished"
	// AgentProfileConditionJobResourcesFit is False when the profile's
	// resource requests break GKE Autopilot's cpu-to-memory ratio: Autopilot
	// raises them on the profile's Jobs (its unattended tasks', and at any tier
	// its permit-carrying ones'), which then no longer equal their template,
	// so the Job admission policy refuses them there.
	AgentProfileConditionJobResourcesFit = "JobResourcesFit"
	// AgentProfileConditionTiersRendered is False when allowedTiers lists a
	// name with no tier (reason TierUnknown) or a second unattended-mode tier
	// beside the one the profile serves (TierModeConflict); those tiers
	// render nothing, and the rest render as usual (#3659).
	AgentProfileConditionTiersRendered = "TiersRendered"
)

// AgentProfileStatus defines the observed state of AgentProfile.
type AgentProfileStatus struct {
	// ObservedGeneration is the .metadata.generation the status was last
	// computed from.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`

	// AgentRef is the PlatformAgent this profile is bound to: the one in its
	// namespace.
	// +optional
	AgentRef string `json:"agentRef,omitempty"`

	// ServiceAccountName lists the ServiceAccounts the profile's pods run as,
	// in the profile namespace: one per rendered tier, comma-separated, or the
	// one named in spec.identity.
	// +optional
	ServiceAccountName string `json:"serviceAccountName,omitempty"`

	// RenderedTiers are the tiers the operator last rendered this profile's
	// identities, durables and pools for (#3659), kept through a pass whose
	// identities aren't ready. The operator reads it to tell an incumbent
	// unattended-mode tier from a newcomer. It is a hint, not authority: a tier here never creates
	// anything the spec and the Tier catalog don't, cleanup still acts only on
	// objects carrying this profile's labels, and when it is absent (a
	// restore that dropped status) the operator derives it once from the
	// profile's own objects.
	// +listType=set
	// +kubebuilder:validation:MaxItems=4
	// +kubebuilder:validation:items:MaxLength=10
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9]+$`
	// +optional
	RenderedTiers []string `json:"renderedTiers,omitempty"`

	// DurableTiers are the tiers whose PROFILE_SUBMITS durables the operator
	// last made or found, written only after a durable sync succeeds and
	// left as it was by any other pass (#6283). The operator reads it to
	// tell a durable that existed, which it re-creates only once it is
	// still missing a pass later, from one it never made, which it makes at
	// once. A hint like renderedTiers: absent, every durable counts as new.
	// It holds at most 32: the rendered tiers first, then the draining ones
	// by name. A draining tier left out counts as new, re-created on its
	// first miss as before #6283.
	// +listType=set
	// +kubebuilder:validation:MaxItems=32
	// +kubebuilder:validation:items:MaxLength=10
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9]+$`
	// +optional
	DurableTiers []string `json:"durableTiers,omitempty"`

	// Conditions represent the latest available observations of the profile.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:shortName=apr
// +kubebuilder:printcolumn:name="ServiceAccount",type=string,JSONPath=`.status.serviceAccountName`
// +kubebuilder:printcolumn:name="Identity",type=string,JSONPath=`.status.conditions[?(@.type=="IdentityReady")].status`
// +kubebuilder:printcolumn:name="Card",type=string,JSONPath=`.status.conditions[?(@.type=="CardPublished")].status`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
// The name is the addressee token in a2a.tasks.{profile}.… and a2a.agents.{profile},
// so it is a single subject token: a dot-free DNS-1123 label.
// +kubebuilder:validation:XValidation:rule="self.metadata.name.matches('^[a-z0-9]([-a-z0-9]*[a-z0-9])?$')",message="AgentProfile name must be a dot-free DNS-1123 label: it is the addressee token on the task and directory subjects (its length is bounded by the next rule, per tier)"
// `platform` is the Hermes bridge's addressee: a profile under that name would put a
// second executor on a2a.tasks.platform.*. The platform persona as a profile is not a goal.
// +kubebuilder:validation:XValidation:rule="self.metadata.name != 'platform'",message="AgentProfile name 'platform' is reserved: the Hermes bridge is the executor for that addressee"
// `session` is the A2A gateway's session route (spec.harness.tuning.defaultRoute
// on the PlatformAgent): set as the default addressee it opens a session pod,
// so a profile under that name would hold an addressee the gateway means
// something else by. The rule refuses a create only. A name is immutable, so
// oldSelf is present exactly on an update, and a profile created under the name
// before the rule existed keeps taking writes (status and finalizer removal
// included) rather than hanging on its next one.
// +kubebuilder:validation:XValidation:rule="oldSelf.hasValue() || self.metadata.name != 'session'",optionalOldSelf=true,message="AgentProfile name 'session' is reserved: it is the A2A gateway's session route"
// The name bound ratchets: it refuses a create, or an update that newly breaks
// it, but not an update to a profile that already broke it. A profile named
// under 0.19.0's flat 55 would otherwise be refused every write after the
// upgrade, its status and finalizer removal included, and hang Terminating.
// The operator still drops such a profile from the identity map. With tiers
// as data (#3659) the bound is per listed tier: the name plus the tier at most
// 54, so the map user profile-<name>-<tier> fits 63. allowedTiers' items are
// at most 10 characters and at most 4. The rule reads each of the four by
// index rather than iterating: all() or exists() over the list, through the
// optional oldSelf, is estimated far over the CEL cost budget even at 4.
// +kubebuilder:validation:XValidation:rule="(!has(self.spec.allowedTiers) ? self.metadata.name.size() <= 50 : (self.metadata.name.size() + self.spec.allowedTiers[0].size() <= 54 && (size(self.spec.allowedTiers) < 2 || self.metadata.name.size() + self.spec.allowedTiers[1].size() <= 54) && (size(self.spec.allowedTiers) < 3 || self.metadata.name.size() + self.spec.allowedTiers[2].size() <= 54) && (size(self.spec.allowedTiers) < 4 || self.metadata.name.size() + self.spec.allowedTiers[3].size() <= 54))) || (oldSelf.hasValue() && !(!has(oldSelf.value().spec.allowedTiers) ? oldSelf.value().metadata.name.size() <= 50 : (oldSelf.value().metadata.name.size() + oldSelf.value().spec.allowedTiers[0].size() <= 54 && (size(oldSelf.value().spec.allowedTiers) < 2 || oldSelf.value().metadata.name.size() + oldSelf.value().spec.allowedTiers[1].size() <= 54) && (size(oldSelf.value().spec.allowedTiers) < 3 || oldSelf.value().metadata.name.size() + oldSelf.value().spec.allowedTiers[2].size() <= 54) && (size(oldSelf.value().spec.allowedTiers) < 4 || oldSelf.value().metadata.name.size() + oldSelf.value().spec.allowedTiers[3].size() <= 54))))",optionalOldSelf=true,message="AgentProfile name is too long for its tiers: each tier's bus identity is profile-<name>-<tier>, which must fit one 63-character label, so the name plus its longest allowed tier is at most 54 characters (50 with read alone, 44 with a 10-character tier such as unattended)"
// The chart's helper profiles, helpers and helpers-cluster, take the
// unattended tier only with spec.scriptsOnly set: a scheduled run may hand
// them a script, never a prompt (a script child only while allowedTiers also
// lists read). scriptsOnly is no chart value on
// either, so the rule holds a hand-applied or hand-edited profile, and the
// chart itself against a regression. The rule ratchets like the name bound,
// so a helpers profile an earlier chart created with unattended and no
// scriptsOnly keeps taking writes (status and finalizer removal included)
// until the chart's next apply sets scriptsOnly on it. Like the name bound it
// reads allowedTiers' four items by index: membership over the list, through
// the optional oldSelf, is estimated far over the CEL cost budget.
// +kubebuilder:validation:XValidation:rule="((self.metadata.name != 'helpers' && self.metadata.name != 'helpers-cluster') || !has(self.spec.allowedTiers) || !(self.spec.allowedTiers[0] == 'unattended' || (size(self.spec.allowedTiers) >= 2 && self.spec.allowedTiers[1] == 'unattended') || (size(self.spec.allowedTiers) >= 3 && self.spec.allowedTiers[2] == 'unattended') || (size(self.spec.allowedTiers) >= 4 && self.spec.allowedTiers[3] == 'unattended')) || (has(self.spec.scriptsOnly) && self.spec.scriptsOnly)) || (oldSelf.hasValue() && !((oldSelf.value().metadata.name != 'helpers' && oldSelf.value().metadata.name != 'helpers-cluster') || !has(oldSelf.value().spec.allowedTiers) || !(oldSelf.value().spec.allowedTiers[0] == 'unattended' || (size(oldSelf.value().spec.allowedTiers) >= 2 && oldSelf.value().spec.allowedTiers[1] == 'unattended') || (size(oldSelf.value().spec.allowedTiers) >= 3 && oldSelf.value().spec.allowedTiers[2] == 'unattended') || (size(oldSelf.value().spec.allowedTiers) >= 4 && oldSelf.value().spec.allowedTiers[3] == 'unattended')) || (has(oldSelf.value().spec.scriptsOnly) && oldSelf.value().spec.scriptsOnly)))",optionalOldSelf=true,message="AgentProfile helpers or helpers-cluster may list the unattended tier only with spec.scriptsOnly set: a scheduled run may hand it a script, never a prompt"

// AgentProfile is the Schema for the agentprofiles API.
type AgentProfile struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	// +required
	Spec   AgentProfileSpec   `json:"spec"`
	Status AgentProfileStatus `json:"status,omitempty"`
}

// The tiers a profile may run at. Lowercase DNS labels, because each is also
// a token of the profile's submission subject.
const (
	AgentProfileTierRead       = "read"
	AgentProfileTierUnattended = "unattended"
)

// AllowedTierList reports the tiers the profile may run at, applying the
// default (read alone) when the field is absent.
func (p *AgentProfile) AllowedTierList() []string {
	if len(p.Spec.AllowedTiers) == 0 {
		return []string{AgentProfileTierRead}
	}
	return p.Spec.AllowedTiers
}

// QueueTimeout reports the effective queue deadline, applying the spec's
// default when the field is absent.
func (p *AgentProfile) QueueTimeout() int32 {
	if p.Spec.QueueTimeoutSeconds == 0 {
		return DefaultAgentProfileQueueTimeoutSeconds
	}
	return p.Spec.QueueTimeoutSeconds
}

// +kubebuilder:object:root=true

// AgentProfileList contains a list of AgentProfile.
type AgentProfileList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []AgentProfile `json:"items"`
}

func init() {
	SchemeBuilder.Register(&AgentProfile{}, &AgentProfileList{})
}
