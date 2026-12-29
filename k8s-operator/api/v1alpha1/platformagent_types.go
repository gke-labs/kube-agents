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

// PlatformAgentModeNext is the one value spec.mode takes. The field is
// deprecated: "today" named a stack no release renders any more, so the
// admission webhook rewrites it, and an absent field, to this value, and the
// operator patches a stored "today" to it. The CRD markers on Mode below
// spell the same value by hand, since a marker cannot name a constant.
const PlatformAgentModeNext = "next"

// The values spec.integration.teams.inbound.delivery takes. The CRD markers
// on Delivery below spell the same values by hand, since a marker cannot
// name a constant.
const (
	// TeamsInboundDeliveryHTTPS has Microsoft post each activity to the
	// address the admin publishes. An absent field reads as this value.
	TeamsInboundDeliveryHTTPS = "https"
	// TeamsInboundDeliverySocket has the receiver open connections outward
	// to Microsoft; no address is published.
	TeamsInboundDeliverySocket = "socket"
)

// PlatformAgentSpec defines the desired state of PlatformAgent
type PlatformAgentSpec struct {
	AgentSpec `json:",inline"`

	// Harness configures the core execution environment and framework-level settings.
	// +required
	Harness *HarnessSpec `json:"harness,omitempty"`

	// Integration configures platform-specific external connections.
	// +optional
	Integration *PlatformAgentIntegrationSpec `json:"integration,omitempty"`

	// Mode is deprecated and ignored: every install runs the A2A stack (the
	// NATS bus and the A2A gateway), which "next" once selected.
	// The field stays so a stored object that still carries "today" remains
	// valid; the admission webhook rewrites "today" to "next", the schema
	// defaults an absent field to "next", and the operator patches a stored
	// "today" to "next" on its first pass. A later release removes the field.
	// +kubebuilder:validation:Enum=today;next
	// +kubebuilder:default=next
	// +optional
	Mode *string `json:"mode,omitempty"`

	// Scope declares which GCP projects, beyond the one the agent runs in, the
	// Cluster Agent reconcile enumerates for GKE clusters, and which projects and
	// clusters it leaves unmanaged. Absent, the reconcile lists the management project
	// alone, keeps the last declaration's exclusions and retires nothing; an empty
	// projects list in a present block drops the projects an earlier block declared.
	// The management project is always in scope and cannot be excluded. The design is docs/designs/multi-project-scope.md;
	// this is its phases 1 to 3: explicit projects, folders and organisations, and the
	// sharedVpcHosts and metricsScopes selectors, which resolve to explicit projects.
	// +optional
	Scope *ScopeSpec `json:"scope,omitempty"`

	// Hold pauses the agents' access to clusters' Kubernetes APIs without taking
	// them out of scope: an operator's lever for an incident, set with kubectl
	// patch and lifted by removing it. The credential broker and kube-proxy
	// refuse a held cluster's API to every caller, on the routes
	// spec.scope.exclude.clusters is refused on, and the refusal names the hold
	// and its reason so the agent reports it and stops rather than working
	// around it. A Cluster Agent task that targets a held cluster is refused for
	// every command, metadata reads included; the Platform Agent's own reads of
	// the GKE control plane for it (the project's cluster list, a describe) stay
	// allowed. Unlike an exclusion, a held cluster keeps its Cluster Agent
	// profile and its place in fleet answers and audits, and nothing restarts:
	// the operator renders the hold into the <name>-hold ConfigMap, which no
	// pod-template hash covers, the kubelet syncs the mounted file (usually
	// within a minute or two), and the credential broker, kube-proxy, and event
	// watcher re-read it on the next request or poll. Like an exclusion it is checked when a request starts: a watch, a
	// followed log, or an exec, attach, port-forward or proxy stream opened before the
	// hold reached them keeps running until it ends. The installer does not
	// carry it: an upgrade keeps the live value.
	// +optional
	Hold *HoldSpec `json:"hold,omitempty"`

	// Storage sizes the agent's /opt/data volume and the shell sandbox's data
	// volume.
	// +optional
	Storage *PlatformAgentStorageSpec `json:"storage,omitempty"`

	// Tiers says which tier each person's profile tasks run at.
	// +optional
	Tiers *PlatformAgentTiersSpec `json:"tiers,omitempty"`

	// Schedules suspends built-in schedules: the built-in AgentSchedules the
	// operator renders, and the scheduled jobs the agent image ships in the
	// Platform Agent's cron roster.
	// +optional
	Schedules *PlatformAgentSchedulesSpec `json:"schedules,omitempty"`

	// ProjectPlanner names the AgentProfile that reads the install's project
	// repositories (role project).
	// +optional
	ProjectPlanner *ProjectPlannerSpec `json:"projectPlanner,omitempty"`

	// PlatformPersona puts the interim platform persona profile on the reader
	// list of the audit-report store.
	// +optional
	PlatformPersona *PlatformPersonaSpec `json:"platformPersona,omitempty"`
}

// PlatformPersonaSpec names the install's interim platform persona profile.
// The operator adds the name to the credential broker's reader list of the
// audit-report store. With no name, the list is the one every install renders.
type PlatformPersonaSpec struct {
	// Profile is the AgentProfile's name. The only name it takes is
	// platform-persona. Empty means no entry.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^$|^platform-persona$`
	// +optional
	Profile string `json:"profile,omitempty"`
}

// ProjectPlannerSpec names the install's project planner profile. The operator
// renders the name into the credential broker. Only a
// profile task whose verified credential names this profile, compared exactly,
// reads a project repository; with no name, nobody does, the curator included.
type ProjectPlannerSpec struct {
	// Profile is the AgentProfile's name. Empty means no planner.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^$|^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	// +optional
	Profile string `json:"profile,omitempty"`
}

