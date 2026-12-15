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

// The operator reads a TeamBinding and reports a refused one
// (teambinding_controller.go). No task uses a binding yet.

// TeamBindingSpec is the people of one team, and the team's namespaces on its
// clusters (docs/designs/profile-namespace-bound.md, "The profile and the
// binding"). Both fields are required.
type TeamBindingSpec struct {
	// Members lists the people of the team, in the form of
	// spec.tiers.membership of a PlatformAgent without the tier: a backend
	// and the person's id on it. A person can be in more than one binding.
	// +listType=map
	// +listMapKey=backend
	// +listMapKey=user
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=200
	// +required
	Members []TeamBindingMember `json:"members"`

	// Clusters lists the clusters of the team, each with the namespaces of
	// the team on it.
	// +listType=atomic
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=8
	// +required
	Clusters []TeamBindingCluster `json:"clusters"`
}

// TeamBindingMember is one person on one chat backend.
type TeamBindingMember struct {
	// Backend is the surface the person writes from: one whose requester is
	// one verified person, as for a tier member. The a2a door's eval class
	// isn't one: its callers name themselves under a shared token; its Google
	// and Entra sign-in classes are.
	// +kubebuilder:validation:Enum=gchat;slack;discord;a2a-google;a2a-entra
	// +required
	Backend string `json:"backend"`

	// User is the person's id on that backend, as for a tier member: their
	// email on Google Chat and on a2a-google, their Entra object id on
	// a2a-entra, their user id on Slack or Discord.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=128
	// +kubebuilder:validation:Pattern=`^[^,=\s\v\x85\p{Z}]+$`
	// +required
	User string `json:"user"`
}

// TeamBindingCluster is one cluster of a team and the team's namespaces on
// it.
type TeamBindingCluster struct {
	// Name is a name for the cluster in this binding, a DNS label.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	// +required
	Name string `json:"name"`

	// Cluster identifies the GKE cluster.
	// +required
	Cluster ScopeClusterRef `json:"cluster"`

	// Namespaces lists the namespaces of the team on this cluster.
	// +listType=atomic
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=32
	// +required
	Namespaces []TeamBindingNamespace `json:"namespaces"`
}

// TeamBindingNamespace is the name of one namespace of a team: a DNS label.
// The default namespace and the three kube- system namespaces are refused, as
// a guard against an error.
// +kubebuilder:validation:MinLength=1
// +kubebuilder:validation:MaxLength=63
// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
// +kubebuilder:validation:XValidation:rule="!(self in ['default', 'kube-system', 'kube-public', 'kube-node-lease'])",message="a binding can't list the default, kube-system, kube-public or kube-node-lease namespace"
type TeamBindingNamespace string

// +kubebuilder:object:root=true
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`

// TeamBinding lists the people of one team, and the team's namespaces on its
// clusters. It lives in the install's namespace. It has no status: the
// operator writes nothing to a TeamBinding.
type TeamBinding struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	// +required
	Spec TeamBindingSpec `json:"spec"`
}

// +kubebuilder:object:root=true

// TeamBindingList contains a list of TeamBinding.
type TeamBindingList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []TeamBinding `json:"items"`
}

func init() {
	SchemeBuilder.Register(&TeamBinding{}, &TeamBindingList{})
}
