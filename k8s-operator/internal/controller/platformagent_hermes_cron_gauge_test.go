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
	"errors"
	"fmt"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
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
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/yaml"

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
		{"a new major", "1.0.0", "0.60.0", "0.61.0", true},
		{"a patch liveSince is not a release a row goes live in", "0.70.0", "0.60.0", "0.69.3", false},
		{"a patch of this release", "0.70.2", "0.68.0", "0.69.0", true},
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
	live := []builtinSchedule{{Name: "compliance-audit", ReplacesHermes: true}}
	canary := []builtinSchedule{{Name: "compliance-audit", Canary: true}}
	for _, tc := range []struct {
		name, marker, liveSince string
		rows                    []builtinSchedule
		want                    string
	}{
		{"a canary is fine", "", "", canary, ""},
		{"no marker yet", "", "0.70.0", live, "honours the yield mark yet"},
		{"a marker at a new major, a row live before it", "1.0.0", "0.95.0", live, "before 1.0.0 honours the yield mark"},
		{"a patch liveSince", "0.60.0", "0.69.3", live, "names no release"},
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
		if got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{{Name: "github-repo-watcher", ReplacesHermes: true}}), ""); !strings.Contains(got, "isn't a replaced one") {
			t.Fatalf("problems %q", got)
		}
	})
}

func TestHermesCronYieldConfigMapRendersMarkAndVersion(t *testing.T) {
	withMarkRelease(t, "0.70.0", "0.68.0", "compliance-audit", "0.69.0")
	cm, err := hermesCronYieldConfigMap(hermesCronAgent(hermesCronOff, 3), []string{"compliance-audit", "stall-watch"}, nil, nil)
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
	cm, _ = hermesCronYieldConfigMap(hermesCronAgent(hermesCronOff, 3), nil, nil, nil)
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
	passImage := func(image string) *agentv1alpha1.PlatformAgent {
		t.Helper()
		r.hermesCronGauges = nil // a fresh reading each pass
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileHermesCron(ctx, got, image); err != nil {
			t.Fatal(err)
		}
		return got
	}
	pass := func() *agentv1alpha1.PlatformAgent { t.Helper(); return passImage(hermesCronTestImage()) }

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
	// An overridden agent image while the list is still unreadable: the
	// override is the condition (it empties the list), not the reader.
	got = passImage("registry.example/custom/platform-agent:mine")
	if cond = apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType); cond == nil || cond.Reason != reasonHermesCronImagesOverridden || strings.Contains(cond.Message, "it should yield") {
		t.Fatalf("overridden and unreadable: condition %+v", cond)
	}
	if ev := strings.Join(drainEvents(rec), "\n"); !strings.Contains(ev, reasonHermesCronImagesOverridden) {
		t.Fatalf("no ImagesOverridden event: %q", ev)
	}
	// Every replacement lost while the list is unreadable: nothing is listed,
	// so the message names no jobs it should yield.
	for _, name := range []string{"compliance-audit", "stall-watch"} {
		s := &agentv1alpha1.AgentSchedule{}
		if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, s); err != nil {
			t.Fatal(err)
		}
		s.Spec.Suspend = true
		if err := cl.Update(ctx, s); err != nil {
			t.Fatal(err)
		}
	}
	got = pass()
	if cond = apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType); cond == nil || cond.Reason != reasonHermesCronYieldUnreadable || strings.Contains(cond.Message, "it should yield") || !strings.Contains(cond.Message, "stall-watch") {
		t.Fatalf("all lost and unreadable: condition %+v", cond)
	}
	drainEvents(rec)
	for _, name := range []string{"compliance-audit", "stall-watch"} {
		s := &agentv1alpha1.AgentSchedule{}
		if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: name}, s); err != nil {
			t.Fatal(err)
		}
		s.Spec.Suspend = false
		if err := cl.Update(ctx, s); err != nil {
			t.Fatal(err)
		}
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
		if got := value(hermesCronRemaining(tc.yield, tc.gauge, 0)); got != tc.want {
			t.Errorf("%s: remaining %s, want %s", tc.name, got, tc.want)
		}
	}
}

