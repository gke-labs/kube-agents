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
	"reflect"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// The names platformAgentWrites records a write of the PlatformAgent under.
	teamsMigrationWriteUpdate      = "update"
	teamsMigrationWritePatchPrefix = "patch "
	// The whole patch of the rewrite, as a literal: a patch that sets one
	// more field is another text.
	teamsMigrationPatchJSON = `{"spec":{"integration":{"teams":{"backend":"gateway"}}}}`
	// The buffer of the fake recorder: more than the Events of any pass
	// here, since a full buffer blocks the pass.
	teamsMigrationEventBuffer = 64
)

// platformAgentWrites records, in order, each write of a PlatformAgent that
// goes through the fake client: an update or a patch of the object, and each
// subresource write under the subresource's name.
//
// With refuseKeptRetired it also stands in for the API server of Kubernetes
// 1.29, which validates the whole object on each write of its spec or
// metadata: an update or a patch that leaves the retired backend in place is
// refused as invalid. Subresource writes are let through.
type platformAgentWrites struct {
	writes            []string
	refuseKeptRetired bool
}

func (w *platformAgentWrites) funcs() interceptor.Funcs {
	ssa := fakeServerSideApplyInterceptors()
	return interceptor.Funcs{
		Update: func(ctx context.Context, cl client.WithWatch, obj client.Object, opts ...client.UpdateOption) error {
			if agent, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
				w.writes = append(w.writes, teamsMigrationWriteUpdate)
				if w.refuseKeptRetired && storedTeamsBackend(agent) == teamsBackendRetired {
					return teamsBackendRefusal(agent)
				}
			}
			return cl.Update(ctx, obj, opts...)
		},
		Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			agent, ok := obj.(*agentv1alpha1.PlatformAgent)
			if !ok {
				return ssa.Patch(ctx, cl, obj, patch, opts...)
			}
			data, err := patch.Data(obj)
			if err != nil {
				return err
			}
			w.writes = append(w.writes, teamsMigrationWritePatchPrefix+string(data))
			if w.refuseKeptRetired {
				stored := &agentv1alpha1.PlatformAgent{}
				if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stored); err != nil {
					return err
				}
				if storedTeamsBackend(stored) == teamsBackendRetired && !patchSetsAnotherTeamsBackend(data) {
					return teamsBackendRefusal(agent)
				}
			}
			return cl.Patch(ctx, obj, patch, opts...)
		},
		SubResourceUpdate: func(ctx context.Context, cl client.Client, subResource string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
			if _, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
				w.writes = append(w.writes, subResource+" "+teamsMigrationWriteUpdate)
			}
			return cl.SubResource(subResource).Update(ctx, obj, opts...)
		},
		SubResourcePatch: func(ctx context.Context, cl client.Client, subResource string, obj client.Object, patch client.Patch, opts ...client.SubResourcePatchOption) error {
			if _, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
				w.writes = append(w.writes, subResource+" "+teamsMigrationWritePatchPrefix)
			}
			return cl.SubResource(subResource).Patch(ctx, obj, patch, opts...)
		},
	}
}

// storedTeamsBackend is spec.integration.teams.backend, or "" when a parent
// is absent.
func storedTeamsBackend(agent *agentv1alpha1.PlatformAgent) string {
	if agent.Spec.Integration == nil || agent.Spec.Integration.Teams == nil {
		return ""
	}
	return agent.Spec.Integration.Teams.Backend
}

// patchSetsAnotherTeamsBackend says whether a merge patch sets
// spec.integration.teams.backend to a value other than the retired one.
func patchSetsAnotherTeamsBackend(data []byte) bool {
	var patch struct {
		Spec struct {
			Integration struct {
				Teams struct {
					Backend *string `json:"backend"`
				} `json:"teams"`
			} `json:"integration"`
		} `json:"spec"`
	}
	if err := json.Unmarshal(data, &patch); err != nil {
		return false
	}
	backend := patch.Spec.Integration.Teams.Backend
	return backend != nil && *backend != teamsBackendRetired
}

