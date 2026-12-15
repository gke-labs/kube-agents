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
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// The reserved credential Secrets are written out by hand in field docs (and
// so in the CRD), the chart's values and the docs. Every such list names
// every Secret in A2ACredentialSecretNames, so a Secret added there can't
// leave one of them stale. A list is recognised by its first and its
// task-signing entries, which every list carries; minLists keeps the test
// from passing on a file whose lists it stopped finding.
func TestTheHandWrittenCredentialSecretListsNameEverySecret(t *testing.T) {
	root := filepath.Join("..", "..", "..")
	for file, minLists := range map[string]int{
		"k8s-operator/api/v1alpha1/common_types.go":                   2,
		"k8s-operator/api/v1alpha1/external_mcp.go":                   1,
		"charts/kube-agents/values.yaml":                              1,
		"docs/site/src/content/docs/operator/platformagent-crd.md":    2,
		"docs/site/src/content/docs/operator/platformagent-fields.md": 3,
		"a2a/docs/hermes-bridge.md":                                   1,
		"docs/designs/spec-nats-deployment.md":                        1,
	} {
		raw, err := os.ReadFile(filepath.Join(root, file))
		if err != nil {
			t.Fatal(err)
		}
		// One line, without comment markers, so a list wrapped across
		// comment lines reads as it renders.
		text := regexp.MustCompile(`\n\s*(//|#)?\s*`).ReplaceAllString(string(raw), " ")
		lists := 0
		for rest := text; ; {
			// From the hyphen before it, which every name carries.
			start := strings.Index(rest, "-a2a-nats-creds")
			if start < 0 {
				break
			}
			rest = rest[start:]
			end := strings.Index(rest, "a2a-task-signing-key")
			if end < 0 || end > 1200 {
				rest = rest[len("-a2a-nats-creds"):]
				continue
			}
			window := rest[:min(len(rest), end+300)]
			lists++
			for _, name := range A2ACredentialSecretNames("") {
				if !strings.Contains(window, name) {
					t.Errorf("%s: the list at %q does not name %s", file, window[:min(len(window), 80)], name)
				}
			}
			rest = rest[end:]
		}
		if lists < minLists {
			t.Errorf("%s: found %d lists of the reserved credential Secrets, want at least %d", file, lists, minLists)
		}
	}
}