// The release comes from OPERATOR_IMAGE's tag only when the run claims' check
// confirms it is the image the operator's own pod runs, and is a strict X.Y.Z.
func TestHermesCronThisReleaseComesFromTheVerifiedOperatorImage(t *testing.T) {
	saved := runningOperatorImageRef()
	t.Cleanup(func() { SetRunningOperatorImage(saved) })
	for _, tc := range []struct {
		name, env, running, want string
	}{
		{"the chart's tag, running", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "0.70.0"},
		{"a digest beside the tag", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0@sha256:abc", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0@sha256:abc", "0.70.0"},
		{"a mirrored install, both rewritten", "mirror.example.com/team/kube-agents/k8s-operator:0.70.0", "mirror.example.com/team/kube-agents/k8s-operator:0.70.0", "0.70.0"},
		{"a custom tag", "ghcr.io/gke-labs/kube-agents/k8s-operator:my-build", "ghcr.io/gke-labs/kube-agents/k8s-operator:my-build", ""},
		{"latest", "ghcr.io/gke-labs/kube-agents/k8s-operator:latest", "ghcr.io/gke-labs/kube-agents/k8s-operator:latest", ""},
		{"an env left behind by an image bump", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.69.0", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", ""},
		{"the env on the default registry, the pod on a mirror", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "mirror.example.com/team/kube-agents/k8s-operator:0.70.0", ""},
		{"pinned by digest alone", "ghcr.io/gke-labs/kube-agents/k8s-operator@sha256:abc", "ghcr.io/gke-labs/kube-agents/k8s-operator@sha256:abc", ""},
		{"the pod's image unread", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "", ""},
		{"unset", "", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(operatorImageEnvVar, tc.env)
			SetRunningOperatorImage(tc.running)
			got := hermesCronThisRelease()
			if _, _, _, ok := hermesCronRelease(got); got != tc.want || (got != "" && !ok) {
				t.Fatalf("this release %q, want %q", got, tc.want)
			}
		})
	}
	// End to end from the real source: the chart's tag marks a row live in the
	// release before; a custom tag marks nothing.
	savedMarker, savedGate := hermesCronMarkerSince, hermesCronGates["compliance-audit"]
	t.Cleanup(func() { hermesCronMarkerSince, hermesCronGates["compliance-audit"] = savedMarker, savedGate })
	hermesCronMarkerSince = "0.68.0"
	hermesCronGates["compliance-audit"] = hermesCronGate{replaced: true, liveSince: "0.69.0"}
	image := "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0"
	t.Setenv(operatorImageEnvVar, image)
	SetRunningOperatorImage(image)
	if got := hermesCronMarked([]string{"compliance-audit"}); !slices.Equal(got, []string{"compliance-audit"}) {
		t.Fatalf("from the verified 0.70.0 image: marked %v", got)
	}
	custom := "ghcr.io/gke-labs/kube-agents/k8s-operator:my-build"
	t.Setenv(operatorImageEnvVar, custom)
	SetRunningOperatorImage(custom)
	if got := hermesCronMarked([]string{"compliance-audit"}); len(got) != 0 {
		t.Fatalf("from a custom tag: marked %v", got)
	}
}

// The scrape follows no redirect: a 302 from the agent's listener to anywhere
// else reads as missing, and the target is never fetched.
func TestScrapeHermesCronGaugeFollowsNoRedirect(t *testing.T) {
	elsewhere := 0
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		elsewhere++
		_, _ = w.Write([]byte(gaugeExposition))
	}))
	t.Cleanup(target.Close)
	agentSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+"/metrics", http.StatusFound)
	}))
	t.Cleanup(agentSrv.Close)
	host, portText, _ := net.SplitHostPort(strings.TrimPrefix(agentSrv.URL, "http://"))
	port, _ := strconv.Atoi(portText)
	agent := hermesCronAgent(hermesCronOff, 3)
	p := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "gw", Namespace: agent.Namespace, Labels: gatewayPodSelector(agent)},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: platformAgentContainerName,
			Ports: []corev1.ContainerPort{{Name: chatMetricsPortName, ContainerPort: int32(port)}}}}}, // #nosec G115 -- a test server's port
		Status: corev1.PodStatus{PodIP: host, ContainerStatuses: []corev1.ContainerStatus{{Name: platformAgentContainerName, Ready: true}}},
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(p).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	if got, why := r.scrapeHermesCronGauge(context.Background(), agent); got != nil || elsewhere != 0 || !strings.Contains(why, "status 302") {
		t.Fatalf("gauge %+v (%s), target fetched %d times; want missing and no fetch", got, why, elsewhere)
	}
}

