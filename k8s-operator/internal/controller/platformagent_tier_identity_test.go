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
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// withTierIdentityPrerequisites marks every prerequisite in this release for
// the test, as the release that carries #9520, #9521 and #9693 will.
func withTierIdentityPrerequisites(t *testing.T) {
	t.Helper()
	saved := append([]tierIdentityPrerequisite(nil), tierIdentityPrerequisites...)
	for i := range tierIdentityPrerequisites {
		tierIdentityPrerequisites[i].InRelease = true
	}
	t.Cleanup(func() { tierIdentityPrerequisites = saved })
}

func tierIdentityAgent(setting string, activated int64) *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	agent.Generation = 3
	if setting != "" {
		agent.Spec.Security = &agentv1alpha1.SecuritySpec{TierIdentity: setting}
	}
	if activated > 0 {
		agent.Status.TierIdentity = &agentv1alpha1.TierIdentityStatus{ActivatedGeneration: activated}
	}
	return agent
}

func tierWithPermissions(name string, perms bool) agentv1alpha1.Tier {
	t := agentv1alpha1.Tier{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "test-ns"}, Spec: agentv1alpha1.TierSpec{Mode: agentv1alpha1.TierModeInteractive}}
	if perms {
		t.Spec.Permissions = &agentv1alpha1.TierPermissions{Kubernetes: &agentv1alpha1.TierKubernetesPermissions{Rules: []agentv1alpha1.TierRule{readTierRule()}}}
	}
	return t
}

func passingResults(now time.Time, clusters ...string) *tierIdentityResults {
	res := &tierIdentityResults{ProbedAt: now.Add(-time.Minute), ServiceAccountUniqueID: "112233", Ready: true}
	for _, c := range clusters {
		res.Clusters = append(res.Clusters, tierIdentityClusterResult{Cluster: c, Tiers: []tierIdentityTierResult{
			{Tier: "read", Mint: "ok", Read: "ok"}, {Tier: "unattended", Mint: "ok", Read: "ok"},
		}})
	}
	return res
}

// This release carries none of the pieces tier identity needs. Each one's
// pull request flips its own entry here, with the rest of its change.
func TestTierIdentityPrerequisitesAreNotInThisRelease(t *testing.T) {
	var issues []string
	for _, p := range missingTierIdentityPrerequisites() {
		issues = append(issues, p.Issue)
	}
	if got, want := strings.Join(issues, ","), "#9520,#9521,#9693"; got != want {
		t.Errorf("missing prerequisites = %s, want %s", got, want)
	}
}