// PlatformAgentSchedulesSpec suspends built-in schedules: the operator's
// built-in AgentSchedules, and the jobs the agent image ships in the Platform
// Agent's cron roster. A built-in AgentSchedule's spec is the operator's to
// write, and the admission policy freezes it except spec.suspend, so this is
// the one supported way to change a built-in without a release. It also
// names the chat channel a built-in AgentSchedule's reports post to
// (destinations), and the write families a built-in AgentSchedule's
// unattended runs ask for (unattendedWrites).
type PlatformAgentSchedulesSpec struct {
	// SuspendAll suspends every built-in schedule that no entry in
	// overrides names: the built-in AgentSchedules, and the scheduled jobs
	// the agent image still ships in the Platform Agent's cron roster, which
	// take the change when the agent pod restarts. An entry in overrides
	// wins, so suspend: false there turns one schedule back on. A
	// run-now-only built-in is not affected.
	// +optional
	SuspendAll bool `json:"suspendAll,omitempty"`

	// HermesCron turns the agent image's Hermes cron off job by job (#5625):
	// Enabled (the default; absent reads as Enabled) or Disabled. With
	// Disabled in effect, every
	// Hermes cron job that a live built-in AgentSchedule replaces yields to it;
	// every other job, a person's own included, keeps running on Hermes cron.
	// Disabled is refused until this release replaces the roster and this
	// install runs the replacements; the HermesCron condition says what is
	// missing. Once in effect it stays in effect. Enabled returns every job to
	// Hermes cron, with its history intact.
	// +kubebuilder:validation:Enum=Enabled;Disabled
	// +optional
	HermesCron string `json:"hermesCron,omitempty"`

	// Overrides sets spec.suspend on built-in schedules, keyed on the
	// schedule's rendered name: a canary (<name>-canary) and its live row
	// are separate entries, so a suspend never carries from one phase to the
	// other. A scheduled job in the Platform Agent's cron roster takes an
	// entry under its job id, applied when the agent pod restarts; suspend:
	// false does not start a job the image ships disabled. An entry naming no
	// built-in and no such job is ignored, and is reported on the
	// PlatformAgent's BuiltinSchedules condition, whether or not the
	// operator runs AgentSchedules. A run-now-only
	// built-in, such as onboarding, takes only suspend: true, which stops
	// the operator from starting its run; suspend: false is refused and
	// reported, since it would put the schedule on its nominal cron.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=64
	// +optional
	Overrides []AgentScheduleOverride `json:"overrides,omitempty"`

	// Destinations sends a built-in AgentSchedule's reports to a chat channel
	// other than the home channel, keyed on the schedule's rendered name. It
	// is independent of overrides: an entry neither suspends nor resumes a
	// schedule, and a name may be in both lists. Only a built-in AgentSchedule
	// that posts to chat takes one. An entry that names no built-in, a job id
	// in the Platform Agent's cron roster, a canary or another schedule that
	// delivers locally, or a chat platform the A2A gateway does not serve on
	// this install is not honoured, and is reported on the PlatformAgent's
	// BuiltinSchedules condition; that schedule's reports keep going to the
	// home channel. The gateway's bot must be a member of the channel. A
	// channel the platform refuses fails the post, and the report is not
	// posted to the home channel in its place.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=64
	// +optional
	Destinations []AgentScheduleDestination `json:"destinations,omitempty"`

	// UnattendedWrites opts a built-in AgentSchedule into write families for
	// its unattended runs, keyed on the schedule's rendered name. It is
	// independent of overrides and destinations: an entry neither suspends
	// nor resumes a schedule, and a name may be in each list. An entry gives
	// no permit in this release: the operator cuts each entry to the
	// families its built-in takes, and no built-in takes one yet, so it
	// copies nothing to a schedule's spec.writes. An entry that names no
	// built-in, a job id in the Platform Agent's cron roster or a canary, or
	// a family its built-in does not take, is reported on the
	// PlatformAgent's BuiltinSchedules condition. The operator uses an entry
	// only when it saw the entry arrive while the admission policy that holds
	// setBy (kube-agents-unattended-writes) and its binding were in the
	// cluster with the spec that the operator ships. It keeps a record of
	// each entry in status.unattendedWrites. An entry whose mark there is
	// unchecked is named on the BuiltinSchedules condition, and stays unused
	// until it is removed and set again.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=64
	// +optional
	UnattendedWrites []AgentScheduleUnattendedWrite `json:"unattendedWrites,omitempty"`
}

// AgentScheduleWriteFamily is a family of writes an unattended run may ask
// for.
// +kubebuilder:validation:Enum=proposal
type AgentScheduleWriteFamily string

// AgentScheduleWriteFamilyProposal is the proposal family: the writes that
// publish a change for a person to review.
const AgentScheduleWriteFamilyProposal AgentScheduleWriteFamily = "proposal"

// AgentScheduleUnattendedWrite opts one built-in AgentSchedule into write
// families for its unattended runs.
type AgentScheduleUnattendedWrite struct {
	// Name is the built-in AgentSchedule's rendered name.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	Name string `json:"name"`
	// Families are the write families the schedule's unattended runs ask
	// for. Empty opts into nothing.
	// +kubebuilder:validation:MaxItems=4
	// +listType=set
	// +optional
	Families []AgentScheduleWriteFamily `json:"families,omitempty"`
	// SetBy is the account that sets this entry: the user name the API
	// server authenticates for the write. The admission policy
	// kube-agents-unattended-writes refuses a write that adds or changes an
	// entry whose setBy is not the requester's user name, so write the
	// account that applies the change (with Helm, the account that runs
	// Helm). The account is checked only for a write that comes while that
	// policy is in the cluster.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=512
	SetBy string `json:"setBy"`

	// The rule of Repositories reads the old value. With no old-value part,
	// the API server of Kubernetes 1.32 and earlier refuses the status write
	// of an object that holds a list stored with a repeat before the rule.
	// Keep that part while the chart permits a version below 1.33.

	// Repositories are the repositories the schedule's unattended runs
	// reach. An entry with no list reaches no repository, and the list gives
	// no permit in this release. The list is one value: a change of an item
	// or of the order of the items is a change of the entry, which the
	// admission policy holds to the account in setBy. A repository is in
	// the list one time: a second item with the same forge, the same host
	// and the same path is refused. The rule applies to a new list and to
	// each change of a list; a list that an update leaves as it is stored
	// passes. The items are compared as written, so the rule finds no
	// repeat where two items differ only in the case of a letter of the
	// path, in a .git at the end of the path, or in the spelling of a host
	// (github.com and www.github.com).
	// +listType=atomic
	// +kubebuilder:validation:MaxItems=32
	// +kubebuilder:validation:XValidation:rule="(oldSelf.hasValue() && oldSelf.value() == self) || self.all(r, self.exists_one(s, s == r))",optionalOldSelf=true,message="a repository is in the list one time"
	// +optional
	Repositories []AgentScheduleUnattendedRepository `json:"repositories,omitempty"`
}