func TestParseHermesCronGaugeSkipsLongLinesAndClamps(t *testing.T) {
	body := "other_family{x=\"" + strings.Repeat("a", 200<<10) + "\"} 1\n" +
		"kubeagents_hermes_cron_jobs{state=\"running\"} 99999999999999999999\n" +
		"kubeagents_hermes_cron_jobs{state=\"paused\"} 9223372036854775807\n" +
		"kubeagents_hermes_cron_jobs{state=\"yielded\"} 0\n" +
		"kubeagents_hermes_cron_jobs{state=\"yield_unreadable\"} 0"
	got, err := parseHermesCronGauge(strings.NewReader(body))
	if err != nil || !got.Counted || got.Running != math.MaxInt32 || got.Paused != math.MaxInt32 {
		t.Fatalf("gauge %+v, %v", got, err)
	}
	if n := hermesCronRemaining([]string{"compliance-audit"}, got, 0); n == nil || *n != math.MaxInt32 {
		t.Fatalf("remaining %v, want clamped to MaxInt32, never wrapped", n)
	}
}

func TestHermesCronGaugeCacheIsKeyedByUIDAndForgotten(t *testing.T) {
	reads := 0
	r := &PlatformAgentReconciler{HermesCronGauge: func(context.Context, *agentv1alpha1.PlatformAgent) (*hermesCronGauge, string) {
		reads++
		return &hermesCronGauge{Counted: true, Running: int64(reads)}, ""
	}}
	agent := hermesCronAgent(hermesCronOff, 3)
	r.hermesCronGaugeOf(context.Background(), agent)
	r.hermesCronGaugeOf(context.Background(), agent)
	again := agent.DeepCopy()
	again.UID = "recreated"
	if g, _ := r.hermesCronGaugeOf(context.Background(), again); reads != 2 || g.Running != 2 {
		t.Fatalf("a CR made again under the same name read the cached count (reads %d)", reads)
	}
	r.forgetHermesCronGauge(agent)
	if _, ok := r.hermesCronGauges[hermesCronGaugeKey(agent)]; ok {
		t.Fatal("the deleted CR's reading was kept")
	}
}

