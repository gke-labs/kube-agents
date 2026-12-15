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

	corev1 "k8s.io/api/core/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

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
	res := &tierIdentityResults{ProbedAt: now.Add(-time.Minute), ServiceAccountUniqueID: "112233"}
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
		for _, want := range []string{"#9520", "#9521", "#9693", "nothing has changed"} {
			if !strings.Contains(v.Message, want) {
				t.Errorf("message %q lacks %q", v.Message, want)
			}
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
	agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{Env: []corev1.EnvVar{{Name: tierIdentityEnvVar, Value: "true"}, {Name: "FOO", Value: "bar"}}}
	env := buildCredentialProxyEnvForPlugins(agent, nil, allBrokerCallersOwned, credentialProxyProfileConfig{})
	if _, n := envValueCount(env, tierIdentityEnvVar); n != 0 {
		t.Errorf("spec.deployment.env set %s on the broker", tierIdentityEnvVar)
	}
	if v, n := envValueCount(env, "FOO"); n != 1 || v != "bar" {
		t.Errorf("an unreserved variable was dropped: FOO=%q (%d)", v, n)
	}
}

// rewriteTo sends every request to base, keeping its path, so a reader that
// builds pod-IP URLs reaches a test server.
type rewriteTo struct {
	base    string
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

	// Disabled clears the activation.
	agent.Spec.Security.TierIdentity = "Disabled"
	if err := r.reconcileTierIdentity(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if _, st = liveTierIdentity(t, cl, agent); st.ActivatedGeneration != 0 || tierIdentityActive(agent) {
		t.Fatalf("Disabled: status %+v", st)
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
}
