//go:build findings_write_streams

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

// PENDING: these tests are written ahead of the renderer and do not compile
// without it, so they sit behind the findings_write_streams build tag and a
// plain `go test ./...` skips them. The change that adds the renderer drops
// the tag. Run them with:
//
//	go test -tags findings_write_streams ./internal/controller -run FindingsWriteStreams
//
// What they expect of that change (docs/designs/platform-as-profile-state-homes.md,
// the row "The table of streams", and question 4):
//   - builtinSchedule gains FindingsQueue *builtinFindingsQueueRow, the queue
//     verbs of a row, with Verbs, Publisher, Source and CheckFamily;
//   - findingsWriteStreamsTable(rows) renders the broker's table of streams,
//     {"version":1,"rows":{"<stream>":{"verbs":[...],"publisher":"...","source":"...","checkFamily":"..."}}},
//     with one row for each live, non-canary built-in row that declares verbs;
//   - buildCredentialProxyEnv renders it once, as credentialProxyFindingsWriteStreamsEnv,
//     from builtinSchedules alone, and mergeCredentialProxyEnv reserves the name.

import (
	"encoding/json"
	"reflect"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	testFindingsWriteStreamsEnv = "CREDENTIAL_PROXY_FINDINGS_WRITE_STREAMS"
	testNudgeStream             = "findings-morning-nudge"
	testNudgeCanary             = "findings-morning-nudge-canary"
	testEmptyFindingsWriteTable = `{"version":1,"rows":{}}`
)

func nudgeQueueRow() *builtinFindingsQueueRow {
	return &builtinFindingsQueueRow{Verbs: []string{"surfaced", "expire-snoozes"}, Publisher: "nudge"}
}

// findingsWriteTable parses a rendered table for a structural compare: key
// order is not part of the contract.
func findingsWriteTable(t *testing.T, document string) map[string]any {
	t.Helper()
	var table map[string]any
	if err := json.Unmarshal([]byte(document), &table); err != nil {
		t.Fatalf("the table of streams is no JSON object: %v (%q)", err, document)
	}
	return table
}

func wantFindingsWriteTable(t *testing.T, got string, rows map[string]any) {
	t.Helper()
	want := map[string]any{"version": float64(1), "rows": rows}
	if table := findingsWriteTable(t, got); !reflect.DeepEqual(table, want) {
		t.Errorf("table of streams = %s, want %v", got, want)
	}
}

func TestFindingsWriteStreamsTableRendersARowsQueueVerbsAlone(t *testing.T) {
	rows := []builtinSchedule{
		{Name: testNudgeStream, FindingsQueue: nudgeQueueRow()},
		// A live row with no queue verbs: no entry.
		{Name: "weekly-review"},
		// A row whose queue field names no verb: no entry.
		{Name: "memory-dream", FindingsQueue: &builtinFindingsQueueRow{Publisher: "nudge"}},
	}
	wantFindingsWriteTable(t, findingsWriteStreamsTable(rows), map[string]any{
		testNudgeStream: map[string]any{
			"verbs":       []any{"surfaced", "expire-snoozes"},
			"publisher":   "nudge",
			"source":      "",
			"checkFamily": "",
		},
	})
}

func TestFindingsWriteStreamsTableHasNoEntryForAStreamWithNoBuiltinRow(t *testing.T) {
	// The rows come from the operator's table, not from an AgentSchedule
	// object: a stream that no built-in row names has no entry, and each key
	// is the name of a row that declares verbs.
	rows := []builtinSchedule{{Name: "weekly-review"}, {Name: "feedback-prompt-canary", Canary: true}}
	wantFindingsWriteTable(t, findingsWriteStreamsTable(rows), map[string]any{})
	for _, agent := range []*agentv1alpha1.PlatformAgent{brokerPodAgent(), brokerPodAgentWithTeams()} {
		names := map[string]bool{}
		for _, row := range builtinSchedules(agent) {
			names[row.Name] = true
		}
		table := findingsWriteTable(t, findingsWriteStreamsTable(builtinSchedules(agent)))
		for stream := range table["rows"].(map[string]any) {
			if !names[stream] {
				t.Errorf("the table of streams has a row for %q, which no built-in row names", stream)
			}
		}
	}
}

func TestFindingsWriteStreamsTableEmitsNothingForACanaryRow(t *testing.T) {
	// "The operator renders no stream row for a canary row."
	for name, row := range map[string]builtinSchedule{
		"a canary row":                 {Name: testNudgeCanary, Canary: true, FindingsQueue: nudgeQueueRow()},
		"a row named with the suffix":  {Name: testNudgeCanary, FindingsQueue: nudgeQueueRow()},
		"a canary row of another name": {Name: testNudgeStream, Canary: true, FindingsQueue: nudgeQueueRow()},
	} {
		t.Run(name, func(t *testing.T) {
			wantFindingsWriteTable(t, findingsWriteStreamsTable([]builtinSchedule{row}), map[string]any{})
		})
	}
	// Beside the live row, the canary still emits nothing.
	got := findingsWriteStreamsTable([]builtinSchedule{
		{Name: testNudgeStream, FindingsQueue: nudgeQueueRow()},
		{Name: testNudgeCanary, Canary: true, FindingsQueue: nudgeQueueRow()},
	})
	rows := findingsWriteTable(t, got)["rows"].(map[string]any)
	if _, ok := rows[testNudgeCanary]; ok || len(rows) != 1 {
		t.Errorf("table of streams = %s, want the live row alone", got)
	}
}

