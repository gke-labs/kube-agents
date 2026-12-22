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

// ScheduleRunnersName is the one name a ScheduleRunners object takes in a
// namespace: the AgentSchedule creator admission policy's binding asks for
// its param by this name in the schedule's own namespace (#9233).
const ScheduleRunnersName = "kube-agents-schedule-runners"

// ScheduleRunnersSpec names who, beside the operator, may run a creator's
// AgentSchedule now, stamp a creator on create, or change a creator's
// schedule's spec with its creator unchanged, in this namespace (#9233): the
// A2A gateway of the cluster's active PlatformAgent (the oldest), when it is
// in this namespace, the schedule tool's writer, which acts for a person whose
// credential it verified.
type ScheduleRunnersSpec struct {
	// Usernames are A2A gateway ServiceAccount usernames as the API server
	// reports them, system:serviceaccount:<namespace>:<agent>-a2a-gateway: the
	// cluster's active (oldest) PlatformAgent's, when it is here, while its A2A
	// gateway Deployment and ServiceAccount are the agent's own and it isn't
	// being deleted, else none.
	// The operator writes them; nothing else writes this object (no aggregated
	// role grants it).
	// +listType=set
	// +kubebuilder:validation:MaxItems=32
	// +kubebuilder:validation:items:MinLength=1
	// +kubebuilder:validation:items:MaxLength=253
	// +kubebuilder:validation:items:Pattern=`^system:serviceaccount:[a-z0-9]([-a-z0-9]*[a-z0-9])?:[a-z0-9]([-a-z0-9.]*[a-z0-9])?$`
	// +optional
	Usernames []string `json:"usernames,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:resource:path=schedulerunners,singular=schedulerunners
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=`.metadata.creationTimestamp`
// +kubebuilder:validation:XValidation:rule="self.metadata.name == 'kube-agents-schedule-runners'",message="a ScheduleRunners object is named kube-agents-schedule-runners"

// ScheduleRunners is the AgentSchedule creator admission policy's param in
// one namespace: the identity that may run a creator's schedule now, stamp a
// creator on create, or change a creator's schedule's spec with its creator
// kept, there. The operator owns it; it has no status.
type ScheduleRunners struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	// +optional
	Spec ScheduleRunnersSpec `json:"spec,omitempty"`
}

// +kubebuilder:object:root=true

// ScheduleRunnersList contains a list of ScheduleRunners.
type ScheduleRunnersList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []ScheduleRunners `json:"items"`
}

func init() {
	SchemeBuilder.Register(&ScheduleRunners{}, &ScheduleRunnersList{})
}