// teamsBackendRefusal is the refusal of a write that leaves the retired
// backend in place.
func teamsBackendRefusal(agent *agentv1alpha1.PlatformAgent) error {
	return apierrors.NewInvalid(schema.GroupKind{Group: agentv1alpha1.GroupVersion.Group, Kind: "PlatformAgent"}, agent.Name, nil)
}

// teamsMigrationReconciler is a reconciler over a fake client that holds
// agent and sends each PlatformAgent write through writes.
func teamsMigrationReconciler(agent *agentv1alpha1.PlatformAgent, writes *platformAgentWrites) (*PlatformAgentReconciler, client.Client, *record.FakeRecorder) {
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(writes.funcs()).Build()
	events := record.NewFakeRecorder(teamsMigrationEventBuffer)
	return &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: events}, cl, events
}

// deletingTeamsBackendAgent is a PlatformAgent on its way out: a deletion
// timestamp, the operator's finalizer, and the retired backend.
func deletingTeamsBackendAgent() *agentv1alpha1.PlatformAgent {
	agent := teamsBackendAgent(teamsBackendRetired)
	agent.Finalizers = []string{platformAgentFinalizer}
	agent.DeletionTimestamp = ptr.To(metav1.Now())
	return agent
}

// eventsWithReason is the recorder's pending Events that name reason.
func eventsWithReason(events *record.FakeRecorder, reason string) []string {
	var out []string
	for _, e := range eventsOf(events) {
		if strings.Contains(e, reason) {
			out = append(out, e)
		}
	}
	return out
}

func storedPlatformAgent(t *testing.T, cl client.Client, agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.PlatformAgent {
	t.Helper()
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), stored); err != nil {
		t.Fatalf("reading %s back: %v", agent.Name, err)
	}
	return stored
}

func teamsMigrationPass(t *testing.T, r *PlatformAgentReconciler, agent *agentv1alpha1.PlatformAgent) {
	t.Helper()
	if _, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
}

// assertOnlyTheTeamsBackendChanged fails unless the spec of after is the spec
// of before with spec.integration.teams.backend at "gateway" and no other
// difference.
func assertOnlyTheTeamsBackendChanged(t *testing.T, before, after *agentv1alpha1.PlatformAgent) {
	t.Helper()
	want := before.Spec.DeepCopy()
	want.Integration.Teams.Backend = "gateway"
	if !equality.Semantic.DeepEqual(*want, after.Spec) {
		wantJSON, _ := json.Marshal(want)
		gotJSON, _ := json.Marshal(after.Spec)
		t.Errorf("the rewrite changed more than spec.integration.teams.backend:\nwant %s\ngot  %s", wantJSON, gotJSON)
	}
}

// A stored "hermes" is patched to "gateway" with one Normal Event, and no
// other field of the stored spec changes. A second call on the patched
// object makes no patch and no second Event.
func TestMigrateRetiredTeamsBackendPatchesAStoredHermesOnce(t *testing.T) {
	agent := teamsBackendAgent(teamsBackendRetired)
	writes := &platformAgentWrites{}
	r, cl, events := teamsMigrationReconciler(agent, writes)
	before := storedPlatformAgent(t, cl, agent)

	migrated, err := r.migrateRetiredTeamsBackend(context.Background(), agent)
	if err != nil || !migrated {
		t.Fatalf("migrateRetiredTeamsBackend = (%v, %v), want (true, nil)", migrated, err)
	}
	if got := storedTeamsBackend(storedPlatformAgent(t, cl, agent)); got != teamsBackendGateway {
		t.Errorf("stored backend = %q after the rewrite, want %q", got, teamsBackendGateway)
	}
	assertOnlyTheTeamsBackendChanged(t, before, storedPlatformAgent(t, cl, agent))
	got := eventsOf(events)
	if len(got) != 1 || !strings.Contains(got[0], "Normal "+teamsBackendMigratedReason) || !strings.Contains(got[0], teamsBackendRetired) || !strings.Contains(got[0], teamsBackendGateway) {
		t.Errorf("events = %v, want one Normal %s naming both values", got, teamsBackendMigratedReason)
	}

	fresh := storedPlatformAgent(t, cl, agent)
	migrated, err = r.migrateRetiredTeamsBackend(context.Background(), fresh)
	if err != nil || migrated {
		t.Fatalf("second migrateRetiredTeamsBackend = (%v, %v), want (false, nil)", migrated, err)
	}
	if got := eventsOf(events); len(got) != 0 {
		t.Errorf("the second call recorded %v, want no Event", got)
	}
	if want := []string{teamsMigrationWritePatchPrefix + teamsMigrationPatchJSON}; !reflect.DeepEqual(writes.writes, want) {
		t.Errorf("writes of the PlatformAgent = %q, want %q", writes.writes, want)
	}
}

