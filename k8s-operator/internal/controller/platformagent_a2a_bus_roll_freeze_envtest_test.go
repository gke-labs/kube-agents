package controller

import (
	"context"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// #8688, against a real API server: the freeze's partition is owned by its
// own field manager. The operator's apply of the bus StatefulSet, which
// renders no update strategy under fieldOwner (the shape of every operator
// from before this change), leaves it as it stands; only the freeze's
// manager moves it. So a freeze survives a rollback to an older operator.
func TestTheRollFreezeSurvivesTheOperatorsOwnApplyEnvtest(t *testing.T) {
	cl, scheme := startEnvtest(t)
	ctx := context.Background()
	agent := a2aTestAgent()
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: agent.Namespace}}); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	apply := func() {
		t.Helper()
		if err := r.applyManaged(ctx, agent, buildA2ANATSStatefulSet(agent, "h")); err != nil {
			t.Fatalf("operator apply: %v", err)
		}
	}
	read := func() *appsv1.StatefulSet {
		t.Helper()
		sts := &appsv1.StatefulSet{}
		if err := cl.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); err != nil {
			t.Fatal(err)
		}
		return sts
	}
	apply()
	sts := read()
	replicas := *sts.Spec.Replicas
	if err := r.setA2ABusRollFreeze(ctx, agent, sts, true); err != nil {
		t.Fatal(err)
	}
	if p := a2aBusRollPartition(read()); p != replicas {
		t.Fatalf("partition %d after the freeze, want %d", p, replicas)
	}
	// The operator applies again, as an older one does on every pass.
	apply()
	sts = read()
	if p := a2aBusRollPartition(sts); p != replicas {
		t.Fatalf("partition %d after the operator's own apply, want it kept at %d", p, replicas)
	}
	for _, mf := range sts.ManagedFields {
		if mf.Manager == fieldOwner && mf.FieldsV1 != nil && containsPartition(string(mf.FieldsV1.Raw)) {
			t.Errorf("%s owns the partition: %s", fieldOwner, mf.FieldsV1.Raw)
		}
	}
	if err := r.setA2ABusRollFreeze(ctx, agent, sts, false); err != nil {
		t.Fatal(err)
	}
	if p := a2aBusRollPartition(read()); p != 0 {
		t.Fatalf("partition %d after the release, want 0", p)
	}
}

func containsPartition(fields string) bool {
	return strings.Contains(fields, `"f:partition"`)
}