// crdWithoutHermesCronRemainingDir is the CRD directory with only
// status.hermesCron.remaining removed: the CRD #9843's release ships.
func crdWithoutHermesCronRemainingDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	files, err := os.ReadDir(envtestCRDDir)
	if err != nil {
		t.Fatal(err)
	}
	for _, file := range files {
		raw, err := os.ReadFile(filepath.Join(envtestCRDDir, file.Name()))
		if err != nil {
			t.Fatal(err)
		}
		if file.Name() == platformAgentCRDFile {
			doc := parseCRD(t, raw)
			for _, version := range doc["spec"].(map[string]any)["versions"].([]any) {
				status := version.(map[string]any)["schema"].(map[string]any)["openAPIV3Schema"].(map[string]any)["properties"].(map[string]any)["status"].(map[string]any)["properties"].(map[string]any)
				block := status["hermesCron"].(map[string]any)["properties"].(map[string]any)
				if _, ok := block["remaining"]; !ok {
					t.Fatal("this release's CRD has no status.hermesCron.remaining; the fixture would not be a skew")
				}
				delete(block, "remaining")
			}
			if raw, err = yaml.Marshal(doc); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(dir, file.Name()), raw, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

// Against #9843's CRD, which stores status.hermesCron but not remaining, the
// rest of the block is still written: remaining alone is left out after the
// first echo, and a changed lastImage goes through.
func TestACRDWithoutRemainingStillGetsTheRestOfTheBlockEnvtest(t *testing.T) {
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdWithoutHermesCronRemainingDir(t))
	cl, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	agent := hermesCronAgent("", 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ClusterName: "c", Location: "l", ProjectID: "p"}
	mustCreate(ctx, t, cl, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}})
	agent.UID = ""
	mustCreate(ctx, t, cl, agent)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(4),
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule { return nil }}
	pass := func(image string) *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileHermesCron(ctx, got, image); err != nil {
			t.Fatal(err)
		}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		return got
	}
	first := pass(hermesCronTestImage())
	if first.Status.HermesCron == nil || first.Status.HermesCron.LastImage != hermesCronTestImage() || first.Status.HermesCron.Remaining != nil {
		t.Fatalf("first pass stored %+v; want lastImage kept and remaining pruned", first.Status.HermesCron)
	}
	if !r.hermesCronRemainingPruned(first) || r.hermesCronPruned(first) {
		t.Fatal("the echo should record remaining as pruned, not the whole block")
	}
	if second := pass("img:2"); second.Status.HermesCron == nil || second.Status.HermesCron.LastImage != "img:2" {
		t.Fatalf("second pass stored %+v; lastImage stalled behind the pruned remaining", second.Status.HermesCron)
	}
}

// Two faults at once (the agent can't read its list, and the list can't be
// written) settle on YieldNotApplied, and its Warning fires once, not a pass.
func TestTwoHermesCronFaultsWarnOnce(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	agent := hermesCronAgent(hermesCronOff, 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	scheme := setupScheme()
	failWrites := false
	cl := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(withFailingConfigMapPatch(fakeServerSideApplyInterceptors(), &failWrites)).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit")}
		},
		HermesCronGauge: func(context.Context, *agentv1alpha1.PlatformAgent) (*hermesCronGauge, string) {
			return &hermesCronGauge{Counted: true, YieldUnreadable: true}, ""
		}}
	pass := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileHermesCron(ctx, got, hermesCronTestImage()); err != nil {
			t.Fatal(err)
		}
		return got
	}
	pass() // takes effect (YieldUnreadable, warned)
	drainEvents(rec)
	failWrites = true
	for i := 0; i < 3; i++ {
		got := pass()
		if c := apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType); c == nil || c.Reason != reasonHermesCronYieldNotApplied {
			t.Fatalf("pass %d: condition %+v, want YieldNotApplied", i, c)
		}
	}
	events := drainEvents(rec)
	if len(events) != 1 || !strings.Contains(events[0], reasonHermesCronYieldNotApplied) {
		t.Fatalf("events over three passes with both faults: %q, want one YieldNotApplied", events)
	}
}

// withFailingConfigMapPatch wraps funcs so a ConfigMap patch fails while *fail.
func withFailingConfigMapPatch(funcs interceptor.Funcs, fail *bool) interceptor.Funcs {
	inner := funcs.Patch
	funcs.Patch = func(ctx context.Context, c client.WithWatch, o client.Object, p client.Patch, opts ...client.PatchOption) error {
		if _, ok := o.(*corev1.ConfigMap); ok && *fail {
			return errors.New("injected: the API server refused the patch")
		}
		if inner != nil {
			return inner(ctx, c, o, p, opts...)
		}
		return c.Patch(ctx, o, p, opts...)
	}
	return funcs
}