// AgentScheduleUnattendedRepository names one repository that the unattended
// runs of an entry's schedule reach: its forge, its host and its path.
type AgentScheduleUnattendedRepository struct {
	// Forge is the name of a forge that the PlatformAgent declares: the name
	// of an entry of spec.integration.forges, or github where
	// spec.integration.github declares the forge.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`
	Forge string `json:"forge"`
	// Host is the hostname of that forge, in lower case only, written out also
	// where the forge leaves its host to the provider's default.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$`
	Host string `json:"host"`
	// Path is the repository's path on that host: two or more segments with
	// a slash between them, such as an organisation and a name. Not a URL,
	// and no segment of dots only.
	// +kubebuilder:validation:MinLength=3
	// +kubebuilder:validation:MaxLength=512
	// +kubebuilder:validation:Pattern=`^\.*[A-Za-z0-9_-][A-Za-z0-9_.-]*(/\.*[A-Za-z0-9_-][A-Za-z0-9_.-]*)+$`
	Path string `json:"path"`
}

// UnattendedWriteMark says whether the operator uses an entry of
// spec.schedules.unattendedWrites.
// +kubebuilder:validation:Enum=checked;unchecked
type UnattendedWriteMark string

const (
	// UnattendedWriteMarkChecked: the operator saw the entry arrive while the
	// admission policy kube-agents-unattended-writes and its binding were in
	// force. The operator uses the entry.
	UnattendedWriteMarkChecked UnattendedWriteMark = "checked"
	// UnattendedWriteMarkUnchecked: the operator did not see the entry arrive
	// while the policy and its binding were in force. The operator does not
	// use the entry. The mark stays until the entry is removed.
	UnattendedWriteMarkUnchecked UnattendedWriteMark = "unchecked"
)

// UnattendedWritesStatus is the operator's record of
// spec.schedules.unattendedWrites. Only the operator writes it.
type UnattendedWritesStatus struct {
	// Policy is the version of the ValidatingAdmissionPolicy
	// kube-agents-unattended-writes that the operator read at the pass that
	// wrote this record. It is empty when the policy or its binding was not
	// in force at that pass, and when the list had more entries than this
	// record holds.
	// +optional
	Policy *UnattendedWritesObjectVersion `json:"policy,omitempty"`
	// Binding is the version of the ValidatingAdmissionPolicyBinding
	// kube-agents-unattended-writes, as policy is for the policy.
	// +optional
	Binding *UnattendedWritesObjectVersion `json:"binding,omitempty"`
	// Settled is true when the operator read the policy and its binding in
	// the versions of this record for at least one minute. The operator gives
	// the mark checked to a new entry only when the stored record is settled.
	// +optional
	Settled bool `json:"settled,omitempty"`
	// Entries has one item for each entry of spec.schedules.unattendedWrites
	// at that pass, also for an entry that the operator does not use. It
	// holds at most the first 64 entries of the list.
	// +listType=atomic
	// +kubebuilder:validation:MaxItems=64
	// +optional
	Entries []UnattendedWriteEntryStatus `json:"entries,omitempty"`
}

// UnattendedWritesObjectVersion names one version of an object: two reads
// with the same uid and the same generation read the same spec.
type UnattendedWritesObjectVersion struct {
	// UID is the object's metadata.uid.
	// +kubebuilder:validation:MaxLength=128
	UID string `json:"uid"`
	// Generation is the object's metadata.generation.
	Generation int64 `json:"generation"`
}

// UnattendedWriteEntryStatus is the operator's record of one entry of
// spec.schedules.unattendedWrites.
type UnattendedWriteEntryStatus struct {
	// Digest is the SHA-256 of the whole entry, in hex, with its families as
	// a set. An entry whose name, setBy, set of families or list of
	// repositories changes has another digest, and is a new entry for the
	// record.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=128
	Digest string `json:"digest"`
	// Mark is checked for an entry that the operator saw arrive while the
	// policy and its binding were in force, and unchecked for each other
	// entry. The operator uses only a checked entry. To use an unchecked
	// entry, remove it, wait until the BuiltinSchedules condition does not
	// name it and settled is true, and set it again.
	Mark UnattendedWriteMark `json:"mark"`
}

// AgentScheduleDestination is the chat channel one built-in AgentSchedule's
// reports post to: one channel per chat platform, at least one set. With
// more than one set, a report posts once, on the first of them the A2A
// gateway serves.
// +kubebuilder:validation:XValidation:rule="has(self.slack) || has(self.googleChat) || has(self.teams)",message="a destination sets at least one of slack, googleChat and teams"
type AgentScheduleDestination struct {
	// Name is the built-in AgentSchedule's rendered name.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	Name string `json:"name"`
	// Slack is a Slack channel id: a public channel's (C...) or a private
	// channel's (G...). Not a channel name, and not a direct message.
	// +kubebuilder:validation:Pattern=`^[CG][A-Z0-9]{2,}$`
	// +kubebuilder:validation:MaxLength=32
	// +optional
	Slack string `json:"slack,omitempty"`
	// GoogleChat is a Google Chat space name: spaces/<id>.
	// +kubebuilder:validation:Pattern=`^spaces/[^/\s]+$`
	// +kubebuilder:validation:MaxLength=64
	// +optional
	GoogleChat string `json:"googleChat,omitempty"`
	// Teams is a Microsoft Teams conversation id (19:... or a:...), with no
	// thread suffix (;messageid=).
	// +kubebuilder:validation:Pattern=`^(19:|a:)[^\s/?#%\\]+$`
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:XValidation:rule="!self.lowerAscii().contains(';messageid=')",message="a Teams destination is a channel, group or personal chat id, with no thread suffix (;messageid=)"
	// +optional
	Teams string `json:"teams,omitempty"`
}

// AgentScheduleOverride suspends, or turns back on, one built-in schedule.
type AgentScheduleOverride struct {
	// Name is the built-in AgentSchedule's rendered name, or a job id in the
	// Platform Agent's cron roster.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	Name string `json:"name"`
	// Suspend is the value the operator writes to the schedule's
	// spec.suspend. For a roster job, true holds the job off.
	Suspend bool `json:"suspend"`
}

// PlatformAgentTiersSpec maps people to tiers (#3659).
type PlatformAgentTiersSpec struct {
	// Membership lists the people whose profile tasks run at a tier other
	// than read. Anyone not listed runs at read. On the console, an entry
	// names a person by the subject of the login token the gateway verifies
	// (spec.integration.console.identityToken), under that setting's
	// issuer; a console turn without a verified token shares one principal
	// and runs at read whatever this says. A
	// thread whose authors are at different tiers can't start a profile task,
	// and a steer from an author at another tier than the running task's is
	// refused. A member whose tier no Tier defines is refused profile tasks
	// until one does; they don't fall back to read. The tier must be
	// interactive: the admission webhook refuses an unattended-mode Tier.
	// +listType=map
	// +listMapKey=backend
	// +listMapKey=user
	// At most 200 entries, so the list fits the one environment variable the
	// gateway reads it from (TestTheLargestMembershipFitsOneEnvString).
	// +kubebuilder:validation:MaxItems=200
	// +optional
	Membership []TierMember `json:"membership,omitempty"`
}

