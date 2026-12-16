/*
Copyright 2026 Google LLC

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
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// withMarkRelease sets this release, the marker release and one gate row's
// liveSince for a test, restoring all three after.
func withMarkRelease(t *testing.T, this, marker, row, liveSince string) {
	t.Helper()
	savedThis, savedMarker, savedGate, had := hermesCronThisRelease, hermesCronMarkerSince, hermesCronGates[row], false
	_, had = hermesCronGates[row]
	t.Cleanup(func() {
		hermesCronThisRelease, hermesCronMarkerSince = savedThis, savedMarker
		if had {
			hermesCronGates[row] = savedGate
		} else {
			delete(hermesCronGates, row)
		}
	})
	hermesCronThisRelease = func() string { return this }
	hermesCronMarkerSince = marker
	hermesCronGates[row] = hermesCronGate{replaced: true, liveSince: liveSince}
}

// A yielded job is marked only when the previous release both renders its row
// live and honours the mark, and only on an operator whose version is a release.
func TestHermesCronMarkedNeedsTheReleaseBeforeToCarryRowAndMarker(t *testing.T) {
	for _, tc := range []struct {
		name, this, marker, liveSince string
		want                          bool
	}{
		{"row and marker live in the release before", "0.70.0", "0.68.0", "0.69.0", true},
		{"both exactly the release before", "0.70.0", "0.69.0", "0.69.0", true},
		{"row new in this release", "0.70.0", "0.68.0", "0.70.0", false},
		{"marker new in this release", "0.70.0", "0.70.0", "0.60.0", false},
		{"no marker release yet", "0.70.0", "", "0.60.0", false},
		{"no liveSince on the row", "0.70.0", "0.60.0", "", false},
		{"an earlier major", "1.2.0", "0.90.0", "0.95.0", true},
		{"a dev build", "latest", "0.60.0", "0.61.0", false},
		{"a v prefix", "v0.70.0", "0.60.0", "0.61.0", false},
		{"an rc suffix", "0.70.0-rc1", "0.60.0", "0.61.0", false},
		{"a pinned digest", "sha256:0123abcd", "0.60.0", "0.61.0", false},
		{"a mirrored tag", "mirror-2026-12-16", "0.60.0", "0.61.0", false},
		{"two fields", "0.70", "0.60.0", "0.61.0", false},
		{"the first minor", "1.0.0", "0.60.0", "0.61.0", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			withMarkRelease(t, tc.this, tc.marker, "compliance-audit", tc.liveSince)
			got := hermesCronMarked([]string{"compliance-audit", "stall-watch"})
			if want := tc.want; slices.Contains(got, "compliance-audit") != want {
				t.Fatalf("marked %v, want compliance-audit marked = %v", got, want)
			}
			if slices.Contains(got, "stall-watch") {
				t.Fatalf("a row without liveSince was marked: %v", got)
			}
			if got == nil {
				t.Fatal("marked is nil; the ConfigMap would render mark: null")
			}
		})
	}
}

func TestHermesCronLiveRowProblems(t *testing.T) {
	live := []builtinSchedule{{Name: "compliance-audit"}}
	canary := []builtinSchedule{{Name: "compliance-audit", Canary: true}}
	for _, tc := range []struct {
		name, marker, liveSince string
		rows                    []builtinSchedule
		want                    string
	}{
		{"a canary is fine", "", "", canary, ""},
		{"no marker yet", "", "0.70.0", live, "no release honours the yield mark"},
		{"no liveSince", "0.60.0", "", live, "names no release"},
		{"live before the marker", "0.70.0", "0.65.0", live, "before 0.70.0 honours the yield mark"},
		{"live with the marker", "0.70.0", "0.70.0", live, ""},
		{"live after the marker", "0.70.0", "0.72.0", live, ""},
		{"a row name off the roster", "", "", []builtinSchedule{{Name: "not-a-hermes-job"}}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			withMarkRelease(t, "0.80.0", tc.marker, "compliance-audit", tc.liveSince)
			got := strings.Join(hermesCronLiveRowProblems(tc.rows), "\n")
			if (tc.want == "") != (got == "") || !strings.Contains(got, tc.want) {
				t.Fatalf("problems %q, want one containing %q", got, tc.want)
			}
		})
	}
	t.Run("a live row whose gate retires", func(t *testing.T) {
		if got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{{Name: "github-repo-watcher"}}), ""); !strings.Contains(got, "isn't a replaced one") {
			t.Fatalf("problems %q", got)
		}
	})
}

func TestHermesCronYieldConfigMapRendersMarkAndVersion(t *testing.T) {
	withMarkRelease(t, "0.70.0", "0.68.0", "compliance-audit", "0.69.0")
	cm, err := hermesCronYieldConfigMap(hermesCronAgent(hermesCronOff, 3), []string{"compliance-audit", "stall-watch"})
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]any
	if err := json.Unmarshal([]byte(cm.Data[hermesCronYieldKey]), &doc); err != nil {
		t.Fatal(err)
	}
	if doc["version"] != float64(1) || fmt.Sprint(doc["yield"]) != "[compliance-audit stall-watch]" || fmt.Sprint(doc["mark"]) != "[compliance-audit]" {
		t.Fatalf("yield list %v", doc)
	}
	hermesCronThisRelease = func() string { return "latest" }
	cm, _ = hermesCronYieldConfigMap(hermesCronAgent(hermesCronOff, 3), nil)
	if got := cm.Data[hermesCronYieldKey]; !strings.Contains(got, `"mark":[]`) || !strings.Contains(got, `"yield":[]`) {
		t.Fatalf("empty lists must render as [], never null: %s", got)
	}
}

const gaugeExposition = `# HELP kubeagents_chat_messages_inbound_total x
kubeagents_chat_messages_inbound_total{platform="slack"} 3
# TYPE kubeagents_hermes_cron_jobs gauge
kubeagents_hermes_cron_jobs{state="paused"} 2
kubeagents_hermes_cron_jobs{state="running"} 5
kubeagents_hermes_cron_jobs{state="yield_unreadable"} 0
kubeagents_hermes_cron_jobs{state="yielded"} 7
`

func TestParseHermesCronGauge(t *testing.T) {
	got, err := parseHermesCronGauge(strings.NewReader(gaugeExposition))
	if err != nil || *got != (hermesCronGauge{Counted: true, Running: 5, Yielded: 7, Paused: 2}) {
		t.Fatalf("gauge %+v, %v", got, err)
	}
	// A job store the agent couldn't read: no counts, the flag still read.
	got, err = parseHermesCronGauge(strings.NewReader("kubeagents_hermes_cron_jobs{state=\"yield_unreadable\"} 1\n"))
	if err != nil || got.Counted || !got.YieldUnreadable {
		t.Fatalf("gauge %+v, %v", got, err)
	}
	for name, body := range map[string]string{
		"an image without the gauge": "kubeagents_chat_messages_inbound_total{platform=\"slack\"} 3\n",
		"a sample it doesn't read":   "kubeagents_hermes_cron_jobs{state=\"running\",job=\"x\"} 1\nkubeagents_hermes_cron_jobs{state=\"yield_unreadable\"} 0\n",
		"a negative or float sample": "kubeagents_hermes_cron_jobs{state=\"running\"} -1\nkubeagents_hermes_cron_jobs{state=\"yield_unreadable\"} 0\n",
	} {
		if g, err := parseHermesCronGauge(strings.NewReader(body)); err == nil {
			t.Errorf("%s: read %+v, want missing", name, g)
		}
	}
}

// The operator reads the gauge by scraping the gateway pod: Ready, on its pod
// IP and the platform agent container's chat metrics port. A pod that isn't
// Ready, or none, reads as missing (nil), never as zero.
func TestScrapeHermesCronGaugeReadsOnlyAReadyGatewayPod(t *testing.T) {
	served := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		served++
		_, _ = w.Write([]byte(gaugeExposition))
	}))
	t.Cleanup(srv.Close)
	host, portText, _ := net.SplitHostPort(strings.TrimPrefix(srv.URL, "http://"))
	port, _ := strconv.Atoi(portText)
	agent := hermesCronAgent(hermesCronOff, 3)
	pod := func(ready bool) *corev1.Pod {
		return &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: "gw", Namespace: agent.Namespace, Labels: gatewayPodSelector(agent)},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: platformAgentContainerName,
				Ports: []corev1.ContainerPort{{Name: chatMetricsPortName, ContainerPort: int32(port)}}}}}, // #nosec G115 -- a test server's port
			Status: corev1.PodStatus{PodIP: host, ContainerStatuses: []corev1.ContainerStatus{{Name: platformAgentContainerName, Ready: ready}}},
		}
	}
	scheme := setupScheme()
	for _, tc := range []struct {
		name string
		pods []client.Object
		want *hermesCronGauge
	}{
		{"a Ready pod", []client.Object{pod(true)}, &hermesCronGauge{Counted: true, Running: 5, Yielded: 7, Paused: 2}},
		{"a pod that isn't Ready", []client.Object{pod(false)}, nil},
		{"no pod", nil, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			served = 0
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(tc.pods...).Build()
			r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
			got, why := r.scrapeHermesCronGauge(context.Background(), agent)
			if (got == nil) != (tc.want == nil) || (got != nil && *got != *tc.want) {
				t.Fatalf("gauge %+v (%s), want %+v", got, why, tc.want)
			}
			if tc.want == nil && (served != 0 || why == "") {
				t.Fatalf("missing must say why without a scrape: served %d, why %q", served, why)
			}
		})
	}
}

// remaining: the larger of the agent's running and paused jobs and the
// operator's roster jobs not yielded; unset when neither can say it is
// non-zero; the gauge read only while the switch is in effect, through
// HermesCronGauge; a list the agent can't read is YieldUnreadable.
func TestReconcileHermesCronRemainingAndYieldUnreadable(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit", "stall-watch"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)

	agent := hermesCronAgent(hermesCronOff, 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(
		ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), ownedBuiltin(agent, "stall-watch", "helpers", false), agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	rec := record.NewFakeRecorder(16)
	var gauge *hermesCronGauge
	reads := 0
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit"), liveRow("stall-watch")}
		},
		HermesCronGauge: func(context.Context, *agentv1alpha1.PlatformAgent) (*hermesCronGauge, string) {
			reads++
			if gauge == nil {
				return nil, "no Ready gateway pod"
			}
			return gauge, ""
		}}
	pass := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		r.hermesCronGauges = nil // a fresh reading each pass
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileHermesCron(ctx, got, "img:1"); err != nil {
			t.Fatal(err)
		}
		return got
	}

	// In effect, both jobs yield; the agent can't be read: the operator's count
	// is zero, so remaining can't be told.
	got := pass()
	if !hermesCronInEffect(got) || got.Status.HermesCron.Remaining != nil || reads != 1 {
		t.Fatalf("in effect, no gauge: remaining %v, reads %d", got.Status.HermesCron.Remaining, reads)
	}
	// The agent counts a person's two running jobs and one paused.
	gauge = &hermesCronGauge{Counted: true, Running: 2, Yielded: 2, Paused: 1}
	if got = pass(); got.Status.HermesCron.Remaining == nil || *got.Status.HermesCron.Remaining != 3 {
		t.Fatalf("remaining %v, want 3", got.Status.HermesCron.Remaining)
	}
	// The agent can't read its list.
	gauge = &hermesCronGauge{Counted: true, YieldUnreadable: true}
	got = pass()
	cond := apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != reasonHermesCronYieldUnreadable {
		t.Fatalf("condition %+v, want False YieldUnreadable", cond)
	}
	if ev := strings.Join(drainEvents(rec), "\n"); !strings.Contains(ev, reasonHermesCronYieldUnreadable) {
		t.Fatalf("no YieldUnreadable event: %q", ev)
	}
	// Enabled: nothing yields, the gauge isn't read, and the operator's count
	// (both jobs) stands.
	reads = 0
	got.Spec.Schedules.HermesCron = "Enabled"
	if err := cl.Update(ctx, got); err != nil {
		t.Fatal(err)
	}
	if got = pass(); got.Status.HermesCron.Remaining == nil || *got.Status.HermesCron.Remaining != 2 || reads != 0 {
		t.Fatalf("not in effect: remaining %v, reads %d; want 2 and no read", got.Status.HermesCron.Remaining, reads)
	}
}

func TestHermesCronRemaining(t *testing.T) {
	saved := hermesCronRoster
	t.Cleanup(func() { hermesCronRoster = saved })
	hermesCronRoster = []string{"a", "b", hermesCronTickJob}
	value := func(p *int32) string {
		if p == nil {
			return "unset"
		}
		return strconv.Itoa(int(*p))
	}
	for _, tc := range []struct {
		name  string
		yield []string
		gauge *hermesCronGauge
		want  string
	}{
		{"nothing yields, no gauge: the roster, the tick aside", nil, nil, "2"},
		{"all yield, no gauge: can't tell", []string{"a", "b"}, nil, "unset"},
		{"all yield, a gauge that couldn't count: can't tell", []string{"a", "b"}, &hermesCronGauge{YieldUnreadable: true}, "unset"},
		{"all yield, the agent's running and paused", []string{"a", "b"}, &hermesCronGauge{Counted: true, Running: 1, Paused: 2, Yielded: 9}, "3"},
		{"all yield, the agent counts none", []string{"a", "b"}, &hermesCronGauge{Counted: true}, "0"},
		{"the larger of the two", []string{"a"}, &hermesCronGauge{Counted: true}, "1"},
	} {
		if got := value(hermesCronRemaining(tc.yield, tc.gauge)); got != tc.want {
			t.Errorf("%s: remaining %s, want %s", tc.name, got, tc.want)
		}
	}
}