// Only "hermes" is rewritten: no integration, no teams block, an empty
// backend and "gateway" get no patch and no Event.
func TestMigrateRetiredTeamsBackendLeavesEveryOtherValue(t *testing.T) {
	noTeams := a2aTestAgent()
	noTeams.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{}
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"no integration": a2aTestAgent(),
		"no teams block": noTeams,
		"empty backend":  teamsBackendAgent(""),
		"gateway":        teamsBackendAgent(teamsBackendGateway),
	} {
		t.Run(name, func(t *testing.T) {
			want := storedTeamsBackend(agent)
			writes := &platformAgentWrites{}
			r, cl, events := teamsMigrationReconciler(agent, writes)

			migrated, err := r.migrateRetiredTeamsBackend(context.Background(), agent)
			if err != nil || migrated {
				t.Fatalf("migrateRetiredTeamsBackend = (%v, %v), want (false, nil)", migrated, err)
			}
			if len(writes.writes) != 0 {
				t.Errorf("writes of the PlatformAgent = %q, want none", writes.writes)
			}
			if got := eventsOf(events); len(got) != 0 {
				t.Errorf("events = %v, want none", got)
			}
			if got := storedTeamsBackend(storedPlatformAgent(t, cl, agent)); got != want {
				t.Errorf("stored backend = %q after the no-op, want %q unchanged", got, want)
			}
		})
	}
}

// A patch that admission refuses, as invalid or as forbidden, is a Warning
// Event and not an error: the stored value stays, and the pass goes on to
// add the finalizer.
func TestMigrateRetiredTeamsBackendContinuesWhenAdmissionRefusesThePatch(t *testing.T) {
	kind := schema.GroupKind{Group: agentv1alpha1.GroupVersion.Group, Kind: "PlatformAgent"}
	resource := schema.GroupResource{Group: agentv1alpha1.GroupVersion.Group, Resource: "platformagents"}
	for name, refused := range map[string]error{
		"invalid":   apierrors.NewInvalid(kind, "test-agent", nil),
		"forbidden": apierrors.NewForbidden(resource, "test-agent", nil),
	} {
		t.Run(name, func(t *testing.T) {
			agent := teamsBackendAgent(teamsBackendRetired)
			scheme := setupScheme()
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(interceptor.Funcs{
				Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
					if _, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
						return refused
					}
					return fakeServerSideApplyInterceptors().Patch(ctx, cl, obj, patch, opts...)
				},
			}).Build()
			events := record.NewFakeRecorder(teamsMigrationEventBuffer)
			r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: events}

			migrated, err := r.migrateRetiredTeamsBackend(context.Background(), agent)
			if err != nil || migrated {
				t.Fatalf("migrateRetiredTeamsBackend = (%v, %v) on a refused patch, want (false, nil) so the pass goes on", migrated, err)
			}
			got := eventsOf(events)
			if len(got) != 1 || !strings.Contains(got[0], "Warning "+teamsBackendMigrationRefusedReason) || !strings.Contains(got[0], teamsBackendRetired) {
				t.Errorf("events = %v, want one Warning %s naming the stored value", got, teamsBackendMigrationRefusedReason)
			}

			teamsMigrationPass(t, r, agent)
			stored := storedPlatformAgent(t, cl, agent)
			if got := storedTeamsBackend(stored); got != teamsBackendRetired {
				t.Errorf("stored backend = %q after the refused patch, want %q unchanged", got, teamsBackendRetired)
			}
			if !reflect.DeepEqual(stored.Finalizers, []string{platformAgentFinalizer}) {
				t.Errorf("finalizers = %v after a pass with a refused patch, want the pass to go on and add %s", stored.Finalizers, platformAgentFinalizer)
			}
			if got := eventsWithReason(events, teamsBackendMigrationRefusedReason); len(got) != 1 {
				t.Errorf("the pass recorded %v, want one %s Warning", got, teamsBackendMigrationRefusedReason)
			}
		})
	}
}

