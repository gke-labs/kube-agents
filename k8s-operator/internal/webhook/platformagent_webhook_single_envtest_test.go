/*
Copyright 2026 Google LLC.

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

package webhook

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/go-logr/logr"
	admissionregistrationv1 "k8s.io/api/admissionregistration/v1"
	corev1 "k8s.io/api/core/v1"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/config"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"
	ctrlwebhook "sigs.k8s.io/controller-runtime/pkg/webhook"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/envtestguard"
)

const (
	// How many times the API server and manager are started before the test
	// fails on a webhook port that something else took: each attempt is given
	// another port, and losing one is rare (#10738), so losing three in a row
	// is a different fault.
	admissionEnvtestStartAttempts = 3
	// How long the manager's webhook server has to answer once started, and
	// how often it is asked.
	webhookServingWait = 30 * time.Second
	webhookServingPoll = 50 * time.Millisecond
)

// admissionEnvtest is an API server running this package's PlatformAgent
// webhooks from the operator's own manifest, served by a manager in the test.
type admissionEnvtest struct {
	t      *testing.T
	ctx    context.Context
	client client.Client
	scheme *runtime.Scheme
}

// startAdmissionEnvtest starts the API server and the manager that serves the
// webhooks, and returns once the webhook server answers.
func startAdmissionEnvtest(t *testing.T) *admissionEnvtest {
	t.Helper()
	return startAdmissionEnvtestWith(t, nil)
}

// startAdmissionEnvtestWith is startAdmissionEnvtest with beforeManager, when
// set, called on each attempt after envtest has chosen the webhook port and
// before the manager binds it.
//
// envtest chooses the port by listening on port 0 and closing that listener
// (addr.Suggest), and writes it into the webhook registrations; the manager
// binds it only after the CRDs and the registrations are installed. Its port
// files keep other envtest processes off the port, and nothing else: a
// listener on port 0 in any process, or an outbound loopback connection the
// kernel gives that source port, takes it in between, and the manager then
// stops with "bind: address already in use". The port is in the
// registrations by then, so an attempt that loses it is torn down and started
// again, on the port the next attempt is given.
func startAdmissionEnvtestWith(t *testing.T, beforeManager func(attempt int, host string, port int)) *admissionEnvtest {
	t.Helper()
	if os.Getenv("KUBEBUILDER_ASSETS") == "" {
		t.Skip("KUBEBUILDER_ASSETS is unset: run through `make -C k8s-operator test`, or export it from `bin/setup-envtest use -p path`")
	}
	logf.SetLogger(logr.Discard())
	var err error
	for attempt := 1; attempt <= admissionEnvtestStartAttempts; attempt++ {
		var e *admissionEnvtest
		if e, err = tryStartAdmissionEnvtest(t, attempt, beforeManager); err == nil {
			return e
		}
		t.Logf("attempt %d of %d: the webhook port was taken before the manager bound it: %v", attempt, admissionEnvtestStartAttempts, err)
	}
	t.Fatalf("the webhook port was taken on each of %d attempts, last: %v", admissionEnvtestStartAttempts, err)
	return nil
}

// tryStartAdmissionEnvtest is one attempt. It returns an error only when the
// manager could not bind the webhook port because it was in use, with the
// attempt's API server stopped; any other failure ends the test.
func tryStartAdmissionEnvtest(t *testing.T, attempt int, beforeManager func(attempt int, host string, port int)) (*admissionEnvtest, error) {
	t.Helper()
	env := &envtest.Environment{
		CRDDirectoryPaths:     []string{"../../config/crd/bases"},
		ErrorIfCRDPathMissing: true,
		WebhookInstallOptions: envtest.WebhookInstallOptions{Paths: []string{"../../config/webhook/manifests.yaml"}},
	}
	envtestguard.Wrap(env)
	cfg, err := env.Start()
	if err != nil {
		t.Fatalf("envtest start: %v", err)
	}
	// Registered before anything else can fail, so no exit leaves the API
	// server and etcd running; the retry path stops them early through the
	// same guard. The manager's cleanup is registered later and so runs first.
	var stopOnce sync.Once
	stopEnv := func() {
		stopOnce.Do(func() {
			if err := env.Stop(); err != nil {
				t.Errorf("envtest stop: %v", err)
			}
		})
	}
	t.Cleanup(stopEnv)
	scheme := runtime.NewScheme()
	utilruntime.Must(clientgoscheme.AddToScheme(scheme))
	utilruntime.Must(agentv1alpha1.AddToScheme(scheme))
	wo := env.WebhookInstallOptions
	mgr, err := ctrl.NewManager(cfg, ctrl.Options{
		Scheme:                 scheme,
		Metrics:                metricsserver.Options{BindAddress: "0"},
		HealthProbeBindAddress: "0",
		Controller:             config.Controller{SkipNameValidation: ptr.To(true)},
		WebhookServer:          ctrlwebhook.NewServer(ctrlwebhook.Options{Host: wo.LocalServingHost, Port: wo.LocalServingPort, CertDir: wo.LocalServingCertDir}),
	})
	if err != nil {
		stopEnv()
		t.Fatal(err)
	}
	if err := SetupPlatformAgentWebhookWithManager(mgr, ""); err != nil {
		stopEnv()
		t.Fatal(err)
	}
	if beforeManager != nil {
		beforeManager(attempt, wo.LocalServingHost, wo.LocalServingPort)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- mgr.Start(ctx) }()
	// The manager reports a failed bind only by stopping, so wait here until
	// the webhook server answers or the manager has stopped.
	serving := mgr.GetWebhookServer().StartedChecker()
	deadline := time.Now().Add(webhookServingWait)
	for {
		select {
		case err := <-done:
			cancel()
			stopEnv()
			if errors.Is(err, syscall.EADDRINUSE) {
				return nil, err
			}
			t.Fatalf("manager stopped before the webhook server answered: %v", err)
		default:
		}
		notServing := serving(nil)
		if notServing == nil {
			break
		}
		if time.Now().After(deadline) {
			cancel()
			<-done
			stopEnv()
			t.Fatalf("the webhook server did not answer within %s: %v", webhookServingWait, notServing)
		}
		time.Sleep(webhookServingPoll)
	}
	// Cleanups run last-registered first: the manager stops, then the API server.
	t.Cleanup(func() {
		cancel()
		if err := <-done; err != nil {
			t.Errorf("manager stopped with: %v", err)
		}
	})
	direct, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	return &admissionEnvtest{t: t, ctx: ctx, client: direct, scheme: scheme}, nil
}

// retry runs f until it succeeds, for up to 30s: the webhook server and a
// changed webhook registration each take a moment to answer.
func (e *admissionEnvtest) retry(step string, f func() error) {
	e.t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for {
		err := f()
		if err == nil {
			return
		}
		if time.Now().After(deadline) {
			e.t.Fatalf("%s: %v", step, err)
		}
		time.Sleep(200 * time.Millisecond)
	}
}

// storeWithoutAdmission creates objs with both validating and mutating webhook
// registrations removed and cleared from the API server's caches, then puts
// them back and waits until both webhooks are active again.
func (e *admissionEnvtest) storeWithoutAdmission(probe *agentv1alpha1.PlatformAgent, refusal string, objs ...*agentv1alpha1.PlatformAgent) {
	e.t.Helper()
	var validating admissionregistrationv1.ValidatingWebhookConfigurationList
	var mutating admissionregistrationv1.MutatingWebhookConfigurationList
	if err := e.client.List(e.ctx, &validating); err != nil {
		e.t.Fatal(err)
	}
	if err := e.client.List(e.ctx, &mutating); err != nil {
		e.t.Fatal(err)
	}
	if len(validating.Items) == 0 || len(mutating.Items) == 0 {
		e.t.Fatalf("envtest registered %d validating and %d mutating webhook configurations", len(validating.Items), len(mutating.Items))
	}
	for i := range validating.Items {
		if err := e.client.Delete(e.ctx, &validating.Items[i]); err != nil {
			e.t.Fatal(err)
		}
	}
	for i := range mutating.Items {
		if err := e.client.Delete(e.ctx, &mutating.Items[i]); err != nil {
			e.t.Fatal(err)
		}
	}
	// Wait until both webhook caches have evicted the deleted configurations
	// before creating any real object.
	e.retry("admission cleared", func() error {
		p := probe.DeepCopy()
		if err := e.client.Create(e.ctx, p, client.DryRunAll); err != nil {
			return err
		}
		if p.Spec.Harness != nil && p.Spec.Harness.Memory != nil {
			return fmt.Errorf("defaulter still active: harness.memory %+v", *p.Spec.Harness.Memory)
		}
		return nil
	})
	for _, o := range objs {
		if err := e.client.Create(e.ctx, o); err != nil {
			e.t.Fatalf("store %s without admission: %v", o.Name, err)
		}
		// The stored object must not carry what the defaulter writes.
		got := &agentv1alpha1.PlatformAgent{}
		if err := e.client.Get(e.ctx, client.ObjectKeyFromObject(o), got); err != nil {
			e.t.Fatal(err)
		}
		if got.Spec.Harness != nil && got.Spec.Harness.Memory != nil {
			e.t.Fatalf("%s was stored through the defaulter (harness.memory %+v): not stored without admission", o.Name, *got.Spec.Harness.Memory)
		}
	}
	for _, v := range validating.Items {
		v.ResourceVersion, v.UID = "", ""
		if err := e.client.Create(e.ctx, &v); err != nil {
			e.t.Fatal(err)
		}
	}
	for _, m := range mutating.Items {
		m.ResourceVersion, m.UID = "", ""
		if err := e.client.Create(e.ctx, &m); err != nil {
			e.t.Fatal(err)
		}
	}
	e.retry("validating admission back", func() error {
		err := e.client.Create(e.ctx, probe.DeepCopy(), client.DryRunAll)
		if err == nil {
			return fmt.Errorf("probe create was admitted without refusal %q", refusal)
		}
		if !strings.Contains(err.Error(), refusal) {
			return err
		}
		return nil
	})
	if len(objs) > 0 {
		key := client.ObjectKeyFromObject(objs[0])
		e.retry("mutating admission back", func() error {
			got := &agentv1alpha1.PlatformAgent{}
			if err := e.client.Get(e.ctx, key, got); err != nil {
				return err
			}
			if err := e.client.Update(e.ctx, got, client.DryRunAll); err != nil {
				return err
			}
			if got.Spec.Harness == nil || got.Spec.Harness.Memory == nil {
				return fmt.Errorf("defaulter not active yet on update of %s", objs[0].Name)
			}
			return nil
		})
	}
}

func (e *admissionEnvtest) namespaces(names ...string) {
	e.t.Helper()
	for _, n := range names {
		if err := e.client.Create(e.ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: n}}); err != nil {
			e.t.Fatal(err)
		}
	}
}

// finalizerAdded runs the operator's pass that adds its finalizer, an update
// that leaves the spec as stored, through admission, and checks it landed.
func (e *admissionEnvtest) finalizerAdded(r *controller.PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) {
	e.t.Helper()
	if _, err := r.Reconcile(e.ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err != nil {
		e.t.Fatalf("the pass that adds the finalizer: %v", err)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := e.client.Get(e.ctx, client.ObjectKeyFromObject(agent), got); err != nil {
		e.t.Fatal(err)
	}
	if !slices.Contains(got.Finalizers, "kubeagents.x-k8s.io/finalizer") {
		e.t.Fatalf("finalizers %v: the operator's finalizer is missing", got.Finalizers)
	}
}

// envtestAgent has a harness and no memory block, as an agent written
// without the defaulter is stored.
func envtestAgent(ns, name string) *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{ProjectID: "p", Location: "l", ClusterName: "c"}}}
}

// An agent stored without admission, with an entry the webhook refuses and
// the render leaves out and no memory block, takes the operator's finalizer
// add once admission runs. The API server writes the memory block's schema
// defaults into the update, which the spec-unchanged check must count as the
// stored spec.
func TestAStoredAgentWithoutAMemoryBlockTakesItsFinalizerEnvtest(t *testing.T) {
	e := startAdmissionEnvtest(t)
	stored := envtestAgent("leaves-out", "agent")
	stored.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{{Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/var"}}}},
	}
	probe := stored.DeepCopy()
	probe.Name = "probe"
	e.namespaces(stored.Namespace)
	e.storeWithoutAdmission(probe, "hostPath", stored)
	e.finalizerAdded(&controller.PlatformAgentReconciler{Client: e.client, APIReader: e.client, Scheme: e.scheme}, stored)
}

// A second PlatformAgent stored without admission goes on reconciling once
// it runs: the operator's finalizer add is admitted, and the next pass names
// the first on SinglePlatformAgent. Before, the finalizer add was refused
// and every pass ended there with no status.
func TestASecondStoredAgentReconcilesAndNamesTheFirstEnvtest(t *testing.T) {
	e := startAdmissionEnvtest(t)
	first, second, third := envtestAgent("single-first", "first"), envtestAgent("single-second", "second"), envtestAgent("single-third", "third")
	e.namespaces(first.Namespace, second.Namespace, third.Namespace)
	e.retry("create the first agent through admission", func() error { return e.client.Create(e.ctx, first) })
	e.storeWithoutAdmission(third, "only one PlatformAgent", second)

	r := &controller.PlatformAgentReconciler{Client: e.client, APIReader: e.client, Scheme: e.scheme}
	e.finalizerAdded(r, second)
	// The next pass parks (no sandbox keypair here) and writes the status.
	req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(second)}
	if _, err := r.Reconcile(e.ctx, req); err != nil {
		t.Fatalf("the next pass: %v", err)
	}
	got := &agentv1alpha1.PlatformAgent{}
	if err := e.client.Get(e.ctx, req.NamespacedName, got); err != nil {
		t.Fatal(err)
	}
	c := apimeta.FindStatusCondition(got.Status.Conditions, "SinglePlatformAgent")
	if c == nil || c.Status != metav1.ConditionFalse || c.Reason != "OtherPlatformAgents" || !strings.Contains(c.Message, "single-first/first") {
		t.Fatalf("SinglePlatformAgent %+v, want False OtherPlatformAgents naming single-first/first", c)
	}
}

// The manager's webhook server starts on another port when something else
// holds the one envtest chose first, and admission then runs through it.
func TestAdmissionEnvtestStartsAgainWhenTheWebhookPortIsTakenEnvtest(t *testing.T) {
	var attempts int
	e := startAdmissionEnvtestWith(t, func(attempt int, host string, port int) {
		attempts = attempt
		if attempt > 1 {
			return
		}
		held, err := net.Listen("tcp", net.JoinHostPort(host, strconv.Itoa(port)))
		if errors.Is(err, syscall.EADDRINUSE) {
			// Something else took it first, which holds it just as well.
			return
		}
		if err != nil {
			t.Fatalf("take the webhook port of the first attempt: %v", err)
		}
		t.Cleanup(func() { _ = held.Close() })
	})
	// At least the second: a later attempt may lose its own port to a
	// neighbour, which is the case the helper is there to take.
	if attempts < 2 {
		t.Fatalf("started on attempt %d, want a later one: the first attempt's port was held", attempts)
	}
	refused := envtestAgent("port-taken", "agent")
	refused.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		ExtraVolumes: []corev1.Volume{{Name: "host", VolumeSource: corev1.VolumeSource{HostPath: &corev1.HostPathVolumeSource{Path: "/var"}}}},
	}
	e.namespaces(refused.Namespace)
	err := e.client.Create(e.ctx, refused, client.DryRunAll)
	if err == nil || !strings.Contains(err.Error(), "hostPath") {
		t.Fatalf("create through admission: %v, want the webhook's hostPath refusal", err)
	}
}
