package dispatch

import (
	"context"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const migratedTriggerJSON = `{"name":"schedule/nightly-digest","origin":"migrated"}`

// A migrated schedule's run (#9880) binds no report stream, so it is no report
// run: with no cluster for its credential it is refused at admission, with its
// reason, and never reaches the mint. With a cluster it is admitted with its
// trigger.
func TestAMigratedRunWithNoClusterIsRefusedAtAdmission(t *testing.T) {
	t.Parallel()
	d := &Dispatcher{cfg: testConfig(), verifier: &fakeVerifier{}, verified: map[holdKey]permit{}, jobs: newFakeJobs(0), pool: NewStaticPool(), breakers: newBreakers(), now: time.Now}
	prof := testProfile("tse", 1, "read", "unattended")
	prof.JobTemplateRef = &lib.DispatchJobTemplateRef{Hash: "h1", PerTier: true}
	snap := lib.DispatchConfig{Namespace: "kubeagents-system", Profiles: []lib.DispatchProfile{prof}}
	hk := holdKey{"tse", "unattended", lib.SubmitKindTop, "task-1"}

	del := &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-ok", migratedTriggerJSON, nil)}
	if _, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now()); err != nil || ref == nil || ref.reason != ReasonParametersInvalid {
		t.Fatalf("a migrated run with no cluster: refusal %+v, err %v; want %s", ref, err, ReasonParametersInvalid)
	}

	del = &envDelivery{env: triggeredEnv(t, "tse", "task-1", "cap-ok", migratedTriggerJSON, clusterParams)}
	adm, ref, err := d.admit(context.Background(), quietLog(), del, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("a migrated run with a cluster: refusal %+v, err %v", ref, err)
	}
	if adm.trigger == nil || adm.trigger.Origin != lib.TriggerOriginMigrated || adm.cluster == nil {
		t.Fatalf("admitted trigger %+v, cluster %+v", adm.trigger, adm.cluster)
	}
}