// Only a row that sets ReplacesHermes replaces the Hermes job of its name, in
// the release gate, the yield and the table rule alike: a live store-only row
// (dev-9's A/B compliance row) never stands a posting job down.
func TestOnlyAReplacingRowStandsTheHermesJobDown(t *testing.T) {
	saved := hermesCronGates["compliance-audit"]
	t.Cleanup(func() { hermesCronGates["compliance-audit"] = saved })
	agent := hermesCronAgent(hermesCronOff, 3)
	storeOnly := builtinSchedule{Name: "compliance-audit"}
	replacing := builtinSchedule{Name: "compliance-audit", ReplacesHermes: true}
	schedules := map[string]*agentv1alpha1.AgentSchedule{"compliance-audit": ownedBuiltin(agent, "compliance-audit", "fleet-audit", false)}
	for _, tc := range []struct {
		name      string
		row       builtinSchedule
		yields    bool
		gateMet   bool
		liveSince string
		problem   string
	}{
		{"a store-only row", storeOnly, false, false, "", ""},
		{"a store-only row whose gate names a liveSince", storeOnly, false, false, "0.70.0", "doesn't set ReplacesHermes"},
		{"a replacing row", replacing, true, true, "", "names no release"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			hermesCronGates["compliance-audit"] = hermesCronGate{replaced: true, liveSince: tc.liveSince}
			yield, _ := hermesCronYield(agent, []builtinSchedule{tc.row}, schedules)
			if got := slices.Contains(yield, "compliance-audit"); got != tc.yields {
				t.Errorf("yields %v, want %v", got, tc.yields)
			}
			unmet := hermesCronUnmetInRelease([]builtinSchedule{tc.row}, []string{"compliance-audit"})
			if got := !slices.Contains(unmet, "compliance-audit"); got != tc.gateMet {
				t.Errorf("gate met %v, want %v (unmet %v)", got, tc.gateMet, unmet)
			}
			got := strings.Join(hermesCronLiveRowProblems([]builtinSchedule{tc.row}), "\n")
			if (tc.problem == "") != (got == "") || !strings.Contains(got, tc.problem) {
				t.Errorf("table rule %q, want one containing %q", got, tc.problem)
			}
		})
	}
}

// hermesCronTestImage is the agent image this operator ships, derived from the
// test environment's OPERATOR_IMAGE (runClaimsTestEnv), so the off-switch's
// image check passes; tests of the check itself pass other images.
func hermesCronTestImage() string {
	return deriveAgentImageFromOperator(os.Getenv(operatorImageEnvVar))
}