func TestEvaluateTierIdentity(t *testing.T) {
	now := time.Date(2026, 12, 15, 2, 0, 0, 0, time.UTC)
	both := []agentv1alpha1.Tier{tierWithPermissions("read", true), tierWithPermissions("unattended", true)}

	t.Run("a missing prerequisite reports, whatever else holds", func(t *testing.T) {
		v := evaluateTierIdentity(tierIdentityEnabled, false, both, passingResults(now, "p/l/c1"), "", now)
		if v.Status != metav1.ConditionFalse || v.Reason != reasonTierIdentityPrerequisitesMissing {
			t.Fatalf("verdict = %+v", v)
		}
		for _, want := range []string{"#9520", "#9521", "#9693", "the per-tier mint stays off", "read rules already apply"} {
			if !strings.Contains(v.Message, want) {
				t.Errorf("message %q lacks %q", v.Message, want)
			}
		}
	})

	t.Run("an active switch in a release without the prerequisites says it's off", func(t *testing.T) {
		v := evaluateTierIdentity(tierIdentityEnabled, true, both, nil, "", now)
		if v.Reason != reasonTierIdentityPrerequisitesMissing || !strings.Contains(v.Message, "commands use the shared identity") || strings.Contains(v.Message, "the per-tier mint stays off") {
			t.Errorf("verdict = %+v", v)
		}
	})

	withTierIdentityPrerequisites(t)
	failing := passingResults(now, "p/l/c1", "p/l/c2")
	failing.Clusters[1].Tiers[0].Mint = "forbidden: create serviceaccounts/token"
	failing.Clusters[1].Tiers[1].Read = "role hash differs"
	many := passingResults(now, "c1", "c2", "c3", "c4", "c5", "c6", "c7")
	for i := range many.Clusters {
		many.Clusters[i].Tiers[0].Mint = "refused"
	}
	stale := passingResults(now, "p/l/c1")
	stale.ProbedAt = now.Add(-25 * time.Minute)
	for _, tc := range []struct {
		name        string
		setting     string
		active      bool
		tiers       []agentv1alpha1.Tier
		results     *tierIdentityResults
		unavailable string
		status      metav1.ConditionStatus
		reason      string
		contains    []string
		lacks       []string
	}{
		{"tiers without permissions are named", tierIdentityEnabled, false,
			[]agentv1alpha1.Tier{tierWithPermissions("unattended", false), tierWithPermissions("read", false), tierWithPermissions("oncall", true)},
			passingResults(now, "p/l/c1"), "", metav1.ConditionFalse, reasonTierIdentityTiersWithoutPermissions, []string{"read, unattended"}, []string{"oncall"}},
		{"no results", tierIdentityEnabled, false, both, nil, "no Ready broker pod",
			metav1.ConditionFalse, reasonTierIdentityProbeUnavailable, []string{"no Ready broker pod"}, nil},
		{"stale results", tierIdentityEnabled, false, both, stale, "",
			metav1.ConditionFalse, reasonTierIdentityProbeStale, []string{"25m0s ago"}, nil},
		{"no clusters", tierIdentityEnabled, false, both, passingResults(now), "",
			metav1.ConditionFalse, reasonTierIdentityNoClusters, nil, nil},
		{"a run that probed nothing says why", tierIdentityEnabled, false, both, &tierIdentityResults{ProbedAt: now, Note: "no tier sets permissions"}, "",
			metav1.ConditionFalse, reasonTierIdentityNoClusters, []string{"probed nothing: no tier sets permissions"}, nil},
		{"a run in the future", tierIdentityEnabled, false, both, func() *tierIdentityResults { r := passingResults(now, "c1"); r.ProbedAt = now.Add(time.Hour); return r }(), "",
			metav1.ConditionFalse, reasonTierIdentityProbeStale, []string{"in the future"}, nil},
		{"a Tier the run didn't probe", tierIdentityEnabled, false, append(both, tierWithPermissions("oncall", true)), passingResults(now, "c1"), "",
			metav1.ConditionFalse, reasonTierIdentityClustersNotReady, []string{"c1 tier oncall: not probed yet"}, nil},
		{"a cluster with no tiers", tierIdentityEnabled, false, nil, &tierIdentityResults{ProbedAt: now, Ready: true, Clusters: []tierIdentityClusterResult{{Cluster: "c1"}}}, "",
			metav1.ConditionFalse, reasonTierIdentityClustersNotReady, []string{"c1: no tier probed"}, nil},
		{"the broker's own not-ready", tierIdentityEnabled, false, both, func() *tierIdentityResults { r := passingResults(now, "c1"); r.Ready = false; return r }(), "",
			metav1.ConditionFalse, reasonTierIdentityClustersNotReady, []string{"reports its last tier-identity run not ready"}, nil},
		{"failures name the cluster, the tier and why", tierIdentityEnabled, false, both, failing, "",
			metav1.ConditionFalse, reasonTierIdentityClustersNotReady,
			[]string{"1 of 2 clusters", "p/l/c2 tier read: mint: forbidden", "p/l/c2 tier unattended: read: role hash differs"}, []string{"p/l/c1", "stays on"}},
		{"more failures than are named are counted", tierIdentityEnabled, false, both, many, "",
			metav1.ConditionFalse, reasonTierIdentityClustersNotReady, []string{"7 of 7", "; 2 more"}, []string{"c6 tier"}},
		{"an active switch says it stays on", tierIdentityEnabled, true, both, failing, "",
			metav1.ConditionFalse, reasonTierIdentityClustersNotReady, []string{"stays on"}, nil},
		{"all pass, Disabled", "Disabled", false, both, passingResults(now, "p/l/c1", "p/l/c2"), "",
			metav1.ConditionTrue, reasonTierIdentityReadyNotEnabled, []string{"2 clusters (2 tiers)", "set spec.security.tierIdentity: Enabled"}, nil},
		{"all pass, Enabled", tierIdentityEnabled, false, both, passingResults(now, "p/l/c1"), "",
			metav1.ConditionTrue, reasonTierIdentityReady, []string{"1 clusters"}, []string{"set spec"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			v := evaluateTierIdentity(tc.setting, tc.active, tc.tiers, tc.results, tc.unavailable, now)
			if v.Status != tc.status || v.Reason != tc.reason {
				t.Fatalf("verdict = %s/%s %q, want %s/%s", v.Status, v.Reason, v.Message, tc.status, tc.reason)
			}
			for _, s := range tc.contains {
				if !strings.Contains(v.Message, s) {
					t.Errorf("message %q lacks %q", v.Message, s)
				}
			}
			for _, s := range tc.lacks {
				if strings.Contains(v.Message, s) {
					t.Errorf("message %q has %q", v.Message, s)
				}
			}
		})
	}
}