// TierMember maps one person on one chat backend to a tier.
type TierMember struct {
	// Backend is the surface the person writes from: one whose requester is
	// one verified person. The a2a door's eval class isn't one: its callers
	// name themselves under a shared token; its Google and Entra sign-in
	// classes are. The console is one only for a turn whose login token the
	// gateway verified.
	// +kubebuilder:validation:Enum=gchat;slack;teams;discord;a2a-google;a2a-entra;console
	// +required
	Backend string `json:"backend"`

	// User is the person's id on that backend: their email on Google Chat
	// (compared without case) and on a2a-google (as their Google token
	// carries it), their Entra object id on a2a-entra (as their Entra token
	// carries it) and on Microsoft Teams (compared without case), their user
	// id on Slack or Discord, and on the console the login token's subject
	// (sub) under the console setting's issuer: the same subject from another
	// issuer is someone else. A console entry is rendered only while that
	// setting is set, and changing its issuer re-points every console entry
	// at the new issuer's subjects. A Teams entry covers Teams chat only: a
	// person who also calls the a2a door needs an a2a-entra entry too. It
	// matches the id the Teams turn is attributed to: the Entra object id,
	// unless the Teams allowlist names the person by Bot Framework user id.
	// List the object id.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=128
	// +kubebuilder:validation:Pattern=`^[^,=\s\v\x85\p{Z}]+$`
	// +required
	User string `json:"user"`

	// Tier is the name of an interactive-mode Tier.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	// +required
	Tier string `json:"tier"`
}

// HoldSpec names the clusters whose Kubernetes API the agents must not reach
// until an operator lifts the hold.
type HoldSpec struct {
	// All holds every cluster, the one the harness runs in included.
	// +optional
	All bool `json:"all,omitempty"`

	// Clusters holds single clusters by the full triple, matched as
	// spec.scope.exclude.clusters entries are.
	// +kubebuilder:validation:MaxItems=100
	// +listType=map
	// +listMapKey=projectId
	// +listMapKey=location
	// +listMapKey=clusterName
	// +optional
	Clusters []ScopeClusterRef `json:"clusters,omitempty"`

	// Reason is shown in every refusal, so the agent can tell its user why
	// the cluster is paused (an incident link, a change window).
	// +kubebuilder:validation:MaxLength=256
	// +optional
	Reason string `json:"reason,omitempty"`
}

// PlatformAgentStorageSpec sizes the agent's persistent data volumes.
type PlatformAgentStorageSpec struct {
	// Size is the request of the <name>-data claim and of the shell sandbox's
	// data claim. The operator requests the same base size for both and grows
	// the sandbox's claim first, so the sandbox mirror fits;
	// expectedClusterProfiles can raise the agent's claim alone. A StorageClass or a
	// quota that refuses the growth of one claim can leave the two claims at
	// different sizes. Absent, the operator default applies (50Gi). Raising it
	// expands both existing claims online where the StorageClass sets
	// allowVolumeExpansion; where it does not, the claims keep their size and
	// the DataVolumeNotExpanded condition says so. The admission webhook refuses
	// a lower value and a value of zero or less, because a claim cannot shrink.
	// Removing the field never shrinks a claim.
	// +optional
	Size *resource.Quantity `json:"size,omitempty"`

	// ExpectedClusterProfiles is how many Cluster Agent profiles the install is
	// expected to hold, one per cluster in scope. It sizes the agent's own
	// <name>-data claim to at least a base for the Platform Agent's stores plus
	// a per-profile budget for each, 8Gi plus 400Mi per profile rounded up to
	// whole GiB, measured at the default 90-day session retention. The claim
	// takes the larger of that and Size, or the operator
	// default when Size is absent, so this only ever raises it. Raising it
	// expands the existing claim online where the StorageClass allows. The
	// shell sandbox's claim holds no session stores and keeps Size or the
	// default. The formula passes the 50Gi default above 107 profiles.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=20000
	// +optional
	ExpectedClusterProfiles *int32 `json:"expectedClusterProfiles,omitempty"`
}

