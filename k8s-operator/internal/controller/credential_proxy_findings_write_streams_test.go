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
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"
	"strconv"
	"strings"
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
	// it, so the loop below can't pass on an empty pod. It runs as a native
	// sidecar, so it is among the init containers.
	sawAgentAPIAuth := false
	for _, container := range append(append([]corev1.Container{}, agentSpec.Containers...), agentSpec.InitContainers...) {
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

func TestFindingsWriteStreamsTableDropsASurfacedMarkBesideASource(t *testing.T) {
	// The broker cannot hold a mark to a row's source (it forwards no source
	// parameter), so it refuses such a mark; the operator renders no such row.
	got := findingsWriteStreamsTable([]builtinSchedule{
		{Name: "weekly-review", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"surfaced"}, Publisher: "weekly-review", Source: "inventory"}},
		{Name: testNudgeStream, FindingsQueue: nudgeQueueRow()},
	})
	wantFindingsWriteTable(t, got, map[string]any{
		testNudgeStream: map[string]any{
			"verbs":       []any{"surfaced", "expire-snoozes"},
			"publisher":   "nudge",
			"source":      "",
			"checkFamily": "",
		},
	})
}

func TestFindingsWriteStreamsTableGivesTheExpiryOnlyToARowWithNoSource(t *testing.T) {
	// The snooze expiry changes rows of each source: "Only the row of the
	// nudge gets it", and the row of the nudge names no source. A row that
	// names a source and asks for the expiry is dropped alone.
	got := findingsWriteStreamsTable([]builtinSchedule{
		{Name: "weekly-review", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"expire-snoozes"}, Publisher: "weekly-review", Source: "inventory"}},
		{Name: testNudgeStream, FindingsQueue: nudgeQueueRow()},
	})
	wantFindingsWriteTable(t, got, map[string]any{
		testNudgeStream: map[string]any{
			"verbs":       []any{"surfaced", "expire-snoozes"},
			"publisher":   "nudge",
			"source":      "",
			"checkFamily": "",
		},
	})
	if findingsWriteStreamsRowValid("weekly-review", &builtinFindingsQueueRow{Verbs: []string{"expire-snoozes"}, Publisher: "weekly-review", Source: "inventory"}) {
		t.Error("a row that names a source and the snooze expiry passes the row check")
	}
}

func TestFindingsWriteStreamsTableDropsBothRowsThatNameOnePublisher(t *testing.T) {
	// "A stream acts only as the publisher that its own row names": two rows
	// that name one publisher are both dropped, in either order, and a row
	// with a publisher of its own keeps its entry.
	nudge := builtinSchedule{Name: testNudgeStream, FindingsQueue: nudgeQueueRow()}
	second := builtinSchedule{Name: "weekly-review", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"surfaced"}, Publisher: "nudge"}}
	own := builtinSchedule{Name: "inventory-sweep", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"surfaced"}, Publisher: "inventory-sweep"}}
	want := map[string]any{
		"inventory-sweep": map[string]any{
			"verbs":       []any{"surfaced"},
			"publisher":   "inventory-sweep",
			"source":      "",
			"checkFamily": "",
		},
	}
	for name, rows := range map[string][]builtinSchedule{
		"the nudge first":  {nudge, second, own},
		"the nudge second": {second, own, nudge},
	} {
		t.Run(name, func(t *testing.T) {
			wantFindingsWriteTable(t, findingsWriteStreamsTable(rows), want)
		})
	}
}

func TestFindingsWriteStreamsTableDropsARowTheBrokerWouldNotRead(t *testing.T) {
	// The broker reads a table with one row it cannot read as no table at
	// all, so the operator drops such a row alone and keeps the others.
	bad := map[string]builtinSchedule{
		"a stream with a capital":   {Name: "Findings-nudge", FindingsQueue: nudgeQueueRow()},
		"a stream over 63":          {Name: "a" + strings.Repeat("b", 63), FindingsQueue: nudgeQueueRow()},
		"a stream ending in a dash": {Name: "nudge-", FindingsQueue: nudgeQueueRow()},
		"a verb of no route":        {Name: "weekly-review", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"surfaced", "register"}, Publisher: "nudge"}},
		"a verb twice":              {Name: "weekly-review", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"surfaced", "surfaced"}, Publisher: "nudge"}},
		"no publisher":              {Name: "weekly-review", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"surfaced"}}},
		"a publisher with a slash":  {Name: "weekly-review", FindingsQueue: &builtinFindingsQueueRow{Verbs: []string{"surfaced"}, Publisher: "a/b"}},
	}
	for name, row := range bad {
		t.Run(name, func(t *testing.T) {
			got := findingsWriteStreamsTable([]builtinSchedule{row, {Name: testNudgeStream, FindingsQueue: nudgeQueueRow()}})
			rows := findingsWriteTable(t, got)["rows"].(map[string]any)
			if _, ok := rows[row.Name]; ok || len(rows) != 1 {
				t.Errorf("table of streams = %s, want the nudge's row alone", got)
			}
		})
	}
}