// An error that is not an admission refusal is returned, with no Event.
func TestMigrateRetiredTeamsBackendReturnsAnotherError(t *testing.T) {
	agent := teamsBackendAgent(teamsBackendRetired)
	scheme := setupScheme()
	unavailable := apierrors.NewServiceUnavailable("the API server is away")
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(interceptor.Funcs{
		Patch: func(context.Context, client.WithWatch, client.Object, client.Patch, ...client.PatchOption) error {
			return unavailable
		},
	}).Build()
	events := record.NewFakeRecorder(teamsMigrationEventBuffer)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: events}

	migrated, err := r.migrateRetiredTeamsBackend(context.Background(), agent)
	if !apierrors.IsServiceUnavailable(err) || migrated {
		t.Fatalf("migrateRetiredTeamsBackend = (%v, %v), want (false, the patch's error)", migrated, err)
	}
	if got := eventsOf(events); len(got) != 0 {
		t.Errorf("events = %v, want none", got)
	}
}

// For a live object the rewrite comes behind the hold step. When its patch
// fails with an error that is not an admission refusal, the pass has written
// the hold ConfigMap, and it returns the error in front of the finalizer add.
func TestAFailedTeamsBackendRewriteDoesNotHoldBackTheHoldStep(t *testing.T) {
	agent := teamsBackendAgent(teamsBackendRetired)
	scheme := setupScheme()
	unavailable := apierrors.NewServiceUnavailable("the API server is away")
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(interceptor.Funcs{
		Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if _, ok := obj.(*agentv1alpha1.PlatformAgent); ok {
				return unavailable
			}
			return fakeServerSideApplyInterceptors().Patch(ctx, cl, obj, patch, opts...)
		},
	}).Build()
	events := record.NewFakeRecorder(teamsMigrationEventBuffer)
	r := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, Recorder: events}

	if _, err := r.Reconcile(context.Background(), ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}); !apierrors.IsServiceUnavailable(err) {
		t.Fatalf("Reconcile = %v, want the patch's error", err)
	}
	hold := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: holdConfigMapName(agent)}, hold); err != nil {
		t.Fatalf("the hold ConfigMap is not written when the rewrite fails: %v", err)
	}
	if _, ok := hold.Data[holdKey]; !ok {
		t.Errorf("the hold ConfigMap has no %s: %v", holdKey, hold.Data)
	}
	stored := storedPlatformAgent(t, cl, agent)
	if got := storedTeamsBackend(stored); got != teamsBackendRetired {
		t.Errorf("stored backend = %q after the failed patch, want %q unchanged", got, teamsBackendRetired)
	}
	if len(stored.Finalizers) != 0 {
		t.Errorf("finalizers = %v, want the pass to stop before it adds one", stored.Finalizers)
	}
}