// ScopeSpec is the opt-in set of projects, folders and organisations, plus the Shared
// VPC host and Metrics Scope selectors that resolve to projects, the Cluster Agent
// reconcile manages.
type ScopeSpec struct {
	// Projects lists GCP project IDs whose GKE clusters get Cluster Agent
	// profiles, in addition to the management project. The agent's service
	// account needs the read roles in each: the install's Terraform binds them
	// from the same scope input that renders this block, and a CR edited by
	// hand needs the same grants made by hand; a project it cannot list is
	// reported with the reason (denied, api-disabled, unreachable) and its
	// existing profiles are kept.
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:items:Pattern=`^[a-z][a-z0-9-]{4,28}[a-z0-9]$`
	// +listType=set
	// +optional
	Projects []string `json:"projects,omitempty"`

	// Folders lists GCP folder IDs (numeric) whose every project, at any depth,
	// contributes its GKE clusters, resolved through Cloud Asset Inventory on each
	// run. The agent's service account needs roles/cloudasset.viewer and the read
	// roles on the folder: the install's Terraform binds them from the same scope
	// input that renders this block, and a CR edited by hand needs the same grants
	// made by hand; a folder it cannot read freezes its previous members and is
	// reported with the reason.
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:items:Pattern=`^[0-9]{1,20}$`
	// +listType=set
	// +optional
	Folders []string `json:"folders,omitempty"`

	// Organizations lists GCP organisation IDs (numeric), resolved the way Folders
	// are.
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:items:Pattern=`^[0-9]{1,20}$`
	// +listType=set
	// +optional
	Organizations []string `json:"organizations,omitempty"`

	// SharedVpcHosts lists Shared VPC host project IDs; every service project
	// attached to the host contributes its GKE clusters, resolved on each run from
	// the Compute API (gcloud compute shared-vpc list-associated-resources). The
	// host project itself is not included: name it in projects if its clusters are
	// wanted. A project that is not a Shared VPC host resolves to no members: the
	// API answers HTTP 400 for it, which the reconcile reads as an empty membership
	// rather than a failed lookup, so a misdeclared host cannot hold the scope prune.
	// Nothing is inherited through a Shared VPC, so the agent's service account
	// needs the read roles in each resolved project, and compute.projects.get in
	// the host project (roles/compute.viewer carries it): the install's Terraform
	// resolves the host at plan time and binds both (the design's §10 step 3),
	// so a service project attached after the last apply reads denied until the
	// next one; a CR edited by hand needs the grants made by hand. A lookup that
	// fails freezes
	// the selector's previous members and holds the scope prune, and is reported
	// in the snapshot's containers array under sharedVpcHosts/<host>.
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:items:Pattern=`^[a-z][a-z0-9-]{4,28}[a-z0-9]$`
	// +listType=set
	// +optional
	SharedVpcHosts []string `json:"sharedVpcHosts,omitempty"`

	// MetricsScopes lists Cloud Monitoring Metrics Scope scoping-project IDs; every
	// monitored project of the scope contributes its GKE clusters, resolved on each
	// run from the Monitoring API (gcloud beta monitoring metrics-scopes describe).
	// The API names monitored projects by number, so each is mapped to its ID with
	// gcloud projects describe, and a monitored project the agent cannot read is
	// reported by number under the naming call's outcome (denied for a 403).
	// Nothing is inherited through a Metrics Scope, so the agent's service account
	// needs the read roles in each resolved project: the install's Terraform
	// resolves the scope at plan time and binds them (the design's §10 step 3),
	// so a project linked after the last apply reads denied until the next one;
	// a CR edited by hand needs the grants made by hand. The lookup itself needs
	// to read the scope in the scoping project:
	// roles/monitoring.metricsScopesViewer (resourcemanager.projects.get and
	// resourcemanager.projects.list) is the narrowest role that grants it, and the
	// read roles the scope binds carry both between them. The Monitoring API has to
	// be enabled in the scoping project. A lookup that fails freezes the selector's
	// previous members and holds the scope prune, and is reported in the
	// snapshot's containers array under metricsScopes/<scope>.
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:items:Pattern=`^[a-z][a-z0-9-]{4,28}[a-z0-9]$`
	// +listType=set
	// +optional
	MetricsScopes []string `json:"metricsScopes,omitempty"`

	// MaxProjects caps the resolved set the reconcile lists on each run, the
	// management project included: explicit projects, selector members and
	// container members fill it in a fixed order, and a project past it reads
	// over-cap (profiles kept, nothing created). The reconcile sizes its listing
	// workers and budget from it, and the bootstrap gate its ceiling, so an estate
	// of a few hundred projects declares the number it has rather than reading half
	// of itself over-cap. The MaxItems=100 cap on each declared list is unchanged: a
	// hand-written list past a hundred entries is the shape folders exist for. The
	// install's Terraform refuses a plan whose explicit projects and selector
	// members exceed it (while a selector is declared or the cap is below its
	// default), and renders the same value here from its scope input.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=5000
	// +kubebuilder:default=100
	// +optional
	MaxProjects *int32 `json:"maxProjects,omitempty"`

	// Exclude subtracts projects and clusters after every selector has
	// contributed.
	// +optional
	Exclude *ScopeExcludeSpec `json:"exclude,omitempty"`
}

// ScopeExcludeSpec names what the scope must never manage or read.
type ScopeExcludeSpec struct {
	// Projects are project IDs or shell-style globs (`*-sandbox`) matched against
	// each resolved project ID. A match on the management project is ignored and
	// recorded in the scope snapshot, never applied.
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9*?\[\]!-]{1,63}$`
	// +listType=set
	// +optional
	Projects []string `json:"projects,omitempty"`

	// Clusters names single clusters by the full triple, because cluster names
	// are unique only within a project and location. This replaces the
	// RECONCILE_EXCLUDE environment variable, which matched bare names across
	// every project.
	// An excluded cluster gets no Cluster Agent, and fleet answers, the
	// onboarding sweep and the fleet-audit collectors that list clusters leave
	// it out. The credential broker and kube-proxy refuse every route to its
	// Kubernetes API, for every caller, the agents' own commands included: a
	// kubeconfig, get-credentials, kube-proxy, the watchers' relay and the gke
	// MCP server's in-cluster tools. Spell entries by project ID: one spelled
	// by project number refuses its location and name in any project. A GCP
	// metadata read that names it is refused too (a cluster describe, a
	// node-pool read, the gke MCP server's get_cluster, get_node_pool,
	// list_node_pools and run_preflight_check), and a logging read leaves out its entries. Its nodes'
	// own entries (serial console logs, audit entries about the node) carry no
	// cluster name and are matched by the node's instance name, which starts
	// with the cluster's name, or its first 16 characters when longer: the
	// nodes of a cluster whose name starts with the excluded name and a hyphen,
	// or with those 16 characters, are left out too. An entry that names a node
	// by instance id alone stays in. A read of its node's serial port is
	// refused, and so is a describe of its node, the node's boot disk or its
	// node pool's instance group, all matched by that name; a describe by
	// numeric id runs, and one whose name the broker can't read, or naming
	// more than one resource, is refused.
	// A session's
	// or profile task's gcloud container clusters list and operations list
	// leave it out as well (by name, so a same-named cluster elsewhere too),
	// its compute instances, disks, managed instance groups, snapshots and
	// sole-tenant nodes listings leave out its nodes, matched by node name,
	// and its asset search leaves it out. The other Compute reads stay
	// unfiltered; the security page names them.
	// Every other caller's project-wide reads stay allowed (the project's
	// cluster list, for one), and these still cover it through them only:
	// the daily upgrade-readiness watch's version table (its in-cluster
	// readiness rules skip the cluster), the networking audit's subnet usage,
	// the GCE audit's instance listing, and the gke MCP server's list_clusters.
	// The broker enforces it, not IAM: the agent's roles still reach the
	// cluster, so the service account itself is not fenced off.
	// +kubebuilder:validation:MaxItems=100
	// +listType=map
	// +listMapKey=projectId
	// +listMapKey=location
	// +listMapKey=clusterName
	// +optional
	Clusters []ScopeClusterRef `json:"clusters,omitempty"`
}

// ScopeClusterRef identifies one GKE cluster.
type ScopeClusterRef struct {
	// ProjectID is the project the cluster lives in.
	// +kubebuilder:validation:Pattern=`^[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=63
	ProjectID string `json:"projectId"`

	// Location is the cluster's region or zone.
	// +kubebuilder:validation:Pattern=`^[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=63
	Location string `json:"location"`

	// ClusterName is the GKE cluster's name.
	// +kubebuilder:validation:Pattern=`^[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=63
	ClusterName string `json:"clusterName"`
}

