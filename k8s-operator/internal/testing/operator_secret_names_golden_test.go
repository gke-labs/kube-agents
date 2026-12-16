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

package testing

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// goldenDocumentSeparator is the line between two objects of a golden file.
const goldenDocumentSeparator = "\n---\n"

// Each Secret that a reconcile of TestAgentsGolden writes has a name form of
// the one list of the API package (agentv1alpha1.OperatorSecretNameForms).
// The golden files are the record of what those reconciles write, and
// TestAgentsGolden holds them equal to the output. A Secret that the operator
// starts to write under a name with no form of the list comes into a golden
// file and fails here.
func TestEachSecretOfTheGoldenFilesHasANameFormOfTheList(t *testing.T) {
	paths, err := filepath.Glob(filepath.Join("testdata", "platform", "expected", "*.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if len(paths) == 0 {
		t.Fatal("no golden file: the test reads nothing")
	}
	for _, path := range paths {
		// #nosec G304 -- Test reading test fixture files
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		secrets := 0
		for _, doc := range strings.Split(string(data), goldenDocumentSeparator) {
			var object struct {
				Kind     string `json:"kind"`
				Metadata struct {
					Name string `json:"name"`
				} `json:"metadata"`
			}
			if err := yaml.Unmarshal([]byte(doc), &object); err != nil {
				t.Fatalf("%s: %v", path, err)
			}
			if object.Kind != "Secret" {
				continue
			}
			secrets++
			if !agentv1alpha1.IsOperatorSecretName(object.Metadata.Name) {
				t.Errorf("%s: the Secret %q has no name form of agentv1alpha1.OperatorSecretNameForms", path, object.Metadata.Name)
			}
		}
		if secrets == 0 {
			t.Errorf("%s holds no Secret: the test reads nothing of it", path)
		}
	}
}