// A2A_TIER_IDENTITY is rendered only while the switch is active: Enabled,
// every prerequisite in this release, and activated.
func TestTierIdentityEnvOnlyWhileActive(t *testing.T) {
	cases := map[string]*agentv1alpha1.PlatformAgent{
		"unset":                   tierIdentityAgent("", 0),
		"Disabled":                tierIdentityAgent("Disabled", 0),
		"Disabled after activity": tierIdentityAgent("Disabled", 2),
		"Enabled, not activated":  tierIdentityAgent(tierIdentityEnabled, 0),
		"Enabled and activated, prerequisites missing": tierIdentityAgent(tierIdentityEnabled, 2),
	}
	for name, agent := range cases {
		if env := tierIdentityEnv(agent); env != nil {
			t.Errorf("%s: env = %v, want none", name, env)
		}
	}
	withTierIdentityPrerequisites(t)
	if env := tierIdentityEnv(tierIdentityAgent(tierIdentityEnabled, 0)); env != nil {
		t.Errorf("Enabled before activation: env = %v, want none", env)
	}
	active := tierIdentityAgent(tierIdentityEnabled, 2)
	want := corev1.EnvVar{Name: tierIdentityEnvVar, Value: "true"}
	if env := tierIdentityEnv(active); len(env) != 1 || env[0] != want {
		t.Fatalf("active: env = %v, want [%v]", env, want)
	}
	// The three components carry it.
	if v, ok := envValueCount(buildCredentialProxyEnvForPlugins(active, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}), tierIdentityEnvVar); ok != 1 || v != "true" {
		t.Errorf("broker: %s = %q (%d times)", tierIdentityEnvVar, v, ok)
	}
	for name, c := range map[string]corev1.Container{
		"gateway":    buildA2AGatewayDeployment(active).Spec.Template.Spec.Containers[0],
		"kube-proxy": buildKubeProxyDeployment(active, "", true, "").Spec.Template.Spec.Containers[0],
	} {
		if v, ok := envValue(c, tierIdentityEnvVar); !ok || v != "true" {
			t.Errorf("%s: %s = %q, %v", name, tierIdentityEnvVar, v, ok)
		}
	}
	inactive := tierIdentityAgent(tierIdentityEnabled, 0)
	if _, n := envValueCount(buildCredentialProxyEnvForPlugins(inactive, nil, allBrokerCallersOwned, credentialProxyProfileConfig{}), tierIdentityEnvVar); n != 0 {
		t.Errorf("broker before activation carries %s", tierIdentityEnvVar)
	}
}

// spec.deployment.env can't set the switch on the broker: it would turn tier
// identity on before TierIdentityReady.
func TestTierIdentityEnvIsReservedOnTheBroker(t *testing.T) {
	agent := tierIdentityAgent("", 0)
	reserved := []string{tierIdentityEnvVar, tierIdentityScopeFileEnvVar, credentialProxyControlFileEnv}
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: "FOO", Value: "bar"}}}
	for _, name := range reserved {
		agent.Spec.Deployment.Env = append(agent.Spec.Deployment.Env, corev1.EnvVar{Name: name, Value: "/tmp/x"})
	}
	env := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{})
	for _, name := range reserved {
		if _, n := envValueCount(env, name); n != 0 {
			t.Errorf("spec.deployment.env set %s on the broker", name)
		}
	}
	if v, n := envValueCount(env, "FOO"); n != 1 || v != "bar" {
		t.Errorf("an unreserved variable was dropped: FOO=%q (%d)", v, n)
	}
}

// rewriteTo answers every request with handler, so a reader that builds
// pod-IP URLs can be tested without a listener.
type rewriteTo struct {
	handler func(*http.Request) (int, string)
}

func (rw rewriteTo) RoundTrip(req *http.Request) (*http.Response, error) {
	code, body := rw.handler(req)
	return &http.Response{StatusCode: code, Body: io.NopCloser(strings.NewReader(body)), Header: http.Header{}, Request: req}, nil
}

func TestBrokerTierIdentityResultsReadPod(t *testing.T) {
	for _, tc := range []struct {
		name   string
		code   int
		body   string
		ok     bool
		reason string
	}{
		{"results", http.StatusOK, `{"ranAt":1765763400.5,"tierIdentity":false,"ready":true,"brokerServiceAccountUniqueId":"42","results":[{"cluster":"gke_p_l_c","project":"p","location":"l","name":"c","tier":"read","ok":true,"mint":{"ok":true},"read":{"ok":true}}]}`, true, ""},
		{"an older broker", http.StatusNotFound, "", false, "predates #9520"},
		{"a refused credential", http.StatusUnauthorized, `{"error":"unauthorized"}`, false, "refused the control credential"},
		{"another status", http.StatusServiceUnavailable, "", false, "answered 503"},
		{"a body that doesn't parse", http.StatusOK, "{", false, "don't parse"},
		{"no run yet", http.StatusOK, `{"ranAt":0,"results":[]}`, false, "not finished a probe run"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var gotAuth, gotPath string
			r := &PlatformAgentReconciler{BrokerControlClient: &http.Client{Transport: rewriteTo{handler: func(req *http.Request) (int, string) {
				gotAuth, gotPath = req.Header.Get("Authorization"), req.URL.Path
				return tc.code, tc.body
			}}}}
			res, reason := brokerTierIdentityResults{r: r}.readPod(context.Background(), "10.0.0.7", "s3cret")
			if (res != nil) != tc.ok || !strings.Contains(reason, tc.reason) {
				t.Fatalf("readPod = %+v, %q; want ok=%v reason containing %q", res, reason, tc.ok, tc.reason)
			}
			if gotAuth != "Bearer s3cret" || gotPath != tierIdentityResultsPath {
				t.Errorf("request: Authorization %q, path %q", gotAuth, gotPath)
			}
			if tc.ok && (res.ServiceAccountUniqueID != "42" || len(res.Clusters) != 1 || res.Clusters[0].Cluster != "p/l/c" ||
				!res.ProbedAt.Equal(time.Unix(1765763400, 5e8))) {
				t.Errorf("results = %+v", res)
			}
		})
	}
}