// PlatformAgentIntegrationSpec extends common IntegrationSpec with platform-specific connections.
//
// The rules below are the schema half of the forge declaration's checks: the
// two spellings are exclusive, and a repository names a declared forge. The
// webhook refuses the same CRs, but the chart ships it off and its default
// failurePolicy is Ignore, and a CR the schema admitted would reach the
// reconciler, which seeds only the entries it accepts and reports the rest as
// Degraded long after the apply that introduced them succeeded.
// +kubebuilder:validation:XValidation:rule="!(has(self.github) && (has(self.forges) || has(self.repositories)))",message="set integration.forges and integration.repositories, or integration.github, not both; integration.github is a deprecated alias for one forge with provider github"
// +kubebuilder:validation:XValidation:rule="!has(self.repositories) || self.repositories.all(r, has(self.forges) && self.forges.exists(f, f.name == r.forge))",message="every integration.repositories entry must name a forge declared in integration.forges"
type PlatformAgentIntegrationSpec struct {
	IntegrationSpec `json:",inline"`

	// GoogleChat configures the Google Chat integration.
	// +optional
	GoogleChat *GoogleChatSpec `json:"googleChat,omitempty"`

	// Slack configures the Slack integration.
	// +optional
	Slack *SlackSpec `json:"slack,omitempty"`

	// Teams configures the Microsoft Teams integration.
	// +optional
	Teams *TeamsSpec `json:"teams,omitempty"`

	// BillingExport lets the credential broker run its catalogue of read-only
	// cost queries against the install's Cloud Billing export.
	// +optional
	BillingExport *BillingExportSpec `json:"billingExport,omitempty"`

	// MCPServers turns on external MCP servers behind the credential broker.
	// An item in the list is the switch for one server that the broker's code
	// names: it gives the site and the Secret key with the credential. Empty,
	// the default, turns on none. An item turns a server on only on a broker
	// image that serves the server it names.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=8
	// +optional
	MCPServers []ExternalMCPServerSpec `json:"mcpServers,omitempty"`

	// Console configures the gateway's side of the web console (#9208).
	// +optional
	Console *ConsoleIntegrationSpec `json:"console,omitempty"`
}

// ConsoleIntegrationSpec is the gateway's side of the web console.
type ConsoleIntegrationSpec struct {
	// IdentityToken is how the A2A gateway checks the ingress gateway's
	// signed login token, which the web console forwards with a console turn
	// and a read of a person's conversations: the web console's own setting
	// (webConsole.gateway.identityToken) less its header. Set, the gateway
	// serves the console read route and attributes a verified console turn
	// to its person; unset, it does neither and the console reads no
	// conversations.
	// +optional
	IdentityToken *ConsoleIdentityTokenSpec `json:"identityToken,omitempty"`

	// WebConsoleBus, set, admits the chart's web console pod to the A2A bus
	// (#9346): the bus NetworkPolicy gains one ingress peer on the client
	// port, the pod labelled app.kubernetes.io/name=web-console and
	// app.kubernetes.io/instance=instance, in this namespace. What it may do
	// there is its bus identity's grants alone. The chart sets it while a
	// web console feature that uses the bus is on
	// (webConsole.gatewayTurns); unset, the NetworkPolicy is as before.
	// +optional
	WebConsoleBus *WebConsoleBusSpec `json:"webConsoleBus,omitempty"`
}

// WebConsoleBusSpec names the web console pod the bus admits.
type WebConsoleBusSpec struct {
	// Instance is the web console pod's app.kubernetes.io/instance label:
	// the Helm release it belongs to.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	Instance string `json:"instance"`
}

// ConsoleIdentityTokenSpec is the login token check the gateway applies.
// +kubebuilder:validation:XValidation:rule="has(self.jwksUri) != has(self.jwks)",message="set exactly one of jwksUri and jwks"
type ConsoleIdentityTokenSpec struct {
	// Issuer is the token's iss, an https address.
	// +kubebuilder:validation:Pattern=`^https://[^\s/@]+(/\S*)?$`
	// +kubebuilder:validation:MaxLength=512
	Issuer string `json:"issuer"`

	// Audiences are the aud values the gateway accepts. Prefer an audience
	// minted for the gateway alone, where the issuer can mint one, so a
	// token the console reads can't be replayed to the gateway.
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=16
	// +kubebuilder:validation:items:MinLength=1
	// +kubebuilder:validation:items:MaxLength=512
	Audiences []string `json:"audiences"`

	// JWKSURI is where the issuer publishes its keys. It must be reachable
	// from the gateway's egress policy: a public https address, or one in
	// the custom egress CIDRs. Otherwise write the keys in with jwks.
	// +kubebuilder:validation:Pattern=`^https://[^\s/@]+(/\S*)?$`
	// +kubebuilder:validation:MaxLength=512
	// +optional
	JWKSURI string `json:"jwksUri,omitempty"`

	// JWKS is the issuer's key set document, as JSON text.
	// +kubebuilder:validation:MaxLength=65536
	// +optional
	JWKS string `json:"jwks,omitempty"`

	// RequiredClaims names claims the token must carry, each equal to one
	// of the listed values: what marks the install's own people where the
	// issuer is a general login system.
	// +kubebuilder:validation:MaxItems=16
	// +listType=map
	// +listMapKey=name
	// +optional
	RequiredClaims []ConsoleRequiredClaim `json:"requiredClaims,omitempty"`

	// MaxLifetimeSeconds refuses a token its issuer gave a longer life,
	// since the console can replay a person's token to the gateway until it
	// expires. Unset is an hour.
	// +kubebuilder:validation:Minimum=60
	// +kubebuilder:validation:Maximum=86400
	// +optional
	MaxLifetimeSeconds *int32 `json:"maxLifetimeSeconds,omitempty"`
}

// ConsoleRequiredClaim is one claim a login token must carry, and the values
// it may hold.
type ConsoleRequiredClaim struct {
	// Name is the claim, e.g. hd.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=128
	Name string `json:"name"`
	// Values are the accepted values, compared as exact text.
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=64
	// +kubebuilder:validation:items:MinLength=1
	// +kubebuilder:validation:items:MaxLength=512
	Values []string `json:"values"`
}