// The off-switch holds only for the agent image this operator ships, derived
// from the verified OPERATOR_IMAGE: a mirrored install whose chart rewrote both
// passes; an older pinned tag, a custom image or an unverifiable operator image
// fails.
func TestHermesCronAgentImageVerified(t *testing.T) {
	saved := runningOperatorImageRef()
	t.Cleanup(func() { SetRunningOperatorImage(saved) })
	for _, tc := range []struct {
		name, operator, running, agent string
		want                           bool
	}{
		{"the derived image", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/platform-agent:0.70.0", true},
		{"a mirrored install", "mirror.example.com/team/kube-agents/k8s-operator:0.70.0", "mirror.example.com/team/kube-agents/k8s-operator:0.70.0", "mirror.example.com/team/kube-agents/platform-agent:0.70.0", true},
		{"an older agent tag pinned", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/platform-agent:0.65.0", false},
		{"a custom agent image", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "example.com/me/agent:dev", false},
		{"the mirror's agent on the default registry", "mirror.example.com/team/kube-agents/k8s-operator:0.70.0", "mirror.example.com/team/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/platform-agent:0.70.0", false},
		{"an operator image left behind", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.69.0", "ghcr.io/gke-labs/kube-agents/k8s-operator:0.70.0", "ghcr.io/gke-labs/kube-agents/platform-agent:0.69.0", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv(operatorImageEnvVar, tc.operator)
			SetRunningOperatorImage(tc.running)
			if got, why := hermesCronAgentImageVerified(tc.agent); got != tc.want || (!got && why == "") {
				t.Fatalf("verified %v (%q), want %v", got, why, tc.want)
			}
		})
	}
}

// An override before Off takes effect refuses it; one that appears after
// empties the yield list (every job back on Hermes, none twice, none nowhere)
// and turns the condition to ImagesOverridden with a Warning, until the image
// is the operator's again.
func TestReconcileHermesCronAgentImageOverride(t *testing.T) {
	ctx := context.Background()
	savedRoster, savedMig := hermesCronRoster, hermesCronMigrationInRelease
	t.Cleanup(func() { hermesCronRoster, hermesCronMigrationInRelease = savedRoster, savedMig })
	hermesCronRoster, hermesCronMigrationInRelease = []string{"compliance-audit"}, true
	runClaimsTestEnv(t, runClaimsTestOperator)
	agent := hermesCronAgent(hermesCronOff, 0)
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{RunClaims: ptr.To(true)}}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(ownedBuiltin(agent, "compliance-audit", "fleet-audit", false), agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	rec := record.NewFakeRecorder(16)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: rec,
		BuiltinSchedules: func(*agentv1alpha1.PlatformAgent) []builtinSchedule {
			return []builtinSchedule{liveRow("compliance-audit")}
		},
		HermesCronGauge: func(context.Context, *agentv1alpha1.PlatformAgent) (*hermesCronGauge, string) { return nil, "none" }}
	pass := func(image string) (*agentv1alpha1.PlatformAgent, *metav1.Condition) {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileHermesCron(ctx, got, image); err != nil {
			t.Fatal(err)
		}
		return got, apimeta.FindStatusCondition(got.Status.Conditions, hermesCronConditionType)
	}
	yieldDoc := func() string {
		t.Helper()
		cm := &corev1.ConfigMap{}
		if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: hermesCronYieldConfigMapName(agent)}, cm); err != nil {
			t.Fatal(err)
		}
		return cm.Data[hermesCronYieldKey]
	}
	pinned := "ghcr.io/gke-labs/kube-agents/platform-agent:0.40.0"
	got, cond := pass(pinned)
	if hermesCronInEffect(got) || cond == nil || cond.Reason != reasonHermesCronInstallNotReady || !strings.Contains(cond.Message, pinned) {
		t.Fatalf("an override before Off: in effect %v, condition %+v; want InstallNotReady naming the image", hermesCronInEffect(got), cond)
	}
	got, cond = pass(hermesCronTestImage())
	if !hermesCronInEffect(got) || !strings.Contains(yieldDoc(), `"yield":["compliance-audit"]`) {
		t.Fatalf("with the operator's image: in effect %v, list %s", hermesCronInEffect(got), yieldDoc())
	}
	drainEvents(rec)
	got, cond = pass(pinned)
	if !hermesCronInEffect(got) || cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != reasonHermesCronImagesOverridden {
		t.Fatalf("an override after Off: in effect %v, condition %+v; want still on, False ImagesOverridden", hermesCronInEffect(got), cond)
	}
	if doc := yieldDoc(); !strings.Contains(doc, `"yield":[]`) || !strings.Contains(doc, `"mark":[]`) {
		t.Fatalf("the list after an override must be empty, so Hermes runs every job and lifts any mark: %s", doc)
	}
	if ev := strings.Join(drainEvents(rec), "\n"); !strings.Contains(ev, reasonHermesCronImagesOverridden) {
		t.Fatalf("no ImagesOverridden Warning: %q", ev)
	}
	if got, cond = pass(hermesCronTestImage()); cond == nil || cond.Reason != reasonHermesCronOff || !strings.Contains(yieldDoc(), `"yield":["compliance-audit"]`) {
		t.Fatalf("the operator's image again: condition %+v, list %s", cond, yieldDoc())
	}
}

// An IPv6 pod address is bracketed in the scrape URL, as every other pod
// scraper here does (net.JoinHostPort).
func TestScrapeHermesCronGaugeReadsAnIPv6Pod(t *testing.T) {
	ln, err := net.Listen("tcp6", "[::1]:0")
	if err != nil {
		t.Skipf("no IPv6 loopback here: %v", err)
	}
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(gaugeExposition))
	}))
	srv.Listener = ln
	srv.Start()
	t.Cleanup(srv.Close)
	port := ln.Addr().(*net.TCPAddr).Port
	agent := hermesCronAgent(hermesCronOff, 3)
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "gw", Namespace: agent.Namespace, Labels: gatewayPodSelector(agent)},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: platformAgentContainerName,
			Ports: []corev1.ContainerPort{{Name: chatMetricsPortName, ContainerPort: int32(port)}}}}}, // #nosec G115 -- a test server's port
		Status: corev1.PodStatus{PodIP: "::1", ContainerStatuses: []corev1.ContainerStatus{{Name: platformAgentContainerName, Ready: true}}},
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(pod).Build()
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	if got, why := r.scrapeHermesCronGauge(context.Background(), agent); got == nil || !got.Counted {
		t.Fatalf("IPv6 pod: gauge %+v (%s)", got, why)
	}
}

