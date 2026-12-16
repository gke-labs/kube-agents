/*
Copyright 2026 Google LLC.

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

package webhook

import (
	"context"
	"encoding/json"
	"os"
	"reflect"
	"testing"

	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// platformAgentCRD is the PlatformAgent CRD the API server serves.
const platformAgentCRD = "../../config/crd/bases/kubeagents.x-k8s.io_platformagents.yaml"

// The defaulter writes every schema default of the memory block it creates,
// with the schema's value. The API server writes those defaults into a block
// the defaulter adds to an update, so a defaulter that left one out would
// make specUnchanged read an update that leaves the spec as stored as a
// change to it, for a stored agent without the block.
func TestTheDefaulterWritesTheMemoryBlocksSchemaDefaults(t *testing.T) {
	raw, err := os.ReadFile(platformAgentCRD)
	if err != nil {
		t.Fatal(err)
	}
	var crd struct {
		Spec struct {
			Versions []struct {
				Schema struct {
					OpenAPIV3Schema map[string]any `json:"openAPIV3Schema"`
				} `json:"schema"`
			} `json:"versions"`
		} `json:"spec"`
	}
	if err := yaml.Unmarshal(raw, &crd); err != nil {
		t.Fatal(err)
	}
	if len(crd.Spec.Versions) == 0 {
		t.Fatalf("no versions in %s", platformAgentCRD)
	}
	node := crd.Spec.Versions[0].Schema.OpenAPIV3Schema
	for _, step := range []string{"spec", "harness", "memory"} {
		props, _ := node["properties"].(map[string]any)
		next, ok := props[step].(map[string]any)
		if !ok {
			t.Fatalf("%s has no schema for %q", platformAgentCRD, step)
		}
		node = next
	}
	props, _ := node["properties"].(map[string]any)
	defaults := map[string]any{}
	for name, p := range props {
		if d, ok := p.(map[string]any)["default"]; ok {
			defaults[name] = d
		}
	}
	if len(defaults) == 0 {
		t.Fatalf("no defaults under spec.harness.memory in %s", platformAgentCRD)
	}

	agent := &agentv1alpha1.PlatformAgent{Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{}}}
	if err := (&PlatformAgentCustomDefaulter{}).Default(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(agent.Spec.Harness.Memory)
	if err != nil {
		t.Fatal(err)
	}
	var written map[string]any
	if err := json.Unmarshal(b, &written); err != nil {
		t.Fatal(err)
	}
	for name, want := range defaults {
		if got, ok := written[name]; !ok || !reflect.DeepEqual(got, want) {
			t.Errorf("memory.%s: the defaulter writes %v (set %v), the schema's default is %v", name, got, ok, want)
		}
	}
}
