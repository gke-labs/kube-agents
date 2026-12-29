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
	"testing"
	"time"

	"github.com/go-logr/logr"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/config"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// helpersWatchFirstTimeout bounds the first full pass: cache sync, the
	// finalizer pass and the render of the broker.
	helpersWatchFirstTimeout = 90 * time.Second
	// helpersWatchCreateTimeout ends a hang while the helpers profile's create
	// reaches the broker; a watch-started pass takes well under a second. It
	// is tens of seconds, and still below profilePinRetry, the requeue the
	// pass returns while the routes are requested and the pin isn't in
	// force, so a pass that only a requeue started can't land it.
	helpersWatchCreateTimeout = 60 * time.Second
	// helpersWatchSettle is how long the broker's resourceVersion must hold
	// still before the create, so the window measures the create.
	helpersWatchSettle = 3 * time.Second
	helpersWatchPoll   = 100 * time.Millisecond
)

// TestTheHelperRoutesComeOnWhenTheHelpersProfileIsCreatedEnvtest wires
// SetupWithManager under a real manager, so the AgentProfile watch and its
// predicate are the ones the operator runs. The helpers policy and binding
// are in place and the PlatformAgent asks for the helper routes, but there is
// no helpers profile: the broker renders without them. Creating the profile
// in its pinned shape brings them on within helpersWatchCreateTimeout, which
// no requeue meets: the profile's create enqueues the pass.
func TestTheHelperRoutesComeOnWhenTheHelpersProfileIsCreatedEnvtest(t *testing.T) {
	pinRepositories(t)
	cfg, scheme := startEnvtestConfig(t)
	logf.SetLogger(logr.Discard())
	mgr, err := ctrl.NewManager(cfg, ctrl.Options{
		Scheme:                 scheme,
		Metrics:                metricsserver.Options{BindAddress: metricsDisabledBindAddress},
		HealthProbeBindAddress: metricsDisabledBindAddress,
		Controller:             config.Controller{SkipNameValidation: ptr.To(true)},
	})
	if err != nil {
		t.Fatalf("building the manager: %v", err)
	}
	r := &PlatformAgentReconciler{Client: mgr.GetClient(), APIReader: mgr.GetAPIReader(), Scheme: scheme}
	if err := r.SetupWithManager(mgr); err != nil {
		t.Fatalf("SetupWithManager: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	managerDone := make(chan error, 1)
	go func() { managerDone <- mgr.Start(ctx) }()
	t.Cleanup(func() {
		cancel()
		if err := <-managerDone; err != nil {
			t.Errorf("manager stopped with: %v", err)
		}
	})
	if !mgr.GetCache().WaitForCacheSync(ctx) {
		t.Fatal("the manager's caches did not sync")
	}

	direct, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatalf("direct client: %v", err)
	}
	mustCreate(ctx, t, direct, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: pinTestNS}})
	applyAdmissionPolicyFile(ctx, t, direct, helpersPinPolicyFile)
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: envtestAgentName, Namespace: pinTestNS},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness:    &agentv1alpha1.HarnessSpec{ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster},
			Deployment: &agentv1alpha1.DeploymentSpec{Env: pinRoutes()},
		},
	}
	mustCreate(ctx, t, direct, agent)
	mustCreate(ctx, t, direct, shellSandboxKeysSecret(agent))

	brokerKey := types.NamespacedName{Namespace: pinTestNS, Name: credentialProxyName(agent)}
	// routes is how many helper route switches the broker's containers carry,
	// and its resourceVersion; -1 while there is no broker.
	routes := func() (int, string) {
		var dep appsv1.Deployment
		if err := direct.Get(ctx, brokerKey, &dep); err != nil {
			return -1, ""
		}
		n := 0
		for _, c := range dep.Spec.Template.Spec.Containers {
			n += len(c.Env) - len(withoutHelperRoutes(c.Env))
		}
		return n, dep.ResourceVersion
	}
	wait := func(what string, timeout time.Duration, ok func(n int) bool) time.Duration {
		t.Helper()
		start := time.Now()
		for {
			n, _ := routes()
			if ok(n) {
				return time.Since(start)
			}
			if time.Since(start) > timeout {
				t.Fatalf("%s: not within %s (the broker carries %d route switches)", what, timeout, n)
			}
			time.Sleep(helpersWatchPoll)
		}
	}
	wait("the broker renders", helpersWatchFirstTimeout, func(n int) bool { return n >= 0 })
	if n, _ := routes(); n != 0 {
		t.Fatalf("no helpers profile: the broker carries %d helper route switches, want none", n)
	}
	// Settle: the broker's resourceVersion holds still.
	_, last := routes()
	since := time.Now()
	deadline := time.Now().Add(helpersWatchFirstTimeout)
	for time.Since(since) < helpersWatchSettle {
		if time.Now().After(deadline) {
			t.Fatalf("the broker did not settle within %s", helpersWatchFirstTimeout)
		}
		time.Sleep(helpersWatchPoll)
		if n, rv := routes(); rv != last {
			if n != 0 {
				t.Fatalf("no helpers profile: the broker carries %d helper route switches, want none", n)
			}
			last, since = rv, time.Now()
		}
	}

	// The API server enforces the helpers policy before the profile arrives,
	// so the pass the create starts finds the pin in force: a server-side
	// dry-run create of the pinned profile with a tools entry is refused by
	// this policy by name.
	awaitHelpersPolicyEnforced(ctx, t, direct)
	mustCreate(ctx, t, direct, pinnedHelpersProfileFor(t))
	took := wait("the helpers profile's create reaches the broker", helpersWatchCreateTimeout, func(n int) bool { return n == len(helperRoutesEnv) })
	t.Logf("the helper routes came on %s after the profile's create", took)
}

// awaitHelpersPolicyEnforced sends a server-side dry-run create of the pinned
// helpers profile with a tools entry until the helpers policy refuses it by
// name, or fails the test at pinProbeActivation.
func awaitHelpersPolicyEnforced(ctx context.Context, t *testing.T, admin client.Client) {
	t.Helper()
	deadline := time.Now().Add(pinProbeActivation)
	for {
		probe := pinnedHelpersProfileFor(t)
		probe.Spec.Tools = []agentv1alpha1.AgentProfileTool{{Name: "probe", Image: "registry.invalid/probe:1"}}
		err := admin.Create(ctx, probe, client.DryRunAll)
		if profilePinProbeOutcomeOf(err, probe.Name, helpersProfilePin.policy) == profilePinProbeRefusedByPolicyOutcome {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("the helpers policy did not refuse a profile with a tools entry within %s (last: %v)", pinProbeActivation, err)
		}
		time.Sleep(pinProbePoll)
	}
}