type fakeTierIdentityResults struct {
	results     *tierIdentityResults
	unavailable string
	reads       int
}

func (f *fakeTierIdentityResults) Read(context.Context, *agentv1alpha1.PlatformAgent) (*tierIdentityResults, string, error) {
	f.reads++
	return f.results, f.unavailable, nil
}

func tierIdentityReconciler(t *testing.T, agent *agentv1alpha1.PlatformAgent, src *fakeTierIdentityResults, tiers ...agentv1alpha1.Tier) (*PlatformAgentReconciler, client.Client) {
	t.Helper()
	scheme := setupScheme()
	objs := []client.Object{agent}
	for i := range tiers {
		objs = append(objs, &tiers[i])
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
	return &PlatformAgentReconciler{Client: cl, Scheme: scheme, TierIdentityResults: src}, cl
}

func liveTierIdentity(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) (*metav1.Condition, *agentv1alpha1.TierIdentityStatus) {
	t.Helper()
	live := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), live); err != nil {
		t.Fatal(err)
	}
	return apimeta.FindStatusCondition(live.Status.Conditions, tierIdentityReadyConditionType), live.Status.TierIdentity
}

// The switch's whole life on one agent: unset writes nothing; Enabled in a
// release without the prerequisites reports them and never activates; with
// them, it activates on the first passing probe, stays activated when the
// probe fails, and Disabled clears it.
func TestReconcileTierIdentity(t *testing.T) {
	ctx := context.Background()
	now := time.Now()
	both := []agentv1alpha1.Tier{tierWithPermissions("read", true), tierWithPermissions("unattended", true)}

	unset := tierIdentityAgent("", 0)
	src := &fakeTierIdentityResults{results: passingResults(now, "p/l/c1")}
	r, cl := tierIdentityReconciler(t, unset, src, both...)
	if err := r.reconcileTierIdentity(ctx, unset); err != nil {
		t.Fatal(err)
	}
	if c, st := liveTierIdentity(t, cl, unset); c != nil || st != nil || src.reads != 0 {
		t.Fatalf("unset: condition %v, status %v, %d reads", c, st, src.reads)
	}

	agent := tierIdentityAgent(tierIdentityEnabled, 0)
	r, cl = tierIdentityReconciler(t, agent, src, both...)
	if err := r.reconcileTierIdentity(ctx, agent); err != nil {
		t.Fatal(err)
	}
	c, st := liveTierIdentity(t, cl, agent)
	if c == nil || c.Reason != reasonTierIdentityPrerequisitesMissing || st == nil || st.ActivatedGeneration != 0 || src.reads != 0 {
		t.Fatalf("prerequisites missing: condition %+v, status %+v, %d reads", c, st, src.reads)
	}

	withTierIdentityPrerequisites(t)
	// A failing probe doesn't activate.
	passing := src.results
	src.results = passingResults(now, "p/l/c1")
	src.results.Clusters[0].Tiers[1].Read = "forbidden"
	if err := r.reconcileTierIdentity(ctx, agent); err != nil {
		t.Fatal(err)
	}
	c, st = liveTierIdentity(t, cl, agent)
	if c.Status != metav1.ConditionFalse || st.ActivatedGeneration != 0 || tierIdentityActive(agent) {
		t.Fatalf("failing before activation: condition %+v, status %+v", c, st)
	}
	src.results = passing
	r.tierIdentityReads.reads = nil
	if err := r.reconcileTierIdentity(ctx, agent); err != nil {
		t.Fatal(err)
	}
	c, st = liveTierIdentity(t, cl, agent)
	if c.Status != metav1.ConditionTrue || c.Reason != reasonTierIdentityReady || st.ActivatedGeneration != agent.Generation {
		t.Fatalf("first pass: condition %+v, status %+v", c, st)
	}
	if st.BrokerServiceAccountUniqueID != "112233" || st.LastProbeTime == nil || !strings.Contains(c.Message, fmt.Sprintf("active since generation %d", agent.Generation)) {
		t.Errorf("first pass: status %+v, message %q", st, c.Message)
	}
	if !tierIdentityActive(agent) {
		t.Errorf("the agent the builders render isn't active")
	}

	// A failing probe keeps it on. The read is cached for a minute, so the
	// cache is cleared to take the new results.
	src.results = passingResults(now, "p/l/c1")
	src.results.Clusters[0].Tiers[0].Mint = "refused"
	r.tierIdentityReads.reads = nil
	if err := r.reconcileTierIdentity(ctx, agent); err != nil {
		t.Fatal(err)
	}
	c, st = liveTierIdentity(t, cl, agent)
	if c.Status != metav1.ConditionFalse || st.ActivatedGeneration != agent.Generation || !strings.Contains(c.Message, "stays on") || !tierIdentityActive(agent) {
		t.Fatalf("failing after activation: condition %+v, status %+v", c, st)
	}

	// An older operator's status write drops status.tierIdentity; the
	// annotation keeps the activation, so a failing probe after a roll
	// forward still says it stays on, and the env still renders.
	live := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), live); err != nil {
		t.Fatal(err)
	}
	if live.Annotations[tierIdentityActivatedAnnotation] != fmt.Sprint(agent.Generation) {
		t.Fatalf("annotation = %q", live.Annotations[tierIdentityActivatedAnnotation])
	}
	live.Status.TierIdentity = nil
	if err := cl.Status().Update(ctx, live); err != nil {
		t.Fatal(err)
	}
	r.tierIdentityReads.reads = nil
	if err := r.reconcileTierIdentity(ctx, live); err != nil {
		t.Fatal(err)
	}
	if _, st = liveTierIdentity(t, cl, live); st == nil || st.ActivatedGeneration != agent.Generation || !tierIdentityActive(live) {
		t.Fatalf("after the status was dropped: status %+v", st)
	}
	agent = live

	// Disabled clears the activation.
	agent.Spec.Security.TierIdentity = "Disabled"
	if err := r.reconcileTierIdentity(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if _, st = liveTierIdentity(t, cl, agent); st.ActivatedGeneration != 0 || tierIdentityActive(agent) || agent.Annotations[tierIdentityActivatedAnnotation] != "" {
		t.Fatalf("Disabled: status %+v, annotation %q", st, agent.Annotations[tierIdentityActivatedAnnotation])
	}

	// Unset removes the condition and the status.
	agent.Spec.Security.TierIdentity = ""
	if err := r.reconcileTierIdentity(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if c, st = liveTierIdentity(t, cl, agent); c != nil || st != nil {
		t.Fatalf("unset again: condition %v, status %v", c, st)
	}
}

// Within a minute and one generation, a pass reuses the last read of the
// broker's results.
func TestTierIdentityResultsReadIsCached(t *testing.T) {
	withTierIdentityPrerequisites(t)
	agent := tierIdentityAgent(tierIdentityEnabled, 0)
	src := &fakeTierIdentityResults{results: passingResults(time.Now(), "p/l/c1")}
	r, _ := tierIdentityReconciler(t, agent, src)
	now := time.Now()
	for _, at := range []time.Time{now, now.Add(30 * time.Second)} {
		if _, _, err := r.readTierIdentityResults(context.Background(), agent, at); err != nil {
			t.Fatal(err)
		}
	}
	if src.reads != 1 {
		t.Errorf("reads within a minute = %d, want 1", src.reads)
	}
	if _, _, err := r.readTierIdentityResults(context.Background(), agent, now.Add(2*time.Minute)); err != nil {
		t.Fatal(err)
	}
	agent.Generation++
	if _, _, err := r.readTierIdentityResults(context.Background(), agent, now.Add(2*time.Minute+time.Second)); err != nil {
		t.Fatal(err)
	}
	if src.reads != 3 {
		t.Errorf("reads after the window and after a new generation = %d, want 3", src.reads)
	}
}

// The broker's rows group by cluster, keyed project/location/name, with each
// step's reason where it failed.
func TestBrokerTierIdentityReportGroupsByCluster(t *testing.T) {
	var rep brokerTierIdentityReport
	raw := `{"ranAt":100,"note":"","results":[
		{"cluster":"gke_p_us-east4_c1","project":"p","location":"us-east4","name":"c1","tier":"read","ok":true,"mint":{"ok":true},"read":{"ok":true}},
		{"cluster":"gke_p_us-east4_c2","project":"p","location":"us-east4","name":"c2","tier":"read","ok":false,"mint":{"ok":false,"reason":"forbidden"},"read":{"ok":false,"reason":"not run: the mint failed"}},
		{"cluster":"gke_p_us-east4_c1","project":"p","location":"us-east4","name":"c1","tier":"unattended","ok":false,"mint":{"ok":true},"read":{"ok":false}}]}`
	if err := json.Unmarshal([]byte(raw), &rep); err != nil {
		t.Fatal(err)
	}
	res := rep.results()
	if len(res.Clusters) != 2 || res.Clusters[0].Cluster != "p/us-east4/c1" || len(res.Clusters[0].Tiers) != 2 {
		t.Fatalf("clusters = %+v", res.Clusters)
	}
	if got := res.Clusters[0].Tiers[1]; got.Mint != "ok" || got.Read != "failed" {
		t.Errorf("c1 unattended = %+v", got)
	}
	if got := res.Clusters[1].Tiers[0]; got.Mint != "forbidden" || got.Read != "not run: the mint failed" {
		t.Errorf("c2 read = %+v", got)
	}
}

// With the switch set, the broker mounts its control credential without
// standby, and the resolved scope its probe reads clusters from; unset, it
// renders as before.
func TestTheBrokerMountsWhatItsProbeNeeds(t *testing.T) {
	mounted := func(agent *agentv1alpha1.PlatformAgent) (control, standby, scope bool) {
		dep := buildCredentialProxyDeployment(agent, "hash")
		c := dep.Spec.Template.Spec.Containers[0]
		_, control = envValue(c, credentialProxyControlFileEnv)
		_, standby = envValue(c, credentialProxyStandbyEnv)
		_, scope = envValue(c, tierIdentityScopeFileEnvVar)
		vols := map[string]bool{}
		for _, v := range dep.Spec.Template.Spec.Volumes {
			vols[v.Name] = true
		}
		if control != vols[credentialProxyControlVolume] {
			t.Errorf("control env %v but control volume %v", control, vols[credentialProxyControlVolume])
		}
		if scope != vols[resolvedScopeVolumeName] {
			t.Errorf("scope env %v but scope volume %v", scope, vols[resolvedScopeVolumeName])
		}
		return
	}
	if control, standby, scope := mounted(tierIdentityAgent("", 0)); control || standby || scope {
		t.Errorf("unset: control %v, standby %v, scope %v", control, standby, scope)
	}
	for _, setting := range []string{"Disabled", tierIdentityEnabled} {
		control, standby, scope := mounted(tierIdentityAgent(setting, 0))
		if !control || standby || scope != scopePublisherRendered(tierIdentityAgent(setting, 0)) {
			t.Errorf("%s: control %v, standby %v, scope %v", setting, control, standby, scope)
		}
	}
	// kube-proxy's own readiness rounds (#9521) read the same scope.
	kubeProxyScope := func(agent *agentv1alpha1.PlatformAgent) bool {
		dep := buildKubeProxyDeployment(agent, "", true, "")
		_, env := envValue(dep.Spec.Template.Spec.Containers[0], tierIdentityScopeFileEnvVar)
		vol, mount := false, false
		for _, v := range dep.Spec.Template.Spec.Volumes {
			vol = vol || v.Name == resolvedScopeVolumeName
		}
		for _, m := range dep.Spec.Template.Spec.Containers[0].VolumeMounts {
			mount = mount || (m.Name == resolvedScopeVolumeName && m.MountPath == resolvedScopeDir)
		}
		if env != vol || env != mount {
			t.Errorf("kube-proxy: scope env %v, volume %v, mount %v", env, vol, mount)
		}
		return env
	}
	if kubeProxyScope(tierIdentityAgent("", 0)) {
		t.Errorf("kube-proxy mounts the scope with the switch unset")
	}
	if set := tierIdentityAgent("Disabled", 0); kubeProxyScope(set) != scopePublisherRendered(set) {
		t.Errorf("kube-proxy: scope mount doesn't follow the switch and the publisher")
	}
	if !scopePublisherRendered(tierIdentityAgent("Disabled", 0)) {
		t.Errorf("the test agent renders no scope publisher, so the scope cases above check nothing")
	}
}

// A cluster and tier passes only where every broker pod that answered says it
// does; a pair one pod didn't report fails.
func TestMergeTierIdentityResults(t *testing.T) {
	now := time.Now()
	a := passingResults(now, "c1", "c2")
	b := passingResults(now.Add(-5*time.Minute), "c1")
	b.Clusters[0].Tiers[1].Read = "forbidden"
	m := mergeTierIdentityResults([]*tierIdentityResults{a, b})
	if !m.ProbedAt.Equal(b.ProbedAt) {
		t.Errorf("ProbedAt = %v, want the oldest %v", m.ProbedAt, b.ProbedAt)
	}
	got := map[string]string{}
	for _, c := range m.Clusters {
		for _, tr := range c.Tiers {
			got[c.Cluster+"/"+tr.Tier] = tr.Mint + "|" + tr.Read
		}
	}
	want := map[string]string{
		"c1/read":       "ok|ok",
		"c1/unattended": "ok|forbidden",
		"c2/read":       "not probed by every broker pod|ok",
		"c2/unattended": "not probed by every broker pod|ok",
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %q, want %q", k, got[k], v)
		}
	}
	b.Ready = false
	if mergeTierIdentityResults([]*tierIdentityResults{a, b}).Ready {
		t.Errorf("a pod reporting not ready left the merge ready")
	}
	// Notes are kept once each; a pod whose run probed nothing doesn't hide
	// another pod's results.
	n1 := &tierIdentityResults{ProbedAt: now, Note: "no tier sets permissions"}
	n2 := &tierIdentityResults{ProbedAt: now, Note: "no tier sets permissions"}
	if got := mergeTierIdentityResults([]*tierIdentityResults{n1, n2}).Note; got != "no tier sets permissions" {
		t.Errorf("merged note = %q", got)
	}
	withTierIdentityPrerequisites(t)
	merged := mergeTierIdentityResults([]*tierIdentityResults{passingResults(now, "c1"), n1})
	v := evaluateTierIdentity(tierIdentityEnabled, false, nil, merged, "", now)
	if v.Reason != reasonTierIdentityClustersNotReady || !strings.Contains(v.Message, "c1 tier read: mint: not probed by every broker pod") {
		t.Errorf("a pod that probed nothing hid the other's results: %+v", v)
	}
}