func TestFindingsWriteStreamsEveryBuiltinRowWithVerbsRenders(t *testing.T) {
	// A shipped row that declares queue verbs must render: a row the
	// validation drops would give its stream no write with no other sign.
	for _, agent := range []*agentv1alpha1.PlatformAgent{brokerPodAgent(), brokerPodAgentWithTeams()} {
		for _, row := range builtinSchedules(agent) {
			queue := row.FindingsQueue
			if queue == nil || len(queue.Verbs) == 0 || row.Canary || strings.HasSuffix(row.Name, builtinCanarySuffix) {
				continue
			}
			if !findingsWriteStreamsRowValid(row.Name, queue) {
				t.Errorf("built-in row %q declares queue verbs the broker would not read", row.Name)
			}
		}
	}
}

func TestFindingsWriteStreamsRowRulesAreTheBrokers(t *testing.T) {
	// The validation's constants are the broker's parser's, read from its source.
	source, err := os.ReadFile(filepath.Join("..", "..", "..", "agents", "platform", "scripts", "credential_proxy.py"))
	if err != nil {
		t.Fatalf("read the broker's source: %v", err)
	}
	text := string(source)
	for name, want := range map[string]string{
		`_REPORT_AUDIT_ID = r"`:                  findingsWriteStreamRE.String()[1 : len(findingsWriteStreamRE.String())-1],
		`_FINDINGS_PUBLISHER = r"`:               findingsWritePublisherRE.String()[1 : len(findingsWritePublisherRE.String())-1],
		`UNATTENDED_WRITE_SCHEDULE_NAME_MAX = `:  strconv.Itoa(findingsWriteStreamNameMax),
		`FINDINGS_WRITE_VERB_SURFACED = "`:       findingsWriteVerbSurfaced,
		`FINDINGS_WRITE_VERB_EXPIRE_SNOOZES = "`: findingsWriteVerbExpireSnoozes,
	} {
		line := regexp.MustCompile(`(?m)^` + regexp.QuoteMeta(name) + `([^"\n]*)`).FindStringSubmatch(text)
		if line == nil || line[1] != want {
			t.Errorf("credential_proxy.py %s... = %v, the operator holds %q", name, line, want)
		}
	}
	columns := regexp.MustCompile(`(?m)^FINDINGS_WRITE_STREAMS_COLUMNS = frozenset\(\{([^}]*)\}\)`).FindStringSubmatch(text)
	if columns == nil {
		t.Fatalf("credential_proxy.py has no FINDINGS_WRITE_STREAMS_COLUMNS")
	}
	var got []string
	for _, part := range strings.Split(columns[1], ",") {
		got = append(got, strings.Trim(strings.TrimSpace(part), `"`))
	}
	sort.Strings(got)
	if want := []string{"checkFamily", "publisher", "source", "verbs"}; !reflect.DeepEqual(got, want) {
		t.Errorf("the broker's columns are %v, the operator renders %v", got, want)
	}
}

func TestFindingsWriteStreamsTheExecTierGetsNoTable(t *testing.T) {
	agent := brokerPodAgent()
	broker := buildCredentialProxyDeployment(agent, "hash")
	if _, count := envValueCount(broker.Spec.Template.Spec.Containers[0].Env, testFindingsWriteStreamsEnv); count != 1 {
		t.Fatalf("the broker carries %s %d times, want once", testFindingsWriteStreamsEnv, count)
	}
	exec := buildCredentialProxyExecTierDeployment(agent, broker.DeepCopy())
	for _, container := range append(append([]corev1.Container{}, exec.Spec.Template.Spec.Containers...), exec.Spec.Template.Spec.InitContainers...) {
		if value, count := envValueCount(container.Env, testFindingsWriteStreamsEnv); count != 0 {
			t.Errorf("exec-tier container %q carries %s=%q", container.Name, testFindingsWriteStreamsEnv, value)
		}
	}
}
