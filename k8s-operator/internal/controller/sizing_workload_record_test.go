package controller

import (
	"context"
	"encoding/json"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

// admittedWithAStaleEphemeralStorageRequest rewrites the sized workloads the
// way a GKE Autopilot cluster with Pod bursting holds an install made when
// the broker's ephemeral-storage limit was 2Gi: the request of that time is
// still on the template, the limit the render writes now is lowered to it,
// and the autopilot.gke.io/resource-adjustment record is on the workload's
// own metadata, not on its pod template. CPU and memory stay as written.
func admittedWithAStaleEphemeralStorageRequest(objs []client.Object) []client.Object {
	stale := resource.MustParse("2Gi")
	admit := func(annotations *map[string]string, containers, initContainers []corev1.Container) {
		recordOf := func(list []corev1.Container) []autopilotAdjustedContainer {
			var entries []autopilotAdjustedContainer
			for _, container := range list {
				rr := container.Resources.DeepCopy()
				entries = append(entries, autopilotAdjustedContainer{Name: container.Name, Requests: rr.Requests, Limits: rr.Limits})
			}
			return entries
		}
		lower := func(list []corev1.Container) {
			for i := range list {
				rr := &list[i].Resources
				limit, limited := rr.Limits[corev1.ResourceEphemeralStorage]
				if !limited || rr.Requests == nil || limit.Cmp(stale) <= 0 {
					continue
				}
				rr.Requests[corev1.ResourceEphemeralStorage] = stale.DeepCopy()
				rr.Limits[corev1.ResourceEphemeralStorage] = stale.DeepCopy()
			}
		}
		record := struct {
			Input    autopilotAdjustmentSide `json:"input"`
			Output   autopilotAdjustmentSide `json:"output"`
			Modified bool                    `json:"modified"`
		}{Input: autopilotAdjustmentSide{Containers: recordOf(containers), InitContainers: recordOf(initContainers)}, Modified: true}
		lower(containers)
		lower(initContainers)
		record.Output = autopilotAdjustmentSide{Containers: recordOf(containers), InitContainers: recordOf(initContainers)}
		raw, err := json.Marshal(record)
		if err != nil {
			panic(err)
		}
		if *annotations == nil {
			*annotations = map[string]string{}
		}
		(*annotations)[autopilotResourceAdjustmentAnnotation] = string(raw)
	}
	for _, obj := range objs {
		switch workload := obj.(type) {
		case *appsv1.Deployment:
			admit(&workload.Annotations, workload.Spec.Template.Spec.Containers, workload.Spec.Template.Spec.InitContainers)
		case *appsv1.StatefulSet:
			admit(&workload.Annotations, workload.Spec.Template.Spec.Containers, workload.Spec.Template.Spec.InitContainers)
		}
	}
	return objs
}

// recordMovedToTheWorkload moves each template's record of an Autopilot
// rewrite (autopilotClamped) to the workload's own metadata, where GKE
// writes it.
func recordMovedToTheWorkload(objs []client.Object) []client.Object {
	move := func(annotations *map[string]string, template *corev1.PodTemplateSpec) {
		if *annotations == nil {
			*annotations = map[string]string{}
		}
		(*annotations)[autopilotResourceAdjustmentAnnotation] = template.Annotations[autopilotResourceAdjustmentAnnotation]
		delete(template.Annotations, autopilotResourceAdjustmentAnnotation)
	}
	for _, obj := range objs {
		switch workload := obj.(type) {
		case *appsv1.Deployment:
			move(&workload.Annotations, &workload.Spec.Template)
		case *appsv1.StatefulSet:
			move(&workload.Annotations, &workload.Spec.Template)
		}
	}
	return objs
}

func sizingRecordReconciler(agent client.Object, workloads []client.Object) *PlatformAgentReconciler {
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append([]client.Object{agent}, workloads...)...).Build()
	return &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme, autopilot: true, autopilotResolved: true}
}