// The reader asks only Ready pods off the host network, controlled by the
// broker Deployment's ReplicaSet and on its current template.
func TestBrokerTierIdentityResultsAsksOnlyTheBrokersPods(t *testing.T) {
	ctx := context.Background()
	agent := tierIdentityAgent("Disabled", 0)
	dep := buildCredentialProxyDeployment(agent, "hash")
	dep.UID = "dep-uid"
	stampCredentialProxyTemplateHash(&dep.Spec.Template)
	rs := &appsv1.ReplicaSet{ObjectMeta: metav1.ObjectMeta{Name: dep.Name + "-abc", Namespace: agent.Namespace, UID: "rs-uid",
		OwnerReferences: []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: "Deployment", Name: dep.Name, UID: dep.UID, Controller: ptr.To(true)}}}}
	pod := func(name, ip string, edit func(*corev1.Pod)) *corev1.Pod {
		p := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: agent.Namespace, Labels: credentialProxySelector(agent),
				Annotations:     map[string]string{credentialProxyTemplateHashAnnotation: dep.Spec.Template.Annotations[credentialProxyTemplateHashAnnotation]},
				OwnerReferences: []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: replicaSetKind, Name: rs.Name, UID: rs.UID, Controller: ptr.To(true)}}},
			Status: corev1.PodStatus{PodIP: ip, Conditions: []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}},
		}
		if edit != nil {
			edit(p)
		}
		return p
	}
	objs := []client.Object{agent, dep, rs,
		&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: credentialProxyControlSecretName(agent), Namespace: agent.Namespace}, Data: map[string][]byte{credentialProxyControlDataKey: []byte("bearer")}},
		pod("real", "10.0.0.1", nil),
		pod("host-network", "10.0.0.2", func(p *corev1.Pod) { p.Spec.HostNetwork = true }),
		pod("labels-only", "10.0.0.3", func(p *corev1.Pod) { p.OwnerReferences = nil }),
		pod("old-template", "10.0.0.4", func(p *corev1.Pod) { p.Annotations[credentialProxyTemplateHashAnnotation] = "old" }),
		pod("not-ready", "10.0.0.5", func(p *corev1.Pod) { p.Status.Conditions = nil }),
		pod("deleting", "10.0.0.6", func(p *corev1.Pod) {
			p.DeletionTimestamp = &metav1.Time{Time: time.Now()}
			p.Finalizers = []string{"test/keep"}
		}),
	}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()
	var asked []string
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, BrokerControlClient: &http.Client{Transport: rewriteTo{handler: func(req *http.Request) (int, string) {
		asked = append(asked, req.URL.Hostname())
		return http.StatusOK, `{"ranAt":100,"ready":true,"results":[{"project":"p","location":"l","name":"c","tier":"read","ok":true,"mint":{"ok":true},"read":{"ok":true}}]}`
	}}}}
	res, why, err := brokerTierIdentityResults{r: r}.Read(ctx, agent)
	if err != nil || res == nil {
		t.Fatalf("Read = %v, %q, %v", res, why, err)
	}
	if strings.Join(asked, ",") != "10.0.0.1" {
		t.Errorf("asked %v, want only the broker's own pod 10.0.0.1", asked)
	}
}