// GoogleChatSpec contains the configuration for the Google Chat integration,
// enabling communication and event routing via Google Chat.
// +kubebuilder:validation:XValidation:rule="!has(self.enabled) || self.enabled == false || (has(self.projectId) && has(self.topicName) && has(self.subscriptionName))",message="projectId, topicName, and subscriptionName are required when Google Chat integration is enabled"
type GoogleChatSpec struct {
	// Enabled toggles the Google Chat integration.
	// +kubebuilder:default=false
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// ProjectID is the target GCP Project ID for Pub/Sub: plain, domain-scoped
	// (example.com:my-project) or partitioned.
	// +kubebuilder:validation:Pattern=`^([a-z0-9][a-z0-9.-]*:)?[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=128
	// +optional
	ProjectID string `json:"projectId,omitempty"`

	// ServiceAccountEmail is an optional Google Service Account email in ProjectID
	// that the credential broker impersonates for Google Chat API calls and
	// Pub/Sub subscription pulls when the Chat project lives in a different GCP
	// project or organization from the Platform Agent.
	// +optional
	ServiceAccountEmail string `json:"serviceAccountEmail,omitempty"`

	// TopicName is the GCP Chat Topic Name.
	// +kubebuilder:validation:Pattern=`^[A-Za-z][A-Za-z0-9._~%+-]{2,254}$`
	// +kubebuilder:validation:MaxLength=255
	// +optional
	TopicName string `json:"topicName,omitempty"`

	// SubscriptionName is the GCP Chat Subscription Name.
	// +kubebuilder:validation:Pattern=`^[A-Za-z][A-Za-z0-9._~%+-]{2,254}$`
	// +kubebuilder:validation:MaxLength=255
	// +optional
	SubscriptionName string `json:"subscriptionName,omitempty"`

	// AllowedUsers is a list of allowed users. If not present, all users will be allowed.
	// +listType=set
	// +optional
	AllowedUsers []string `json:"allowedUsers,omitempty"`

	// HomeChannel is the home channel Chat address.
	// +optional
	HomeChannel string `json:"homeChannel,omitempty"`

	// HomeChannelPolicy ("auto", also absent, or "manual") says whether the
	// A2A gateway may learn the Google Chat home space when HomeChannel is
	// empty. Under "auto" the space of the first top-level mention of the
	// agent in a named space, never a direct message or a group chat, becomes
	// the home channel: the gateway records it in the <agent>-home-channel
	// ConfigMap, the operator projects it into the <agent>-chat-home
	// ConfigMap it mounts as a directory in the agent pod and the gateway
	// pod, both read the file within about a minute with no pod restarted,
	// and HomeChannelUnset clears. Under "manual" HomeChannel alone decides.
	// A set HomeChannel wins under either. No schema default, as on Slack:
	// absent is read as "auto" by the operator.
	// +kubebuilder:validation:Enum=auto;manual
	// +optional
	HomeChannelPolicy string `json:"homeChannelPolicy,omitempty"`

	// Mode controls output verbosity in Google Chat ("default" or "debug").
	// "default": Quiet mode (silences memory reviews, approval cards, and tool progress).
	// "debug": Full verbosity (surfaces tool progress, memory reviews, interim messages, and approval cards).
	// +kubebuilder:validation:Enum=default;debug
	// +kubebuilder:default:="default"
	// +optional
	Mode string `json:"mode,omitempty"`

	// AnswerFeedback draws thumbs-up and thumbs-down buttons under each
	// final answer on Google Chat, and keeps each rating
	// with its question and answer (a thumbs-down with its note) on the install for the feedback bucket's max age (30 days as provisioned).
	// False hides the buttons and keeps nothing.
	// +kubebuilder:default=true
	// +optional
	AnswerFeedback *bool `json:"answerFeedback,omitempty"`
}

// SlackSpec contains the configuration for the Slack integration.
// +kubebuilder:validation:XValidation:rule="!has(self.enabled) || self.enabled == false || (has(self.botTokenSecretRef) && has(self.appTokenSecretRef))",message="botTokenSecretRef and appTokenSecretRef are required when Slack integration is enabled"
type SlackSpec struct {
	// Enabled toggles the Slack integration.
	// +kubebuilder:default=false
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// BotTokenSecretRef securely references a Secret containing the SLACK_BOT_TOKEN.
	// +optional
	BotTokenSecretRef *corev1.SecretKeySelector `json:"botTokenSecretRef,omitempty"`

	// AppTokenSecretRef securely references a Secret containing the SLACK_APP_TOKEN.
	// +optional
	AppTokenSecretRef *corev1.SecretKeySelector `json:"appTokenSecretRef,omitempty"`

	// AllowedUsers is a list of allowed member IDs. If not present, all users will be allowed.
	// A plain ID (U...) is a member of the install's own workspace. Under mode next, an entry
	// T...:U... (a workspace ID, a colon, a member ID) admits that member of another workspace
	// in a Slack Connect channel; nothing else admits one, an absent list included. With the
	// list absent, every member of the install's own workspace is allowed, guest accounts
	// included. Under mode next the same list decides who may move the home channel from the
	// app's Home tab, except that a guest account of the workspace never moves it, listed or
	// not.
	// +listType=set
	// +optional
	AllowedUsers []string `json:"allowedUsers,omitempty"`

	// HomeChannel is the default channel ID for scheduled messages.
	// +optional
	HomeChannel string `json:"homeChannel,omitempty"`

	// HomeChannelName is the human-readable name for the home channel.
	// +optional
	HomeChannelName string `json:"homeChannelName,omitempty"`

	// AnswerFeedback draws Slack's thumbs-up and thumbs-down buttons under
	// each final answer, and keeps each rating with
	// its question and answer (a thumbs-down with its note) on the install for the feedback bucket's max age (30 days as provisioned).
	// False hides the buttons and keeps nothing.
	// +kubebuilder:default=true
	// +optional
	AnswerFeedback *bool `json:"answerFeedback,omitempty"`

	// HomeChannelPolicy ("auto", also absent, or "manual") says whether the
	// A2A gateway may learn the Slack home channel when HomeChannel is
	// empty. Under "auto" the channel of the first top-level mention of the
	// agent in a channel becomes the home channel: the gateway
	// records it in the <agent>-home-channel ConfigMap, the operator projects
	// it into the <agent>-chat-home ConfigMap it mounts as a directory in the
	// agent pod and the gateway pod, both read the file within about a minute
	// with no pod restarted, and HomeChannelUnset clears. An agent image
	// older than this operator reads env only and never sees a learned
	// channel: keep the agent image at the operator's release. Under
	// "manual" HomeChannel alone decides. A set HomeChannel wins under
	// either. No schema default: the API server would
	// apply one to every stored object it reads, so absent is read as "auto"
	// by the operator instead.
	// +kubebuilder:validation:Enum=auto;manual
	// +optional
	HomeChannelPolicy string `json:"homeChannelPolicy,omitempty"`
}

