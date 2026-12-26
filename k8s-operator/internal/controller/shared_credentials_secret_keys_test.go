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

package controller

import (
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The files that hold the keys of the shared credentials Secret outside the
// API package: the chart's templates, and among them the two templates that
// name keys of the Secret in quotes: the one that renders the Secret, and the
// one that reads the public key of the shell sandbox from it.
const (
	sharedCredentialsChartTemplates = "../../../charts/kube-agents/templates"
	sharedCredentialsChartSecret    = "../../../charts/kube-agents/templates/platform-agent-secret.yaml"
	sharedCredentialsChartShellKeys = "../../../charts/kube-agents/templates/platform-agent-shell-authorized-keys.yaml"
)

var (
	// sharedCredentialsChartRef finds, in a chart template, the key line of a
	// secretKeyRef whose name line reads the name of the shared credentials
	// Secret from the chart's values, directly or through the template
	// variable of the web console.
	sharedCredentialsChartRef = regexp.MustCompile(`name: [^\n]*(?:credentials\.secretName|\$secretName)[^\n]*\n\s*key: ([^\n]+)`)
	// sharedCredentialsKeyWord is a key in the upper-case form of these keys.
	sharedCredentialsKeyWord = regexp.MustCompile(`[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+`)
)

// The key rule of an external MCP server's credentialsRef reads ONE list of
// the keys of the shared credentials Secret (agentv1alpha1
// .SharedCredentialsSecretKeys). This test holds the list against the places
// that use the keys. A key that the operator reads from the Secret by its
// default name, that a chart template reads from the Secret by a
// secretKeyRef, or that one of the two templates of the Secret names in
// quotes must be in the list: without it an external MCP server could take
// that key. A key of the list that none of these reads finds must leave the
// list: it would refuse a key that the install does not use.
func TestTheSharedCredentialsKeyListHoldsTheKeysOfTheChartAndTheOperator(t *testing.T) {
	listed := agentv1alpha1.SharedCredentialsSecretKeys()
	if defaultPlatformAgentSecrets != agentv1alpha1.SharedCredentialsSecretName {
		t.Fatalf("the operator reads the shared credentials Secret as %q, and the rule reads %q", defaultPlatformAgentSecrets, agentv1alpha1.SharedCredentialsSecretName)
	}

	read := func(path string) string {
		t.Helper()
		// #nosec G304 -- Test reading files of the repository
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("reading %s: %v", path, err)
		}
		return string(raw)
	}
	var operatorSource strings.Builder
	sources, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range sources {
		if !strings.HasSuffix(path, "_test.go") {
			operatorSource.WriteString(read(path))
		}
	}
	var chartTemplates strings.Builder
	templates, err := filepath.Glob(filepath.Join(sharedCredentialsChartTemplates, "*"))
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range templates {
		if info, err := os.Stat(path); err == nil && !info.IsDir() {
			chartTemplates.WriteString(read(path))
		}
	}

	// The keys that must be in the list, each with where it comes from.
	used := map[string]string{
		shellSandboxPrivateKeySecretKey: "the key of the shell sandbox's volume item",
		a2aSlackBotTokenEnvVar:          "the default key of the Slack bot token",
		a2aSlackAppTokenEnvVar:          "the default key of the Slack app token",
	}
	operatorReads := regexp.MustCompile(`defaultPlatformAgentSecrets,\s*"([A-Z][A-Z0-9_]*)"`).FindAllStringSubmatch(operatorSource.String(), -1)
	if len(operatorReads) == 0 {
		t.Fatal("found no read of the shared credentials Secret in the operator's source: the test reads nothing")
	}
	for _, m := range operatorReads {
		used[m[1]] = "a read of the operator by the default name of the Secret"
	}
	for _, path := range []string{sharedCredentialsChartSecret, sharedCredentialsChartShellKeys} {
		quoted := regexp.MustCompile(`"(`+sharedCredentialsKeyWord.String()+`)"`).FindAllStringSubmatch(read(path), -1)
		if len(quoted) == 0 {
			t.Fatalf("found no key in %s: the test reads nothing", path)
		}
		for _, m := range quoted {
			used[m[1]] = "a key in quotes in " + filepath.Base(path)
		}
	}
	chartRefs := sharedCredentialsChartRef.FindAllStringSubmatch(chartTemplates.String(), -1)
	if len(chartRefs) == 0 {
		t.Fatal("found no secretKeyRef of the shared credentials Secret in the chart's templates: the test reads nothing")
	}
	for _, m := range chartRefs {
		keys := sharedCredentialsKeyWord.FindAllString(m[1], -1)
		if len(keys) == 0 {
			t.Errorf("a chart template reads the shared credentials Secret with the key line %q, in which the test finds no key", m[1])
		}
		for _, key := range keys {
			used[key] = "a secretKeyRef of a chart template"
		}
	}
	for key, where := range used {
		if !slices.Contains(listed, key) {
			t.Errorf("the key %q (%s) is not in agentv1alpha1.SharedCredentialsSecretKeys", key, where)
		}
	}

	// Each key of the list is one of the keys that the reads above found. A
	// word of a template that is no key of the Secret, such as the name of an
	// env variable, does not keep a key in the list.
	for _, key := range listed {
		if _, ok := used[key]; !ok {
			t.Errorf("the key %q of the list is no key that the chart's templates or the operator read from the shared credentials Secret", key)
		}
	}
}
