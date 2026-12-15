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
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

const (
	// TierModeInteractive is a tier people's tasks run at: it may run
	// interactive profile tasks.
	TierModeInteractive = "interactive"
	// TierModeUnattended is a trigger's tier (the event watcher, a named
	// cron): it only starts profile tasks.
	TierModeUnattended = "unattended"

	// TierWriteModePropose lets a task propose a change (a pull request, a
	// ledger entry, a notice). Nothing enforces it yet (#3659).
	TierWriteModePropose = "propose"
	// TierWriteModeNone is explain-only: no proposals.
	TierWriteModeNone = "none"

	// TierConditionAccepted reports whether the operator read the tier.
	TierConditionAccepted = "Accepted"
)

// TierSpec is what a tier lets the tasks that run at it do
// (docs/designs/spec-profiles-dispatch.md, "Tiers and identity"). A tier's
// capability verb set follows from its mode, so a tier can't name a capability verb of its own and
// the vocabulary stays closed.
//
// The operator renders the Tiers in the install's namespace into a file the
// capability verifier, the gateway and the auth callout load into their tier
// table (#3659); the read and unattended tiers stay built in and can't be
// redefined.
type TierSpec struct {
	// Mode is whether people or triggers run at this tier: interactive
	// gives the read tier's verbs and unattended the unattended tier's. It
	// can't change once set: a grant already minted at the tier would gain or
	// lose verbs with it. A tier that needs another mode is a new tier.
	// (Deleting a tier and recreating it under the same name with another
	// mode still re-scopes live grants, until GrantTTL ends them.)
	// +kubebuilder:validation:Enum=interactive;unattended
	// +kubebuilder:validation:XValidation:rule="self == oldSelf",message="mode can't change: grants already minted at this tier would gain or lose verbs; create a new tier instead"
	// +required
	Mode string `json:"mode"`

	// WriteMode is what a task at this tier may do with a change it finds:
	// propose it (the default), or explain only (none). It has no effect
	// yet: the VCS broker reads it in a later change (#3659).
	// +kubebuilder:validation:Enum=none;propose
	// +kubebuilder:default=propose
	// +optional
	WriteMode string `json:"writeMode,omitempty"`

	// Permissions is what the tier's tasks may do on a cluster, as rules the
	// operator renders into the tier's RBAC and into the broker's tier table
	// (#9329). Absent, the tier keeps the install's default read policy.
	// Phase one holds read rules only, and nothing reads the field yet
	// (#9366, #9367).
	// +optional
	Permissions *TierPermissions `json:"permissions,omitempty"`
}

// TierPermissions is a tier's permission set.
type TierPermissions struct {
	// Kubernetes is the tier's Kubernetes permission set. Required: an empty
	// permissions block would mean something other than an absent one.
	// +required
	Kubernetes *TierKubernetesPermissions `json:"kubernetes"`
}

// TierKubernetesPermissions is what a tier's tasks may read from the
// Kubernetes API, as RBAC rules written out in the tier. There is no way to
// name an existing ClusterRole here: an edit to that role would change the
// tier without anyone touching it.
type TierKubernetesPermissions struct {
	// Rules are the tier's RBAC rules, each read-only. A Secret can't be
	// read through them, no rule may use a wildcard, and none may name a
	// proxy, exec, attach or portforward subresource, or any subresource of
	// a node.
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=64
	// +listType=atomic
	// +required
	Rules []TierRule `json:"rules"`
}

// TierRule is one read rule, the read-only subset of an RBAC PolicyRule.
// +kubebuilder:validation:XValidation:rule="!self.apiGroups.exists(g, g.contains('*')) && !self.resources.exists(r, r.contains('*'))",message="a tier rule may not use * in apiGroups or resources (RBAC reads */log as every resource's log): name each group and resource"
// +kubebuilder:validation:XValidation:rule="!self.resources.exists(r, r.endsWith('/proxy') || r.endsWith('/exec') || r.endsWith('/attach') || r.endsWith('/portforward'))",message="a tier rule may not name a proxy, exec, attach or portforward subresource: a read verb on one reaches past the API"
// +kubebuilder:validation:XValidation:rule="!self.resources.exists(r, r.startsWith('nodes/'))",message="a tier rule may not name a node subresource (nodes/log, nodes/stats and the rest): the kubelet serves them, from the node itself"
// +kubebuilder:validation:XValidation:rule="!(self.apiGroups.exists(g, size(g) == 0) && self.resources.exists(r, r == 'secrets' || r.startsWith('secrets/')))",message="a tier rule may not read Secrets"
type TierRule struct {
	// APIGroups are the API groups the rule covers; "" is the core group.
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=16
	// +kubebuilder:validation:items:MaxLength=253
	// +listType=set
	// +required
	APIGroups []string `json:"apiGroups"`

	// Resources are the resources the rule covers, with a subresource as
	// resource/subresource (pods/log).
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=32
	// +kubebuilder:validation:items:MaxLength=253
	// +listType=set
	// +required
	Resources []string `json:"resources"`

	// ResourceNames, when set, holds the rule to the named objects.
	// +kubebuilder:validation:MaxItems=32
	// +kubebuilder:validation:items:MaxLength=253
	// +listType=set
	// +optional
	ResourceNames []string `json:"resourceNames,omitempty"`

	// Verbs are the read verbs the rule allows. A tier has no write verb in
	// phase one: a task proposes a change, it doesn't make it.
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=3
	// +kubebuilder:validation:items:Enum=get;list;watch
	// +listType=set
	// +required
	Verbs []string `json:"verbs"`
}

// TierStatus is the operator's view of the tier.
type TierStatus struct {
	// ObservedGeneration is the .metadata.generation the status was last
	// computed from.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`

	// Conditions represent the latest available observations of the tier.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:printcolumn:name="Mode",type=string,JSONPath=`.spec.mode`
// +kubebuilder:printcolumn:name="WriteMode",type=string,JSONPath=`.spec.writeMode`
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
// +kubebuilder:validation:XValidation:rule="self.metadata.name.matches('^[a-z0-9]([-a-z0-9]*[a-z0-9])?$') && self.metadata.name.size() <= 63",message="Tier name must be a DNS-1123 label (lowercase letters, digits and hyphens, at most 63 characters): it is a token in the task submission subject"

// Tier is a set of what a task may do, which an AgentProfile allows and a
// requester runs at. It lives in the install's namespace. Only cluster
// administrators should write it: no agent ServiceAccount gets a verb on
// tiers, and its RBAC does not aggregate to the admin or edit roles.
type Tier struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   TierSpec   `json:"spec,omitempty"`
	Status TierStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// TierList contains a list of Tier.
type TierList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []Tier `json:"items"`
}

func init() {
	SchemeBuilder.Register(&Tier{}, &TierList{})
}