// TeamsSpec contains the configuration for the Microsoft Teams integration.
// +kubebuilder:validation:XValidation:rule="!has(self.enabled) || self.enabled == false || (has(self.appIdSecretRef) && has(self.appPasswordSecretRef))",message="appIdSecretRef and appPasswordSecretRef are required when Teams integration is enabled"
// +kubebuilder:validation:XValidation:rule="!has(self.inbound) || !has(self.inbound.enabled) || self.inbound.enabled == false || (has(self.enabled) && self.enabled == true && has(self.tenantId) && self.tenantId.matches('^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'))",message="integration.teams.enabled and a tenantId in GUID form are required when integration.teams.inbound is enabled: the receiver serves one tenant of one enabled integration"
type TeamsSpec struct {
	// Enabled toggles the Microsoft Teams integration.
	// +kubebuilder:default=false
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// Backend names what serves Teams: "gateway", the A2A chat gateway's
	// Teams backend (cards with buttons, the Stop button, answer feedback,
	// the typing indicator and marks on a person's message), or "hermes",
	// the Hermes gateway's Teams adapter (text and Adaptive Card replies).
	// One of the two reads the install's Teams queue. No schema default: the
	// API server would write one into every stored object it reads, so the
	// operator reads absent as "gateway", unless it runs with
	// A2A_TEAMS_BACKEND=false, which keeps every agent that names no backend
	// on "hermes".
	// +kubebuilder:validation:Enum=gateway;hermes
	// +optional
	Backend string `json:"backend,omitempty"`

	// AnswerFeedback draws thumbs-up and thumbs-down buttons under each
	// final answer on Teams, when the gateway serves it, and keeps each
	// rating with its question and answer (a thumbs-down with its note) on
	// the install for the feedback bucket's max age (30 days as provisioned).
	// False hides the buttons and keeps nothing.
	// +kubebuilder:default=true
	// +optional
	AnswerFeedback *bool `json:"answerFeedback,omitempty"`

	// AppIdSecretRef securely references a Secret containing the Microsoft App (Client) ID.
	// +optional
	AppIdSecretRef *corev1.SecretKeySelector `json:"appIdSecretRef,omitempty"`

	// AppPasswordSecretRef securely references a Secret containing the Microsoft App Client Secret.
	// +optional
	AppPasswordSecretRef *corev1.SecretKeySelector `json:"appPasswordSecretRef,omitempty"`

	// TenantId is the Microsoft Entra ID Tenant ID for single-tenant enterprise lock-down.
	// +optional
	TenantId string `json:"tenantId,omitempty"`

	// AllowedUsers is a list of allowed Entra ID Object IDs (from.aadObjectId) or Bot Framework
	// user IDs (from.id). An inbound Teams activity carries no User Principal Name or email.
	// When empty and allowAllUsers is false (default), interactions are rejected.
	// +listType=set
	// +optional
	AllowedUsers []string `json:"allowedUsers,omitempty"`

	// AllowAllUsers allows every sender in a conversation of the tenant to interact with the bot.
	// Where tenantId is set, on either backend, each sender's member record is read in a channel
	// or a group chat, and a sender whose record names another tenant is refused.
	// A sender whose record cannot be read, or names no tenant, gets no answer. In a channel or a
	// group chat, with an older credential broker, every sender whose Entra object ID is not in
	// allowedUsers gets no answer. A guest account of the install's tenant is served, and an Entra
	// object ID listed in allowedUsers admits one outside person.
	// When false (default), users not listed in allowedUsers are rejected.
	// +kubebuilder:default=false
	// +optional
	AllowAllUsers *bool `json:"allowAllUsers,omitempty"`

	// HomeChannel is the Teams conversation the agent's proactive posts go
	// to: on the Hermes path the default conversation for scheduled
	// messages; with the gateway serving Teams (backend "gateway"), the
	// home its chat.notify route posts alerts
	// and reports into. A conversation id: "19:..." (a channel ends in
	// @thread.tacv2, a group or meeting chat in @thread.v2) or "a:..." (a
	// personal chat), never a thread (no ";messageid="); the gateway refuses
	// any other shape, and only a channel home threads its posts.
	// +optional
	HomeChannel string `json:"homeChannel,omitempty"`

	// HomeChannelName is the human-readable name for the home channel.
	// +optional
	HomeChannelName string `json:"homeChannelName,omitempty"`

	// AdaptiveCards toggles rich Adaptive Card rendering for reports and updates.
	// +kubebuilder:default=true
	// +optional
	AdaptiveCards *bool `json:"adaptiveCards,omitempty"`

	// Inbound is the receiver for the messages Microsoft delivers to the
	// bot. Without it the bot can post to Teams, but a message typed in
	// Teams does not reach the agent: no component of the install takes
	// what Microsoft delivers for the bot. With it the operator runs a
	// small pod that checks each message, pins the tenant, and hands the
	// message to the credential broker's Teams queue. Under the default
	// delivery, "https", Bot Framework delivers each message by an HTTPS
	// request to the address registered for the bot: the pod verifies
	// Microsoft's signed token on each request, and the admin exposes its
	// Service with their own Ingress and TLS certificate and registers that
	// address with the bot. Under "socket" the pod opens connections to
	// Microsoft and reads the messages from them, and no address is
	// published. It needs tenantId. The receiver holds no credential of the
	// install's own.
	// +optional
	Inbound *TeamsInboundSpec `json:"inbound,omitempty"`
}

// TeamsInboundSpec configures the Teams inbound receiver.
type TeamsInboundSpec struct {
	// Enabled runs the receiver. Off by default: the install then accepts
	// no connection from the internet, as it did before the receiver
	// existed.
	// +kubebuilder:default=false
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// Delivery is how Microsoft hands the bot's activities to the receiver.
	// With "https", the default, Microsoft posts each activity to the
	// address the admin publishes for the receiver's Service. With "socket"
	// the receiver opens connections outward to Microsoft and reads the
	// activities from them: no address is published, and the operator
	// renders no Service and no ingress rule for the public port. Socket
	// mode is a preview at Microsoft. The bot's own delivery method is a
	// setting at Microsoft and must be switched there to match; the install
	// cannot change it. While the two differ, no Teams message reaches the
	// agent.
	// +kubebuilder:validation:Enum=https;socket
	// +kubebuilder:default=https
	// +optional
	Delivery string `json:"delivery,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status

// PlatformAgent is the Schema for the platformagents API
type PlatformAgent struct {
	metav1.TypeMeta `json:",inline"`

	// metadata is a standard object metadata
	// +optional
	metav1.ObjectMeta `json:"metadata,omitempty"`

	// spec defines the desired state of PlatformAgent
	// +required
	Spec PlatformAgentSpec `json:"spec"`

	// status defines the observed state of PlatformAgent
	// +optional
	Status AgentStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// PlatformAgentList contains a list of PlatformAgent
type PlatformAgentList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitzero"`
	Items           []PlatformAgent `json:"items"`
}

func init() {
	SchemeBuilder.Register(&PlatformAgent{}, &PlatformAgentList{})
}