// A status write that fails doesn't fail the reconcile, and leaves the agent
// as it was, so the builders don't render an activation that wasn't recorded.
func TestReconcileTierIdentityNeverBlocksTheReconcile(t *testing.T) {
	withTierIdentityPrerequisites(t)
	agent := tierIdentityAgent(tierIdentityEnabled, 0)
	tiers := []agentv1alpha1.Tier{tierWithPermissions("read", true), tierWithPermissions("unattended", true)}
	scheme := setupScheme()
	objs := []client.Object{agent, &tiers[0], &tiers[1]}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{SubResourceUpdate: func(context.Context, client.Client, string, client.Object, ...client.SubResourceUpdateOption) error {
			return fmt.Errorf("conflict")
		}}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, TierIdentityResults: &fakeTierIdentityResults{results: passingResults(time.Now(), "c1")}}
	if err := r.reconcileTierIdentity(context.Background(), agent); err != nil {
		t.Fatalf("reconcileTierIdentity = %v, want nil", err)
	}
	if agent.Status.TierIdentity != nil || apimeta.FindStatusCondition(agent.Status.Conditions, tierIdentityReadyConditionType) != nil {
		t.Errorf("a failed write left the agent changed: %+v", agent.Status)
	}
	live := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), live); err != nil {
		t.Fatal(err)
	}
	if live.Annotations[tierIdentityActivatedAnnotation] != "" || tierIdentityActive(agent) {
		t.Errorf("a failed status write still recorded or rendered the activation: annotation %q, active %v", live.Annotations[tierIdentityActivatedAnnotation], tierIdentityActive(agent))
	}
}