func TestFindingsWriteStreamsTableIsEmptyWhenNoRowDeclaresVerbs(t *testing.T) {
	if got := findingsWriteStreamsTable(nil); got != testEmptyFindingsWriteTable {
		t.Errorf("table of streams for no rows = %q, want %q", got, testEmptyFindingsWriteTable)
	}
	// The shipped state: no built-in row declares queue verbs, so the broker
	// gets the empty table and writes nothing. The row that adds the nudge's
	// verbs changes this test.
	for _, row := range builtinSchedules(brokerPodAgent()) {
		if row.FindingsQueue != nil {
			t.Errorf("built-in row %q declares queue verbs; the shipped table is empty", row.Name)
		}
	}
	envVars := buildCredentialProxyEnv(brokerPodAgent())
	if value, count := envValueCount(envVars, testFindingsWriteStreamsEnv); count != 1 || value != testEmptyFindingsWriteTable {
		t.Errorf("%s = %q (x%d), want exactly one %q", testFindingsWriteStreamsEnv, value, count, testEmptyFindingsWriteTable)
	}
}

func TestFindingsWriteStreamsTheBrokerGetsTheRenderOfTheBuiltinTable(t *testing.T) {
	if credentialProxyFindingsWriteStreamsEnv != testFindingsWriteStreamsEnv {
		t.Fatalf("credentialProxyFindingsWriteStreamsEnv = %q, want %q", credentialProxyFindingsWriteStreamsEnv, testFindingsWriteStreamsEnv)
	}
	agent := brokerPodAgent()
	want := findingsWriteStreamsTable(builtinSchedules(agent))
	if value, count := envValueCount(buildCredentialProxyEnv(agent), testFindingsWriteStreamsEnv); count != 1 || value != want {
		t.Errorf("%s = %q (x%d), want exactly one %q", testFindingsWriteStreamsEnv, value, count, want)
	}
}

// findingsWriteStreamsAttempt is spec.deployment.env trying to choose the table.
var findingsWriteStreamsAttempt = []corev1.EnvVar{{
	Name:  testFindingsWriteStreamsEnv,
	Value: `{"version":1,"rows":{"weekly-review":{"verbs":["surfaced","expire-snoozes"],"publisher":"nudge","source":"","checkFamily":""}}}`,
}}

func TestFindingsWriteStreamsTheEnvIsReserved(t *testing.T) {
	// The reserved list drops the entry, also where the operator renders no
	// table of its own.
	merged := mergeCredentialProxyEnv(nil, findingsWriteStreamsAttempt)
	if value, count := envValueCount(merged, testFindingsWriteStreamsEnv); count != 0 {
		t.Errorf("%s = %q survived the merge from spec.deployment.env", testFindingsWriteStreamsEnv, value)
	}
	// In a full render the operator's table is the one entry.
	agent := brokerPodAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: findingsWriteStreamsAttempt}
	want := findingsWriteStreamsTable(builtinSchedules(agent))
	for name, env := range map[string][]corev1.EnvVar{
		"the broker env":       buildCredentialProxyEnv(agent),
		"the broker container": buildCredentialProxyContainer(agent).Env,
	} {
		if value, count := envValueCount(env, testFindingsWriteStreamsEnv); count != 1 || value != want {
			t.Errorf("%s: %s = %q (x%d), want exactly the operator's %q", name, testFindingsWriteStreamsEnv, value, count, want)
		}
	}
}

func TestFindingsWriteStreamsTheAgentAndTheSandboxGetNoTable(t *testing.T) {
	agent := brokerPodAgent()
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: findingsWriteStreamsAttempt}
	agentSpec := buildPodTemplateSpec(agent, "c", "f", "s", "p", nil, renderOptions{imageVolumeSupported: true}).Spec
	shellSpec := buildShellSandboxStatefulSet(agent, "keys", "http://broker", "s").Spec.Template.Spec
	// agent-api-auth runs the broker's image beside the agent; it serves no
	// findings write and must never hold the table, also when a
	// spec.deployment.env entry tried to set it. Fail if the pod stops carrying
	// it, so the loop below can't pass on an empty pod.
	sawAgentAPIAuth := false
	for _, container := range agentSpec.Containers {
		if container.Name == agentAPIAuthContainerName {
			sawAgentAPIAuth = true
		}
	}
	if !sawAgentAPIAuth {
		t.Fatalf("the agent pod has no %q container to check", agentAPIAuthContainerName)
	}
	for pod, spec := range map[string]corev1.PodSpec{"agent": agentSpec, "shell sandbox": shellSpec} {
		for _, container := range append(append([]corev1.Container{}, spec.Containers...), spec.InitContainers...) {
			if value, count := envValueCount(container.Env, testFindingsWriteStreamsEnv); count != 0 {
				t.Errorf("%s container %q carries %s=%q", pod, container.Name, testFindingsWriteStreamsEnv, value)
			}
		}
	}
}
