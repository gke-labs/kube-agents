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
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// teamsBackendFieldPath is the field as an API refusal names it.
const teamsBackendFieldPath = "spec.integration.teams.backend"

// crdDirWithTheHermesTeamsBackend is the operator's CRDs with the enum of the
// PlatformAgent's spec.integration.teams.backend widened to "gateway" and
// "hermes", as a release before the enum narrowed served it, so a test can
// create what an older install could, then upgrade the CRD under it. full is
// this release's PlatformAgent CRD.
func crdDirWithTheHermesTeamsBackend(t *testing.T) (dir string, full map[string]any) {
	t.Helper()
	dir = t.TempDir()
	entries, err := os.ReadDir(envtestCRDDir)
	if err != nil {
		t.Fatalf("listing the CRDs: %v", err)
	}
	for _, entry := range entries {
		raw, err := os.ReadFile(filepath.Join(envtestCRDDir, entry.Name()))
		if err != nil {
			t.Fatalf("reading %s: %v", entry.Name(), err)
		}
		if entry.Name() == platformAgentCRDFile {
			if err := yaml.Unmarshal(raw, &full); err != nil {
				t.Fatalf("parsing the CRD: %v", err)
			}
			var doc map[string]any
			if err := yaml.Unmarshal(raw, &doc); err != nil {
				t.Fatalf("parsing the CRD: %v", err)
			}
			widened := 0
			for _, version := range doc["spec"].(map[string]any)["versions"].([]any) {
				node := version.(map[string]any)["schema"].(map[string]any)["openAPIV3Schema"].(map[string]any)
				for _, key := range []string{"spec", "integration", "teams", "backend"} {
					node = node["properties"].(map[string]any)[key].(map[string]any)
				}
				if reflect.DeepEqual(node["enum"], []any{teamsBackendGateway}) {
					node["enum"] = []any{teamsBackendGateway, teamsBackendRetired}
					widened++
				}
			}
			if widened == 0 {
				t.Fatalf("the CRD does not hold %s to %q alone; the fixture would not be an upgrade", teamsBackendFieldPath, teamsBackendGateway)
			}
			if raw, err = yaml.Marshal(doc); err != nil {
				t.Fatalf("serialising the older CRD: %v", err)
			}
		}
		if err := os.WriteFile(filepath.Join(dir, entry.Name()), raw, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if full == nil {
		t.Fatalf("%s has no %s", envtestCRDDir, platformAgentCRDFile)
	}
	return dir, full
}

// Against a real API server: two PlatformAgents are stored with backend
// "hermes" under a CRD that still takes the value, then this release's CRD,
// which takes "gateway" alone, is applied under them. The reconciler's pass
// patches each stored object to "gateway" with a TeamsBackendMigrated Event,
// and changes no other field of the stored spec:
// a live object, whose next pass goes on and adds the finalizer, and an
// object on its way out, which the API server lets the pass patch while its
// finalizer holds it. After the rewrite, an update that sets "hermes" again
// is refused by the API server.
//
// What this cannot show: the envtest API server is Kubernetes 1.36, which
// tolerates an unchanged stored value that the new enum refuses. The refusal
// of each write of such an object on Kubernetes 1.29 is not reproduced here;
// TestAnObjectOnItsWayOutIsRewrittenBeforeItsFinalizerGoes holds the order of
// the pass against a stand-in for that server.
func TestAStoredHermesTeamsBackendIsMigratedAcrossTheCRDUpgradeEnvtest(t *testing.T) {
	crdDir, full := crdDirWithTheHermesTeamsBackend(t)
	cfg, scheme := startEnvtestConfigWithCRDs(t, crdDir)
	cl, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatalf("envtest client: %v", err)
	}
	ctx := context.Background()
	const (
		liveNamespace     = "teams-backend-live"
		deletingNamespace = "teams-backend-deleting"
		probeNamespace    = "teams-backend-probe"
		agentName         = "stored-hermes"
	)
	for _, namespace := range []string{liveNamespace, deletingNamespace, probeNamespace} {
		if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}}); err != nil {
			t.Fatalf("creating namespace %s: %v", namespace, err)
		}
	}
	newAgent := func(namespace, name string, finalizers ...string) *agentv1alpha1.PlatformAgent {
		// Teams enabled, as an install on the retired backend has it, so a
		// rewrite that touched another field of the block would show.
		teams := teamsTestAgent(true).Spec.Integration.Teams
		teams.Backend = teamsBackendRetired
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace, Finalizers: finalizers},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Harness: &agentv1alpha1.HarnessSpec{
					ProjectID:   envtestHarnessProject,
					Location:    envtestHarnessLocation,
					ClusterName: envtestHarnessCluster,
				},
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{Teams: teams},
			},
		}
	}
	fetch := func(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
		t.Helper()
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), got); err != nil {
			t.Fatalf("reading %s/%s back: %v", agent.Namespace, agent.Name, err)
		}
		return got
	}

	// Under the older CRD: both objects are admitted with "hermes".
	live := newAgent(liveNamespace, agentName)
	deleting := newAgent(deletingNamespace, agentName, platformAgentFinalizer)
	for _, agent := range []*agentv1alpha1.PlatformAgent{live, deleting} {
		if err := cl.Create(ctx, agent); err != nil {
			t.Fatalf("creating %s/%s with backend %q under the older CRD: %v", agent.Namespace, agent.Name, teamsBackendRetired, err)
		}
	}

	// This release's CRD, applied under them.
	served := &unstructured.Unstructured{}
	served.SetGroupVersionKind(schema.GroupVersionKind{Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition"})
	if err := cl.Get(ctx, client.ObjectKey{Name: platformAgentCRDName}, served); err != nil {
		t.Fatalf("reading the served CRD: %v", err)
	}
	served.Object["spec"] = full["spec"]
	if err := cl.Update(ctx, served); err != nil {
		t.Fatalf("upgrading the CRD: %v", err)
	}

	// The new enum is in force once a create with "hermes" is refused. Until
	// the server picks up the new CRD such a create is still admitted, so each
	// probe gets its own name and an admitted one is deleted.
	deadline := time.Now().Add(crdSettleTimeout)
	for i := 0; ; i++ {
		probe := newAgent(probeNamespace, fmt.Sprintf("probe-%03d", i))
		err := cl.Create(ctx, probe)
		if apierrors.IsInvalid(err) && strings.Contains(err.Error(), teamsBackendFieldPath) {
			break
		}
		if err == nil {
			if err := cl.Delete(ctx, probe); err != nil {
				t.Fatalf("deleting a probe admitted under the older CRD: %v", err)
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("the upgraded CRD never refused a new PlatformAgent with backend %q: %v", teamsBackendRetired, err)
		}
		time.Sleep(crdSettlePoll)
	}

	// The API server keeps the stored value across the CRD upgrade.
	for _, agent := range []*agentv1alpha1.PlatformAgent{live, deleting} {
		if got := storedTeamsBackend(fetch(agent)); got != teamsBackendRetired {
			t.Fatalf("precondition: %s/%s reads backend %q after the CRD upgrade, want the stored %q", agent.Namespace, agent.Name, got, teamsBackendRetired)
		}
	}
	if err := cl.Delete(ctx, deleting); err != nil {
		t.Fatalf("deleting %s/%s: %v", deleting.Namespace, deleting.Name, err)
	}
	if got := fetch(deleting); got.DeletionTimestamp == nil {
		t.Fatalf("precondition: %s/%s has no deletion timestamp after the delete", deleting.Namespace, deleting.Name)
	}

	events := record.NewFakeRecorder(teamsMigrationEventBuffer)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: events}
	pass := func(agent *agentv1alpha1.PlatformAgent, which string) {
		t.Helper()
		if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err != nil {
			t.Fatalf("Reconcile of %s/%s (%s pass): %v", agent.Namespace, agent.Name, which, err)
		}
	}

	// The object on its way out: the pass patches it and returns, with the
	// finalizer still held. No other field of the stored spec changes.
	before := fetch(deleting)
	pass(deleting, "first")
	got := fetch(deleting)
	if backend := storedTeamsBackend(got); backend != teamsBackendGateway {
		t.Errorf("%s/%s: backend = %q after the first pass, want %q", deleting.Namespace, deleting.Name, backend, teamsBackendGateway)
	}
	assertOnlyTheTeamsBackendChanged(t, before, got)
	if got.DeletionTimestamp == nil || !reflect.DeepEqual(got.Finalizers, []string{platformAgentFinalizer}) {
		t.Errorf("%s/%s: deletion timestamp %v, finalizers %v after the first pass; want both still there", deleting.Namespace, deleting.Name, got.DeletionTimestamp, got.Finalizers)
	}
	if recorded := eventsWithReason(events, teamsBackendMigratedReason); len(recorded) != 1 {
		t.Errorf("%s/%s: the first pass recorded %v, want one %s Event", deleting.Namespace, deleting.Name, recorded, teamsBackendMigratedReason)
	}

	// The live object: the first pass patches it, the second finds nothing
	// to rewrite and goes on to add the finalizer.
	before = fetch(live)
	pass(live, "first")
	got = fetch(live)
	if backend := storedTeamsBackend(got); backend != teamsBackendGateway {
		t.Errorf("%s/%s: backend = %q after the first pass, want %q", live.Namespace, live.Name, backend, teamsBackendGateway)
	}
	assertOnlyTheTeamsBackendChanged(t, before, got)
	if recorded := eventsWithReason(events, teamsBackendMigratedReason); len(recorded) != 1 {
		t.Errorf("%s/%s: the first pass recorded %v, want one %s Event", live.Namespace, live.Name, recorded, teamsBackendMigratedReason)
	}
	pass(live, "second")
	if recorded := eventsWithReason(events, teamsBackendMigratedReason); len(recorded) != 0 {
		t.Errorf("%s/%s: the second pass recorded %v again", live.Namespace, live.Name, recorded)
	}
	got = fetch(live)
	if !reflect.DeepEqual(got.Finalizers, []string{platformAgentFinalizer}) {
		t.Errorf("%s/%s: finalizers = %v after the second pass, want %s added", live.Namespace, live.Name, got.Finalizers, platformAgentFinalizer)
	}

	// A manifest that still says "hermes" is refused from here on.
	got.Spec.Integration.Teams.Backend = teamsBackendRetired
	if err := cl.Update(ctx, got); !apierrors.IsInvalid(err) || !strings.Contains(err.Error(), teamsBackendFieldPath) {
		t.Errorf("an update that sets backend %q again: %v, want it refused as invalid on %s", teamsBackendRetired, err, teamsBackendFieldPath)
	}
	if backend := storedTeamsBackend(fetch(live)); backend != teamsBackendGateway {
		t.Errorf("%s/%s: backend = %q after the refused update, want %q", live.Namespace, live.Name, backend, teamsBackendGateway)
	}
}