// An annotation patch that fails keeps the status the pass wrote.
func TestReconcileTierIdentityAnnotationFailureKeepsTheStatus(t *testing.T) {
	withTierIdentityPrerequisites(t)
	agent := tierIdentityAgent(tierIdentityEnabled, 0)
	tiers := []agentv1alpha1.Tier{tierWithPermissions("read", true), tierWithPermissions("unattended", true)}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, &tiers[0], &tiers[1]).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{Patch: func(context.Context, client.WithWatch, client.Object, client.Patch, ...client.PatchOption) error {
			return fmt.Errorf("conflict")
		}}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, TierIdentityResults: &fakeTierIdentityResults{results: passingResults(time.Now(), "c1")}}
	if err := r.reconcileTierIdentity(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	c, st := liveTierIdentity(t, cl, agent)
	if c == nil || c.Reason != reasonTierIdentityReady || st == nil || st.ActivatedGeneration != agent.Generation {
		t.Errorf("the status wasn't written: condition %+v, status %+v", c, st)
	}
}

// A recorded activation in a release without every prerequisite says the
// switch is off and commands use the shared identity, through the reconcile.
func TestReconcileTierIdentityRecordedActivationWithoutPrerequisites(t *testing.T) {
	agent := tierIdentityAgent(tierIdentityEnabled, 0)
	agent.Annotations = map[string]string{tierIdentityActivatedAnnotation: "2"}
	r, cl := tierIdentityReconciler(t, agent, &fakeTierIdentityResults{}, tierWithPermissions("read", true))
	if err := r.reconcileTierIdentity(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	c, _ := liveTierIdentity(t, cl, agent)
	if c == nil || c.Reason != reasonTierIdentityPrerequisitesMissing || !strings.Contains(c.Message, "commands use the shared identity") ||
		strings.Contains(c.Message, "active since") || strings.Contains(c.Message, "the per-tier mint stays off") {
		t.Errorf("condition = %+v", c)
	}
	if tierIdentityActive(agent) {
		t.Errorf("active without the prerequisites")
	}
}

// A pass that changes nothing writes nothing: the probe time is kept to the
// second, as the API server stores it.
func TestReconcileTierIdentityWritesOnlyChanges(t *testing.T) {
	withTierIdentityPrerequisites(t)
	agent := tierIdentityAgent("Disabled", 0)
	res := passingResults(time.Now(), "c1")
	res.ProbedAt = time.Unix(res.ProbedAt.Unix(), 5e8)
	scheme := setupScheme()
	tiers := []agentv1alpha1.Tier{tierWithPermissions("read", true), tierWithPermissions("unattended", true)}
	writes := 0
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, &tiers[0], &tiers[1]).WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{SubResourceUpdate: func(ctx context.Context, c client.Client, sub string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
			writes++
			return c.SubResource(sub).Update(ctx, obj, opts...)
		}}).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, TierIdentityResults: &fakeTierIdentityResults{results: res}}
	for range 3 {
		live := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), live); err != nil {
			t.Fatal(err)
		}
		if err := r.reconcileTierIdentity(context.Background(), live); err != nil {
			t.Fatal(err)
		}
	}
	if writes != 1 {
		t.Errorf("status writes over three unchanged passes = %d, want 1", writes)
	}
}