// The order of the pass: the rewrite is the first write of the PlatformAgent,
// and the pass returns after it. The next pass makes the write the first one
// held back: the finalizer add on a live object, the finalizer removal on an
// object on its way out.
func TestTheTeamsBackendRewriteIsTheFirstWriteOfThePlatformAgentInAPass(t *testing.T) {
	rewrite := teamsMigrationWritePatchPrefix + teamsMigrationPatchJSON
	for name, agent := range map[string]*agentv1alpha1.PlatformAgent{
		"a live object":            teamsBackendAgent(teamsBackendRetired),
		"an object on its way out": deletingTeamsBackendAgent(),
	} {
		t.Run(name, func(t *testing.T) {
			deleting := agent.DeletionTimestamp != nil
			before := append([]string(nil), agent.Finalizers...)
			writes := &platformAgentWrites{}
			r, cl, events := teamsMigrationReconciler(agent, writes)

			teamsMigrationPass(t, r, agent)
			if want := []string{rewrite}; !reflect.DeepEqual(writes.writes, want) {
				t.Fatalf("writes of the PlatformAgent in the first pass = %q, want the rewrite alone: %q", writes.writes, want)
			}
			stored := storedPlatformAgent(t, cl, agent)
			if got := storedTeamsBackend(stored); got != teamsBackendGateway {
				t.Errorf("stored backend = %q after the first pass, want %q", got, teamsBackendGateway)
			}
			if !reflect.DeepEqual(append([]string(nil), stored.Finalizers...), before) {
				t.Errorf("finalizers = %v after the first pass, want %v: the pass returns after the rewrite", stored.Finalizers, before)
			}
			if got := eventsWithReason(events, teamsBackendMigratedReason); len(got) != 1 {
				t.Errorf("the first pass recorded %v, want one %s Event", got, teamsBackendMigratedReason)
			}

			teamsMigrationPass(t, r, agent)
			if want := []string{rewrite, teamsMigrationWriteUpdate}; !reflect.DeepEqual(writes.writes, want) {
				t.Fatalf("writes of the PlatformAgent after the second pass = %q, want %q", writes.writes, want)
			}
			if got := eventsWithReason(events, teamsBackendMigratedReason); len(got) != 0 {
				t.Errorf("the second pass recorded %v again", got)
			}
			gone := &agentv1alpha1.PlatformAgent{}
			err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), gone)
			if deleting && !apierrors.IsNotFound(err) {
				t.Errorf("the object on its way out is still there after the second pass (finalizers %v, err %v)", gone.Finalizers, err)
			}
			if !deleting && (err != nil || !reflect.DeepEqual(gone.Finalizers, []string{platformAgentFinalizer})) {
				t.Errorf("finalizers = %v (err %v) after the second pass, want %s added", gone.Finalizers, err, platformAgentFinalizer)
			}
		})
	}
}

// On a server that refuses each write that leaves "hermes" in place, as
// Kubernetes 1.29 does, the deletion intercept alone cannot remove the
// finalizer, and the object would stay Terminating. The pass rewrites the
// value first, so the next pass removes the finalizer and the object goes.
func TestAnObjectOnItsWayOutIsRewrittenBeforeItsFinalizerGoes(t *testing.T) {
	t.Run("the deletion intercept alone is refused", func(t *testing.T) {
		agent := deletingTeamsBackendAgent()
		r, cl, _ := teamsMigrationReconciler(agent, &platformAgentWrites{refuseKeptRetired: true})
		if _, err := r.handleDeletion(context.Background(), agent); !apierrors.IsInvalid(err) {
			t.Fatalf("handleDeletion = %v, want the finalizer removal refused as invalid", err)
		}
		if stored := storedPlatformAgent(t, cl, agent); !reflect.DeepEqual(stored.Finalizers, []string{platformAgentFinalizer}) {
			t.Errorf("finalizers = %v, want the finalizer still held", stored.Finalizers)
		}
	})

	t.Run("the pass rewrites, then the finalizer goes", func(t *testing.T) {
		agent := deletingTeamsBackendAgent()
		writes := &platformAgentWrites{refuseKeptRetired: true}
		r, cl, _ := teamsMigrationReconciler(agent, writes)

		teamsMigrationPass(t, r, agent)
		stored := storedPlatformAgent(t, cl, agent)
		if got := storedTeamsBackend(stored); got != teamsBackendGateway {
			t.Fatalf("stored backend = %q after the first pass, want %q", got, teamsBackendGateway)
		}
		if stored.DeletionTimestamp == nil || !reflect.DeepEqual(stored.Finalizers, []string{platformAgentFinalizer}) {
			t.Errorf("after the first pass: deletion timestamp %v, finalizers %v; want both still there", stored.DeletionTimestamp, stored.Finalizers)
		}

		teamsMigrationPass(t, r, agent)
		if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), &agentv1alpha1.PlatformAgent{}); !apierrors.IsNotFound(err) {
			t.Errorf("the object is still there after the second pass: %v", err)
		}
		if want := []string{teamsMigrationWritePatchPrefix + teamsMigrationPatchJSON, teamsMigrationWriteUpdate}; !reflect.DeepEqual(writes.writes, want) {
			t.Errorf("writes of the PlatformAgent = %q, want %q", writes.writes, want)
		}
	})
}

