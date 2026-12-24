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

import "slices"

// Ready's reasons on a PlatformAgent the operator parked: it renders nothing
// new and winds down what it already runs, because an older agent is active
// in its namespace or in its cluster (one PlatformAgent per cluster).
const (
	// PlatformAgentParkedInNamespace: an older PlatformAgent shares its namespace.
	PlatformAgentParkedInNamespace = "AnotherPlatformAgentInNamespace"
	// PlatformAgentParkedInCluster: an older PlatformAgent in another
	// namespace is the cluster's active agent.
	PlatformAgentParkedInCluster = "AnotherPlatformAgentInCluster"
)

// platformAgentParkedReasons is every Ready reason that marks a parked
// PlatformAgent. TestEveryParkWriteUsesAParkedReason in internal/controller
// holds the operator's park writes to it, both ways: each park write uses one
// of these, and each of these is written by a park write. The MCP bridge, in
// the a2a module, cannot import this package, so it keeps its own copy
// (parkedReasons in a2a/mcpbridge/kube/discovery.go), and
// TestParkedReasonsMatchTheOperators there reads this list from this file and
// fails when the two differ. Keep the entries as names of the constants above,
// or as string literals: that test resolves nothing else.
var platformAgentParkedReasons = []string{
	PlatformAgentParkedInNamespace,
	PlatformAgentParkedInCluster,
}

// PlatformAgentParkedReasons returns every Ready reason that marks a parked
// PlatformAgent.
func PlatformAgentParkedReasons() []string {
	return slices.Clone(platformAgentParkedReasons)
}