// The control Secret is ensured whenever the switch is set and the operator
// can reach the broker, as the mount is; an operator that can't strips the
// mount, and creates no Secret for it.
func TestTheControlSecretIsEnsuredWithTheSwitch(t *testing.T) {
	for _, tc := range []struct {
		setting    string
		canControl bool
		want       bool
	}{{"", true, false}, {"", false, false}, {"Disabled", true, true}, {tierIdentityEnabled, true, true}, {"Disabled", false, false}, {tierIdentityEnabled, false, false}} {
		if got := credentialProxyControlSecretWanted(tierIdentityAgent(tc.setting, 0), tc.canControl); got != tc.want {
			t.Errorf("setting %q, canControl %v: wanted = %v, want %v", tc.setting, tc.canControl, got, tc.want)
		}
	}
}

// Where the operator can't reach the broker, the Secret and the mount agree:
// neither is rendered.
func TestTheControlSecretAndMountAgreeOffCluster(t *testing.T) {
	agent := tierIdentityAgent(tierIdentityEnabled, 0)
	dep := buildCredentialProxyDeployment(agent, "hash")
	disableCredentialProxyStandby(dep)
	_, env := envValue(dep.Spec.Template.Spec.Containers[0], credentialProxyControlFileEnv)
	vol := false
	for _, v := range dep.Spec.Template.Spec.Volumes {
		vol = vol || v.Name == credentialProxyControlVolume
	}
	if wanted := credentialProxyControlSecretWanted(agent, false); wanted || env || vol {
		t.Errorf("off-cluster: Secret wanted %v, control env %v, control volume %v", wanted, env, vol)
	}
}