// A write that left remaining out (its prune record fresh) keeps the record:
// only a write that sent remaining and saw it stored clears it, so a pass in
// the reprobe window doesn't send a write the CRD will prune again.
func TestAWriteWithoutRemainingKeepsItsPruneRecord(t *testing.T) {
	ctx := context.Background()
	r := &PlatformAgentReconciler{}
	agent := hermesCronAgent(hermesCronOff, 2)
	wrote := &agentv1alpha1.HermesCronStatus{LastImage: "img", OffSinceGeneration: 2, Yielded: 1, Remaining: ptr.To(int32(3))}
	agent.Status.HermesCron = &agentv1alpha1.HermesCronStatus{LastImage: "img", OffSinceGeneration: 2, Yielded: 1}
	r.noteHermesCronEcho(ctx, agent, wrote) // the CRD pruned remaining
	if !r.hermesCronRemainingPruned(agent) {
		t.Fatal("no record for a pruned remaining")
	}
	without := &agentv1alpha1.HermesCronStatus{LastImage: "img2", OffSinceGeneration: 2, Yielded: 2}
	agent.Status.HermesCron = without.DeepCopy()
	r.noteHermesCronEcho(ctx, agent, without) // remaining left out, the rest stored
	if !r.hermesCronRemainingPruned(agent) {
		t.Fatal("a write without remaining cleared its record")
	}
	agent.Status.HermesCron = wrote.DeepCopy()
	r.noteHermesCronEcho(ctx, agent, wrote) // a CRD that stores remaining
	if r.hermesCronRemainingPruned(agent) {
		t.Fatal("a write that stored remaining kept the record")
	}
}

// A body past the size cap reads as missing, not as an exposition that ended
// there: a sample cut at the cap would still parse with a shorter count.
func TestAGaugeBodyPastItsCapReadsAsMissing(t *testing.T) {
	body := gaugeExposition + "kubeagents_hermes_cron_jobs{state=\"running\"} 50\n"
	cut := strings.LastIndex(body, "50") + 1 // the cap lands inside "50"
	if _, err := parseHermesCronGauge(&hermesCronCappedReader{r: strings.NewReader(body), left: int64(cut)}); err == nil {
		t.Fatal("a body cut at the cap parsed")
	}
	if g, err := parseHermesCronGauge(&hermesCronCappedReader{r: strings.NewReader(gaugeExposition), left: int64(len(gaugeExposition))}); err != nil || !g.Counted || g.Running != 5 {
		t.Fatalf("a body exactly at the cap: %+v, %v", g, err)
	}
}

// Where the cap is wired: a body one byte past it reads as missing, one at it
// reads, through readHermesCronGauge against a real listener.
func TestReadHermesCronGaugeHoldsItsCap(t *testing.T) {
	pad := func(n int) string {
		head := "# padding\n"
		return head + strings.Repeat("#", n-len(head)-len(gaugeExposition)-1) + "\n" + gaugeExposition
	}
	for _, tc := range []struct {
		name string
		size int
		ok   bool
	}{
		{"at the cap", hermesCronGaugeMaxBytes, true},
		{"one byte past it", hermesCronGaugeMaxBytes + 1, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := pad(tc.size)
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte(body)) }))
			t.Cleanup(srv.Close)
			got, err := readHermesCronGauge(context.Background(), srv.Client(), srv.URL+"/metrics")
			if tc.ok != (err == nil && got != nil && got.Counted) {
				t.Fatalf("%d bytes: gauge %+v, err %v", len(body), got, err)
			}
		})
	}
}