// The broker's rows limit ephemeral-storage and do not request it. A
// Deployment admitted when the limit was lower keeps the request Autopilot's
// admission wrote then, which no field manager owns, and Autopilot lowers
// the new limit to it. The render states the request so the operator's apply
// owns the field and moves it with the limit.
func TestTheBrokerContainerRequestsItsEphemeralStorageLimit(t *testing.T) {
	t.Parallel()
	for _, tier := range []sizingTier{sizingTierSmall, sizingTierMedium, sizingTierFleet} {
		agent := sizingAgent(sizingProfileAuto, tier.String(), nil, nil)
		got := buildCredentialProxyContainer(agent).Resources
		limit, limited := got.Limits[corev1.ResourceEphemeralStorage]
		request, requested := got.Requests[corev1.ResourceEphemeralStorage]
		if !limited || !requested || request.Cmp(limit) != 0 {
			t.Errorf("tier %s: ephemeral-storage request %v (set %v), limit %v (set %v), want the request equal to the limit", tier, request.String(), requested, limit.String(), limited)
		}
	}
}

func TestAnEphemeralStorageRequestOfTheCRStands(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	agent.Spec.Deployment.CredentialProxy = &agentv1alpha1.CredentialProxySpec{Resources: &corev1.ResourceRequirements{
		Requests: corev1.ResourceList{corev1.ResourceEphemeralStorage: resource.MustParse("3Gi")},
	}}
	got := buildCredentialProxyContainer(agent).Resources.Requests[corev1.ResourceEphemeralStorage]
	if got.Cmp(resource.MustParse("3Gi")) != 0 {
		t.Fatalf("ephemeral-storage request = %s, want the CR's 3Gi", got.String())
	}
}

func TestResourcesWithNoEphemeralStorageLimitGetNoRequest(t *testing.T) {
	t.Parallel()
	got := withEphemeralStorageRequest(corev1.ResourceRequirements{Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("1Gi")}})
	if _, requested := got.Requests[corev1.ResourceEphemeralStorage]; requested {
		t.Fatalf("requests = %v, want no ephemeral-storage request", got.Requests)
	}
}

// The template the render writes settles at its own tier, and the stale
// shape does not: its broker runs under the row's ephemeral-storage limit.
// This holds without the rendered request too; it keeps the settled check
// from counting the stale shape as the row's.
func TestATierSettlesOnTheRenderedTemplateAndNotOnAStaleEphemeralStorageRequest(t *testing.T) {
	t.Parallel()
	for _, tier := range []sizingTier{sizingTierSmall, sizingTierMedium, sizingTierFleet} {
		agent := sizingAgent(sizingProfileAuto, tier.String(), nil, nil)
		rendered := sizedWorkloadsOn(agent, tier, true)
		proxy := rendered[0].(*appsv1.Deployment)
		proxy.Spec.Template.Spec.Containers[0].Resources = buildCredentialProxyContainerForPlugins(agent, nil, brokerCallerOwnership{}, credentialProxyProfileConfig{}, true).Resources
		if got := sizingRecordReconciler(agent, rendered).sizingTierUnsettledWorkload(context.Background(), agent, tier); got != "" {
			t.Errorf("tier %s: the rendered templates read as unsettled on %q", tier, got)
		}
		stale := admittedWithAStaleEphemeralStorageRequest(sizedWorkloadsOn(agent, tier, true))
		if got := sizingRecordReconciler(agent, stale).sizingTierUnsettledWorkload(context.Background(), agent, tier); got != "Deployment/"+credentialProxyName(agent) {
			t.Errorf("tier %s: sizingTierUnsettledWorkload = %q, want the broker Deployment: its ephemeral-storage limit is under the row", tier, got)
		}
	}
}

// Without Pod bursting Autopilot lowers every CPU and memory limit to its
// request and records it on the workload. The settled check reads the record
// there and counts those limits as the row's.
func TestATierSettlesOnAClampRecordedOnTheWorkload(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileMedium, nil, nil)
	workloads := recordMovedToTheWorkload(autopilotClamped(sizedWorkloadsOn(agent, sizingTierMedium, true)))
	r := sizingRecordReconciler(agent, workloads)
	if got := r.sizingTierUnsettledWorkload(context.Background(), agent, sizingTierMedium); got != "" {
		t.Fatalf("sizingTierUnsettledWorkload = %q, want settled: the record of the clamp is on the workload", got)
	}
}