// An object that holds the retired spec.mode and the retired backend ends
// with both rewritten, in two passes: the backend first, then the mode, each
// with its own Event once; the third pass adds the finalizer. The backend
// goes first because a server that refuses a kept "hermes" would refuse the
// mode's patch too. (With the admission webhook on, its defaulter sets the
// mode in the same write as the backend's patch, and the mode step then
// finds nothing to do.)
func TestARetiredModeAndARetiredTeamsBackendAreBothRewritten(t *testing.T) {
	const retiredMode = "today"
	for name, refuseKeptRetired := range map[string]bool{
		"a server that tolerates the stored value": false,
		"a server that refuses a kept hermes":      true,
	} {
		t.Run(name, func(t *testing.T) {
			agent := teamsBackendAgent(teamsBackendRetired)
			agent.Spec.Mode = ptr.To(retiredMode)
			writes := &platformAgentWrites{refuseKeptRetired: refuseKeptRetired}
			r, cl, events := teamsMigrationReconciler(agent, writes)

			teamsMigrationPass(t, r, agent)
			stored := storedPlatformAgent(t, cl, agent)
			if got := storedTeamsBackend(stored); got != teamsBackendGateway {
				t.Errorf("stored backend = %q after the first pass, want %q", got, teamsBackendGateway)
			}
			if got := ptr.Deref(stored.Spec.Mode, ""); got != retiredMode {
				t.Errorf("spec.mode = %q after the first pass, want %q: the pass returns after the backend's rewrite", got, retiredMode)
			}
			first := eventsOf(events)

			teamsMigrationPass(t, r, agent)
			stored = storedPlatformAgent(t, cl, agent)
			if got := ptr.Deref(stored.Spec.Mode, ""); got != agentv1alpha1.PlatformAgentModeNext {
				t.Errorf("spec.mode = %q after the second pass, want %q", got, agentv1alpha1.PlatformAgentModeNext)
			}
			if got := storedTeamsBackend(stored); got != teamsBackendGateway {
				t.Errorf("stored backend = %q after the second pass, want %q", got, teamsBackendGateway)
			}
			second := eventsOf(events)

			teamsMigrationPass(t, r, agent)
			if stored := storedPlatformAgent(t, cl, agent); !reflect.DeepEqual(stored.Finalizers, []string{platformAgentFinalizer}) {
				t.Errorf("finalizers = %v after the third pass, want %s added", stored.Finalizers, platformAgentFinalizer)
			}
			third := eventsOf(events)

			count := func(events []string, reason string) int {
				n := 0
				for _, e := range events {
					if strings.Contains(e, "Normal "+reason+" ") {
						n++
					}
				}
				return n
			}
			for _, pass := range []struct {
				name          string
				events        []string
				backend, mode int
			}{
				{"first", first, 1, 0},
				{"second", second, 0, 1},
				{"third", third, 0, 0},
			} {
				if b, m := count(pass.events, teamsBackendMigratedReason), count(pass.events, modeMigratedReason); b != pass.backend || m != pass.mode {
					t.Errorf("the %s pass recorded %d %s and %d %s Events, want %d and %d: %v", pass.name, b, teamsBackendMigratedReason, m, modeMigratedReason, pass.backend, pass.mode, pass.events)
				}
			}
			want := []string{
				teamsMigrationWritePatchPrefix + teamsMigrationPatchJSON,
				teamsMigrationWritePatchPrefix + modeMigrationPatch,
				teamsMigrationWriteUpdate,
			}
			if !reflect.DeepEqual(writes.writes, want) {
				t.Errorf("writes of the PlatformAgent = %q, want %q", writes.writes, want)
			}
		})
	}
}