func TestTheClampFlagReadsTheRecordOnTheWorkload(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	for name, tc := range map[string]struct {
		workloads []client.Object
		want      bool
	}{
		// Without bursting every CPU and memory limit is lowered: the step
		// counts limits at requests.
		"a clamp of CPU and memory recorded on the workload": {recordMovedToTheWorkload(autopilotClamped(sizedWorkloadsOn(agent, sizingTierSmall, true))), true},
		// With bursting only ephemeral-storage is lowered: the step counts
		// the rows' CPU and memory limits as written.
		"ephemeral-storage alone lowered": {admittedWithAStaleEphemeralStorageRequest(sizedWorkloadsOn(agent, sizingTierSmall, true)), false},
	} {
		r := sizingRecordReconciler(agent, tc.workloads)
		if got := r.sizingRunningLimitsClamped(context.Background(), agent); got != tc.want {
			t.Errorf("%s: sizingRunningLimitsClamped = %v, want %v", name, got, tc.want)
		}
	}
}

// Autopilot does not remove its record when a later apply is admitted
// unchanged. The record of the stale shape stays on a broker Deployment that
// now carries the row's figures, and it says nothing about them.
func TestARecordOfAnEarlierRewriteIsNotAClampOfTheTemplateNow(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	earlier := recordMovedToTheWorkload(autopilotClamped(sizedWorkloadsOn(agent, sizingTierSmall, true)))
	now := sizedWorkloadsOn(agent, sizingTierSmall, true)
	for i, obj := range now {
		obj.SetAnnotations(earlier[i].GetAnnotations())
	}
	r := sizingRecordReconciler(agent, now)
	if r.sizingRunningLimitsClamped(context.Background(), agent) {
		t.Fatal("sizingRunningLimitsClamped = true on templates that carry the rows' limits: the record is of an earlier rewrite")
	}
}

// A later row can carry the limit an earlier clamp left: the medium
// agent-api-auth row clamps to the memory limit the small row writes over a
// lower request. The limit alone matches the record; the request does not.
func TestARecordOfAnEarlierClampIsNotAClampOfALowerRowWithTheSameLimit(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileSmall, nil, nil)
	earlier := recordMovedToTheWorkload(autopilotClamped(sizedWorkloadsOn(agent, sizingTierMedium, true)))
	now := sizedWorkloadsOn(agent, sizingTierSmall, true)
	for i, obj := range now {
		obj.SetAnnotations(earlier[i].GetAnnotations())
	}
	r := sizingRecordReconciler(agent, now)
	if r.sizingRunningLimitsClamped(context.Background(), agent) {
		t.Fatal("sizingRunningLimitsClamped = true on the small rows: the record is of the medium rows' clamp")
	}
}

// The flag is true when any one sized workload shows the clamp, so each
// workload's record is read on its own. At the fleet tier each of the three
// rows has a limit above its request for the clamp to lower.
func TestTheClampFlagReadsEachWorkloadsRecord(t *testing.T) {
	t.Parallel()
	agent := sizingAgent(sizingProfileAuto, sizingProfileFleet, nil, nil)
	for keep := range sizedWorkloadsOn(agent, sizingTierFleet, true) {
		clampedSet := recordMovedToTheWorkload(autopilotClamped(sizedWorkloadsOn(agent, sizingTierFleet, true)))
		written := sizedWorkloadsOn(agent, sizingTierFleet, true)
		written[keep] = clampedSet[keep]
		r := sizingRecordReconciler(agent, written)
		if !r.sizingRunningLimitsClamped(context.Background(), agent) {
			t.Errorf("sizingRunningLimitsClamped = false with the clamp recorded on %s alone", written[keep].GetName())
		}
	}
}
