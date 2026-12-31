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
	"errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"slices"
	"strings"
	"testing"
	"unicode/utf8"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func managedEntry(manager string, op metav1.ManagedFieldsOperationType, fields string) metav1.ManagedFieldsEntry {
	return metav1.ManagedFieldsEntry{
		Manager:    manager,
		Operation:  op,
		FieldsType: "FieldsV1",
		FieldsV1:   fieldsV1Of([]byte(fields)),
	}
}

func foreignDisplays(fields []foreignField) []string {
	var out []string
	for _, f := range fields {
		out = append(out, f.display()+" by "+strings.Join(f.managers, ","))
	}
	return out
}

// TestFindForeignTemplateFieldsReadsFieldsV1 covers the fieldsV1 shapes the
// walk reads: a container keyed by name, its env by name and mounts by
// mountPath, an atomic list, a nested struct, a pod volume, leaves and a
// field no list names (resources); what both sides own is the operator's;
// template metadata and replicas, outside the pod spec, are out of scope; and only the operator's Apply counts as its own.
func TestFindForeignTemplateFieldsReadsFieldsV1(t *testing.T) {
	ours := managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:replicas": {}, "f:template": {"f:spec": {
			"f:containers": {"k:{\"name\":\"broker\"}": {".": {}, "f:name": {}, "f:image": {},
				"f:env": {"k:{\"name\":\"SHARED\"}": {".": {}, "f:name": {}, "f:value": {}}},
				"f:securityContext": {"f:runAsNonRoot": {}, "f:capabilities": {"f:drop": {}}}}},
			"f:volumes": {"k:{\"name\":\"ours\"}": {".": {}, "f:name": {}}},
			"f:serviceAccountName": {}
		}}}}`)
	foreign := managedEntry("intruder", metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:replicas": {}, "f:template": {"f:metadata": {"f:annotations": {"f:x": {}}}, "f:spec": {
			"f:containers": {
				"k:{\"name\":\"broker\"}": {".": {}, "f:name": {},
					"f:env": {"k:{\"name\":\"SHARED\"}": {".": {}, "f:name": {}, "f:value": {}},
					          "k:{\"name\":\"TOKEN\"}": {".": {}, "f:name": {}, "f:value": {}}},
					"f:envFrom": {},
					"f:command": {},
					"f:volumeMounts": {"k:{\"mountPath\":\"/x\"}": {".": {}, "f:mountPath": {}, "f:name": {}}},
					"f:securityContext": {"f:runAsNonRoot": {}, "f:privileged": {}, "f:capabilities": {"f:drop": {}, "f:add": {}}},
					"f:resources": {"f:limits": {}}},
				"k:{\"name\":\"sidecar\"}": {".": {}, "f:name": {}, "f:image": {}}},
			"f:initContainers": {"k:{\"name\":\"init\"}": {".": {}, "f:name": {}}},
			"f:volumes": {"k:{\"name\":\"ours\"}": {".": {}, "f:name": {}}, "k:{\"name\":\"stolen\"}": {".": {}, "f:name": {}, "f:hostPath": {}}},
			"f:securityContext": {"f:runAsUser": {}},
			"f:serviceAccountName": {},
			"f:hostNetwork": {}
		}}}}`)
	// A writer calling itself the operator through an Update is not the
	// operator's render.
	impostor := managedEntry(fieldOwner, metav1.ManagedFieldsOperationUpdate, `{
		"f:spec": {"f:template": {"f:spec": {"f:containers": {"k:{\"name\":\"broker\"}": {
			"f:args": {}}}}}}}`)
	status := managedEntry("intruder", metav1.ManagedFieldsOperationUpdate, `{"f:status": {"f:replicas": {}}}`)
	status.Subresource = "status"

	got, err := findForeignTemplateFields([]metav1.ManagedFieldsEntry{ours, foreign, impostor, status}, foreignFieldScope{})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{
		"spec.template.spec.containers[name=\"broker\"].args by " + fieldOwner,
		"spec.template.spec.containers[name=\"broker\"].command by intruder",
		"spec.template.spec.containers[name=\"broker\"].env[name=\"TOKEN\"] by intruder",
		"spec.template.spec.containers[name=\"broker\"].envFrom by intruder",
		"spec.template.spec.containers[name=\"broker\"].resources by intruder",
		"spec.template.spec.containers[name=\"broker\"].securityContext.capabilities.add by intruder",
		"spec.template.spec.containers[name=\"broker\"].securityContext.privileged by intruder",
		"spec.template.spec.containers[name=\"broker\"].volumeMounts[mountPath=\"/x\"] by intruder",
		"spec.template.spec.containers[name=\"sidecar\"] by intruder",
		"spec.template.spec.initContainers[name=\"init\"] by intruder",
		"spec.template.spec.hostNetwork by intruder",
		"spec.template.spec.securityContext by intruder",
		"spec.template.spec.volumes[name=\"stolen\"] by intruder",
	}
	gotDisplays := foreignDisplays(got)
	slices.Sort(gotDisplays)
	slices.Sort(want)
	if !slices.Equal(gotDisplays, want) {
		t.Errorf("foreign fields:\n got %q\nwant %q", gotDisplays, want)
	}
}

// TestFindForeignTemplateFieldsReadsTheWiderScope: host namespaces, the
// token mount, DNS and host aliases on the pod; lifecycle and probes on a
// container; and foreign fields inside entries the operator owns: an env
// entry's valueFrom, a mount's subPath and readOnly, a volume's source field.
func TestFindForeignTemplateFieldsReadsTheWiderScope(t *testing.T) {
	ours := managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:template": {"f:spec": {
			"f:containers": {"k:{\"name\":\"broker\"}": {".": {}, "f:name": {},
				"f:env": {"k:{\"name\":\"A\"}": {".": {}, "f:name": {}, "f:value": {}}},
				"f:volumeMounts": {"k:{\"mountPath\":\"/cfg\"}": {".": {}, "f:mountPath": {}, "f:name": {}}},
				"f:readinessProbe": {"f:httpGet": {"f:path": {}, "f:port": {}}}}},
			"f:volumes": {"k:{\"name\":\"cfg\"}": {".": {}, "f:name": {}, "f:configMap": {"f:name": {}}}},
			"f:dnsPolicy": {}
		}}}}`)
	foreign := managedEntry("intruder", metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:template": {"f:spec": {
			"f:containers": {"k:{\"name\":\"broker\"}": {".": {}, "f:name": {},
				"f:env": {"k:{\"name\":\"A\"}": {".": {}, "f:name": {}, "f:valueFrom": {"f:secretKeyRef": {"f:name": {}, "f:key": {}}}}},
				"f:volumeMounts": {"k:{\"mountPath\":\"/cfg\"}": {".": {}, "f:mountPath": {}, "f:subPath": {}, "f:readOnly": {}}},
				"f:readinessProbe": {"f:httpGet": {"f:path": {}}, "f:exec": {"f:command": {}}},
				"f:livenessProbe": {"f:exec": {"f:command": {}}},
				"f:lifecycle": {"f:postStart": {}}}},
			"f:volumes": {"k:{\"name\":\"cfg\"}": {".": {}, "f:name": {}, "f:configMap": {"f:name": {}, "f:items": {}}}},
			"f:hostPID": {}, "f:hostNetwork": {}, "f:hostIPC": {}, "f:shareProcessNamespace": {},
			"f:automountServiceAccountToken": {}, "f:dnsPolicy": {}, "f:dnsConfig": {"f:nameservers": {}},
			"f:hostAliases": {"k:{\"ip\":\"10.0.0.1\"}": {".": {}, "f:ip": {}, "f:hostnames": {}}}
		}}}}`)
	got, err := findForeignTemplateFields([]metav1.ManagedFieldsEntry{ours, foreign}, foreignFieldScope{})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{
		"spec.template.spec.automountServiceAccountToken by intruder",
		"spec.template.spec.containers[name=\"broker\"].env[name=\"A\"].valueFrom by intruder",
		"spec.template.spec.containers[name=\"broker\"].lifecycle by intruder",
		"spec.template.spec.containers[name=\"broker\"].livenessProbe by intruder",
		"spec.template.spec.containers[name=\"broker\"].readinessProbe.exec by intruder",
		"spec.template.spec.containers[name=\"broker\"].volumeMounts[mountPath=\"/cfg\"].readOnly by intruder",
		"spec.template.spec.containers[name=\"broker\"].volumeMounts[mountPath=\"/cfg\"].subPath by intruder",
		"spec.template.spec.dnsConfig by intruder",
		"spec.template.spec.hostAliases[ip=\"10.0.0.1\"] by intruder",
		"spec.template.spec.hostIPC by intruder",
		"spec.template.spec.hostNetwork by intruder",
		"spec.template.spec.hostPID by intruder",
		"spec.template.spec.shareProcessNamespace by intruder",
		"spec.template.spec.volumes[name=\"cfg\"].configMap.items by intruder",
	}
	gotDisplays := foreignDisplays(got)
	slices.Sort(gotDisplays)
	slices.Sort(want)
	if !slices.Equal(gotDisplays, want) {
		t.Errorf("foreign fields:\n got %q\nwant %q", gotDisplays, want)
	}

	// An atomic hostAliases (older API servers) is read whole.
	atomic := managedEntry("intruder", metav1.ManagedFieldsOperationUpdate, `{"f:spec":{"f:template":{"f:spec":{"f:hostAliases":{}}}}}`)
	got, err = findForeignTemplateFields([]metav1.ManagedFieldsEntry{atomic}, foreignFieldScope{})
	if err != nil {
		t.Fatal(err)
	}
	if d := foreignDisplays(got); !slices.Equal(d, []string{"spec.template.spec.hostAliases by intruder"}) {
		t.Errorf("atomic hostAliases: got %q", d)
	}
}

// TestFindForeignTemplateFieldsCoversAnyPodSpecField: fields no list ever
// named (nodeSelector, imagePullSecrets, a container port, tolerations) are
// found like any other, a keyed list the operator lacks entry by entry; and
// kube-controller-manager's status and revision-annotation entries are not
// read as pod-spec ownership.
func TestFindForeignTemplateFieldsCoversAnyPodSpecField(t *testing.T) {
	ours := managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:template": {"f:spec": {"f:containers": {"k:{\"name\":\"broker\"}": {".": {}, "f:name": {}}}}}}}`)
	foreign := managedEntry("intruder", metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:template": {"f:spec": {
			"f:nodeSelector": {"f:pool": {}},
			"f:imagePullSecrets": {"k:{\"name\":\"stolen\"}": {".": {}, "f:name": {}}},
			"f:tolerations": {},
			"f:containers": {"k:{\"name\":\"broker\"}": {".": {}, "f:name": {},
				"f:ports": {"k:{\"containerPort\":9999,\"protocol\":\"TCP\"}": {".": {}, "f:containerPort": {}, "f:protocol": {}}}}}
		}}}}`)
	kcmStatus := managedEntry("kube-controller-manager", metav1.ManagedFieldsOperationUpdate, `{"f:status": {"f:replicas": {}, "f:conditions": {}}}`)
	kcmStatus.Subresource = "status"
	kcmMeta := managedEntry("kube-controller-manager", metav1.ManagedFieldsOperationUpdate, `{"f:metadata": {"f:annotations": {"f:deployment.kubernetes.io/revision": {}}}}`)
	rollout := managedEntry("kubectl-rollout", metav1.ManagedFieldsOperationUpdate, `{"f:spec": {"f:template": {"f:metadata": {"f:annotations": {"f:kubectl.kubernetes.io/restartedAt": {}}}}}}`)
	got, err := findForeignTemplateFields([]metav1.ManagedFieldsEntry{ours, foreign, kcmStatus, kcmMeta, rollout}, foreignFieldScope{templateMetadata: true})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{
		"spec.template.spec.containers[name=\"broker\"].ports[containerPort=9999,protocol=\"TCP\"] by intruder",
		"spec.template.spec.imagePullSecrets[name=\"stolen\"] by intruder",
		"spec.template.spec.nodeSelector by intruder",
		"spec.template.spec.tolerations by intruder",
	}
	gotDisplays := foreignDisplays(got)
	slices.Sort(gotDisplays)
	if !slices.Equal(gotDisplays, want) {
		t.Errorf("foreign fields:\n got %q\nwant %q", gotDisplays, want)
	}
}

// TestFindForeignTemplateFieldsReadsMetadataAndPaused: in strip scope the pod
// template's labels and annotations are read key by key, except the rollout
// annotation and a label the selector uses; spec.paused is read in either
// scope; report scope leaves template metadata alone.
func TestFindForeignTemplateFieldsReadsMetadataAndPaused(t *testing.T) {
	ours := managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:template": {"f:metadata": {"f:labels": {"f:app": {}}, "f:annotations": {"f:ours": {}}}}}}`)
	foreign := managedEntry("intruder", metav1.ManagedFieldsOperationApply, `{
		"f:spec": {"f:paused": {}, "f:template": {"f:metadata": {
			"f:labels": {"f:app": {}, "f:role": {}, "f:net.example/allow": {}},
			"f:annotations": {"f:ours": {}, "f:sidecar.istio.io/inject": {}, "f:kubectl.kubernetes.io/restartedAt": {}}}}}}`)
	entries := []metav1.ManagedFieldsEntry{ours, foreign}

	got, err := findForeignTemplateFields(entries, foreignFieldScope{templateMetadata: true, selectorLabels: map[string]bool{"app": true, "role": true}})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{
		"spec.paused by intruder",
		"spec.template.metadata.annotations.sidecar.istio.io/inject by intruder",
		"spec.template.metadata.labels.net.example/allow by intruder",
	}
	gotDisplays := foreignDisplays(got)
	slices.Sort(gotDisplays)
	if !slices.Equal(gotDisplays, want) {
		t.Errorf("strip scope:\n got %q\nwant %q", gotDisplays, want)
	}

	got, err = findForeignTemplateFields(entries, foreignFieldScope{})
	if err != nil {
		t.Fatal(err)
	}
	if d := foreignDisplays(got); !slices.Equal(d, []string{"spec.paused by intruder"}) {
		t.Errorf("report scope: got %q, want spec.paused alone", d)
	}
}

func TestSelectorLabelKeys(t *testing.T) {
	dep := &appsv1.Deployment{Spec: appsv1.DeploymentSpec{Selector: &metav1.LabelSelector{
		MatchLabels:      map[string]string{"app": "x"},
		MatchExpressions: []metav1.LabelSelectorRequirement{{Key: "tier", Operator: metav1.LabelSelectorOpExists}},
	}}}
	if got := selectorLabelKeys(dep); !got["app"] || !got["tier"] || len(got) != 2 {
		t.Errorf("selectorLabelKeys = %v", got)
	}
}

// TestFindForeignTemplateFieldsNamesEveryOwner: a node two other managers own
// is one finding naming both.
func TestFindForeignTemplateFieldsNamesEveryOwner(t *testing.T) {
	a := managedEntry("b-writer", metav1.ManagedFieldsOperationApply, `{"f:spec":{"f:template":{"f:spec":{"f:volumes":{"k:{\"name\":\"v\"}":{}}}}}}`)
	b := managedEntry("a-writer", metav1.ManagedFieldsOperationUpdate, `{"f:spec":{"f:template":{"f:spec":{"f:volumes":{"k:{\"name\":\"v\"}":{}}}}}}`)
	got, err := findForeignTemplateFields([]metav1.ManagedFieldsEntry{a, b}, foreignFieldScope{})
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 1 || !slices.Equal(got[0].managers, []string{"a-writer", "b-writer"}) {
		t.Errorf("got %+v, want one finding owned by a-writer and b-writer", got)
	}
}

func TestFindForeignTemplateFieldsRejectsBadFieldsV1(t *testing.T) {
	bad := managedEntry("x", metav1.ManagedFieldsOperationApply, `{not json`)
	if _, err := findForeignTemplateFields([]metav1.ManagedFieldsEntry{bad}, foreignFieldScope{}); err == nil {
		t.Error("unparseable fieldsV1 was accepted")
	}
}

func TestDisplayFieldsV1Path(t *testing.T) {
	for path, want := range map[string]string{
		`f:spec|f:template|f:spec|f:containers|k:{"name":"X"}|f:env|k:{"name":"Y"}`:                "spec.template.spec.containers[name=\"X\"].env[name=\"Y\"]",
		`f:spec|f:template|f:spec|f:containers|k:{"name":"X"}|f:volumeMounts|k:{"mountPath":"/x"}`: "spec.template.spec.containers[name=\"X\"].volumeMounts[mountPath=\"/x\"]",
		`f:spec|f:ports|k:{"containerPort":80,"protocol":"TCP"}`:                                   "spec.ports[containerPort=80,protocol=\"TCP\"]",
	} {
		if got := displayFieldsV1Path(strings.Split(path, "|")); got != want {
			t.Errorf("displayFieldsV1Path(%s) = %q, want %q", path, got, want)
		}
	}
}

func foreignTestDeployment() *appsv1.Deployment {
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: "broker", Namespace: "ns"},
		Spec: appsv1.DeploymentSpec{
			Selector: &metav1.LabelSelector{MatchLabels: map[string]string{"app": "broker"}},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: map[string]string{"app": "broker"}},
				Spec: corev1.PodSpec{
					ServiceAccountName: "sa",
					Containers: []corev1.Container{
						{Name: "broker", Image: "b", Env: []corev1.EnvVar{{Name: "A", Value: "1"}, {Name: "TOKEN", Value: "2"}, {Name: "C", Value: "3"}}},
						{Name: "keep", Image: "k"},
						{Name: "sidecar", Image: "s"},
					},
					Volumes: []corev1.Volume{{Name: "ours"}, {Name: "stolen"}},
				},
			},
		},
	}
}

func foreignPath(rel ...string) foreignField {
	return foreignField{path: append(slices.Clone(fieldsV1PodSpecPath), rel...), managers: []string{"intruder"}}
}

func toLive(t *testing.T, obj runtime.Object) map[string]any {
	t.Helper()
	live, err := runtime.DefaultUnstructuredConverter.ToUnstructured(obj)
	if err != nil {
		t.Fatal(err)
	}
	return live
}

// TestLiveForeignValueDropsAbsentAndEmptyAndFindsSetMembers: a node the live
// object no longer carries, or an empty struct, is nothing to report; a set
// member (v:) and a positional entry (i:) resolve to their values.
func TestLiveForeignValueDropsAbsentAndEmptyAndFindsSetMembers(t *testing.T) {
	dep := foreignTestDeployment()
	dep.Spec.Template.Spec.SecurityContext = &corev1.PodSecurityContext{}
	dep.Spec.Template.Spec.Containers[0].Args = []string{"a", "b", "c"}
	live := toLive(t, dep)
	broker := `k:{"name":"broker"}`
	if _, ok := liveForeignValue(live, foreignPath(`f:securityContext`).path); ok {
		t.Error("an empty securityContext resolved")
	}
	if _, ok := liveForeignValue(live, foreignPath(`f:volumes`, `k:{"name":"gone"}`).path); ok {
		t.Error("an absent volume resolved")
	}
	if v, ok := liveForeignValue(live, foreignPath(`f:containers`, broker, `f:args`, `v:"b"`).path); !ok || v != "b" {
		t.Errorf("set member = %v, %v", v, ok)
	}
	if v, ok := liveForeignValue(live, foreignPath(`f:containers`, broker, `f:args`, `i:2`).path); !ok || v != "c" {
		t.Errorf("positional entry = %v, %v", v, ok)
	}
}

// TestServerDefaultsAreNotReported: a scalar leaf at the API server's
// default is no finding; the same leaf at another value, and anything
// addressed as a list entry, are.
func TestServerDefaultsAreNotReported(t *testing.T) {
	dep := foreignTestDeployment()
	dep.Spec.Template.Spec.DNSPolicy = corev1.DNSClusterFirst
	dep.Spec.Template.Spec.SchedulerName = "custom"
	c := &dep.Spec.Template.Spec.Containers[0]
	c.Image = "example.com/broker:v1"
	c.ImagePullPolicy = corev1.PullIfNotPresent
	c.TerminationMessagePath = corev1.TerminationMessagePathDefault
	c.LivenessProbe = &corev1.Probe{TimeoutSeconds: 1, PeriodSeconds: 7}
	// Image "k" has no tag, so its default is Always.
	dep.Spec.Template.Spec.Containers[1].ImagePullPolicy = corev1.PullIfNotPresent
	c.Ports = []corev1.ContainerPort{{ContainerPort: 80, Protocol: corev1.ProtocolTCP}}
	c.ReadinessProbe = &corev1.Probe{ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{Scheme: corev1.URISchemeHTTP}}}
	mode := corev1.ConfigMapVolumeSourceDefaultMode
	dep.Spec.Template.Spec.Volumes = []corev1.Volume{{Name: "ours", VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{DefaultMode: &mode}}}}
	dep.Spec.Template.Spec.DeprecatedServiceAccount = "sa"
	live := toLive(t, dep)
	broker := `k:{"name":"broker"}`
	for _, tc := range []struct {
		f       foreignField
		defined bool
	}{
		{foreignPath(`f:dnsPolicy`), true},
		{foreignPath(`f:schedulerName`), false},
		{foreignPath(`f:containers`, broker, `f:imagePullPolicy`), true},
		{foreignPath(`f:containers`, `k:{"name":"keep"}`, `f:imagePullPolicy`), false},
		{foreignPath(`f:containers`, broker, `f:terminationMessagePath`), true},
		{foreignPath(`f:containers`, broker, `f:livenessProbe`, `f:timeoutSeconds`), true},
		{foreignPath(`f:containers`, broker, `f:livenessProbe`, `f:periodSeconds`), false},
		{foreignPath(`f:containers`, broker, `f:env`, `k:{"name":"A"}`), false},
		{foreignPath(`f:containers`, broker, `f:ports`, `k:{"containerPort":80,"protocol":"TCP"}`, `f:protocol`), true},
		{foreignPath(`f:containers`, broker, `f:readinessProbe`, `f:httpGet`, `f:scheme`), true},
		{foreignPath(`f:volumes`, `k:{"name":"ours"}`, `f:configMap`, `f:defaultMode`), true},
		{foreignPath(`f:serviceAccount`), true},
	} {
		v, ok := liveForeignValue(live, tc.f.path)
		if !ok {
			t.Fatalf("%s did not resolve", tc.f.display())
		}
		if got := isServerDefault(live, tc.f.path, v); got != tc.defined {
			t.Errorf("isServerDefault(%s) = %v, want %v", tc.f.display(), got, tc.defined)
		}
	}
	for image, want := range map[string]corev1.PullPolicy{
		"busybox": corev1.PullAlways, "busybox:latest": corev1.PullAlways, "busybox:1.36": corev1.PullIfNotPresent,
		"host:5000/x": corev1.PullAlways, "host:5000/x:v2": corev1.PullIfNotPresent, "x@sha256:abc": corev1.PullIfNotPresent,
	} {
		if got := imagePullPolicyDefault(image); got != want {
			t.Errorf("imagePullPolicyDefault(%s) = %s, want %s", image, got, want)
		}
	}
}

// TestForeignFieldScopeFor: which Deployments are checked, and which get
// template metadata in scope.
func TestForeignFieldScopeFor(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "pa", Namespace: "ns"}}
	dep := func(ns, name string, labels map[string]string) *appsv1.Deployment {
		return &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns, Labels: labels}}
	}
	cases := []struct {
		dep               *appsv1.Deployment
		checked, metadata bool
	}{
		{dep("ns", credentialProxyName(agent), nil), true, true},
		{dep("ns", credentialProxyExecTierName(agent), nil), true, true},
		{dep("ns", kubeProxyName(agent), nil), true, true},
		{dep("ns", teamsInboundName(agent), nil), true, true},
		{dep(profileNamespaceName(agent), profilePoolName("p", "t"), profileWorkerLabels(agent, "p", "t")), true, true},
		{dep(profileNamespaceName(agent), "other", nil), false, false},
		{dep("ns", agent.Name+"-gateway", nil), true, false},
		{dep("ns", a2aGatewayName(agent), nil), true, false},
		{dep("ns", a2aCalloutName(agent), nil), true, false},
		{dep("ns", a2aDispatcherName(agent), nil), true, false},
		{dep("ns", a2aVerifierName(agent), nil), true, false},
		{dep("ns", a2aMCPName(agent), nil), true, false},
		{dep("ns", a2aCuratorName(agent), nil), true, false},
		{dep("ns", "unrelated", nil), false, false},
		{dep("elsewhere", credentialProxyName(agent), nil), false, false},
	}
	for _, c := range cases {
		scope, checked := foreignFieldScopeFor(agent, c.dep)
		if checked != c.checked || scope.templateMetadata != c.metadata {
			t.Errorf("scope(%s/%s) = checked %v, metadata %v; want %v, %v", c.dep.Namespace, c.dep.Name, checked, scope.templateMetadata, c.checked, c.metadata)
		}
	}
}

// TestForeignTemplateFieldsMessageIsStableAndBounded: the same findings make
// the same message whatever their order, and a flood is cut under the cap.
func TestForeignTemplateFieldsMessageIsStableAndBounded(t *testing.T) {
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "d", Namespace: "ns"}}
	a, b := &foreignTemplateFields{}, &foreignTemplateFields{}
	fields := []foreignField{foreignPath(`f:volumes`, `k:{"name":"a"}`), foreignPath(`f:volumes`, `k:{"name":"b"}`), foreignPath(`f:hostPID`)}
	for i := range fields {
		a.add(dep, fields[i])
		b.add(dep, fields[len(fields)-1-i])
	}
	if a.message() != b.message() || a.message() == "" {
		t.Errorf("message depends on order or is empty:\n%q\n%q", a.message(), b.message())
	}
	flood := &foreignTemplateFields{}
	for i := range 200 {
		flood.add(dep, foreignPath(`f:volumes`, `k:{"name":"`+strings.Repeat("v", 40)+strings.Repeat("x", i)+`"}`))
	}
	if msg := flood.message(); len(msg) > foreignFieldMessageMax || !strings.Contains(msg, "more)") {
		t.Errorf("flood message is %d bytes (cap %d) or names no remainder", len(msg), foreignFieldMessageMax)
	}
	if (*foreignTemplateFields)(nil).message() != "" {
		t.Error("a nil collector reported a message")
	}
}

// TestForeignFieldRankPutsHostileFieldsFirst: a sidecar, a volume and
// hostPID rank ahead of env, scheduling, paused, other fields and labels.
func TestForeignFieldRankPutsHostileFieldsFirst(t *testing.T) {
	broker := `k:{"name":"broker"}`
	fields := []foreignField{
		{path: append(slices.Clone(fieldsV1TemplateMetadataPath), "f:labels", "f:aaa")},
		{path: append(slices.Clone(fieldsV1TemplateMetadataPath), "f:annotations", "f:inject")},
		{path: fieldsV1PausedPath},
		foreignPath(`f:priorityClassName`),
		foreignPath(`f:nodeSelector`),
		foreignPath(`f:containers`, broker, `f:volumeMounts`, `k:{"mountPath":"/x"}`),
		foreignPath(`f:containers`, broker, `f:env`, `k:{"name":"A"}`),
		foreignPath(`f:securityContext`),
		foreignPath(`f:hostPID`),
		foreignPath(`f:volumes`, `k:{"name":"v"}`),
		foreignPath(`f:containers`, `k:{"name":"zzz"}`),
		foreignPath(`f:containers`, broker, `f:lifecycle`),
		foreignPath(`f:containers`, broker, `f:livenessProbe`, `f:exec`),
		foreignPath(`f:containers`, broker, `f:livenessProbe`, `f:periodSeconds`),
		foreignPath(`f:hostAliases`),
	}
	sortForeignFields(fields)
	var got []string
	for _, f := range fields {
		got = append(got, f.display())
	}
	want := []string{
		// The first of each rank, in rank order...
		"spec.template.spec.containers[name=\"zzz\"]",
		"spec.template.spec.containers[name=\"broker\"].lifecycle",
		"spec.template.metadata.annotations.inject",
		"spec.template.spec.volumes[name=\"v\"]",
		"spec.template.spec.hostAliases",
		"spec.template.spec.securityContext",
		"spec.template.spec.containers[name=\"broker\"].env[name=\"A\"]",
		"spec.template.spec.containers[name=\"broker\"].volumeMounts[mountPath=\"/x\"]",
		"spec.template.spec.nodeSelector",
		"spec.paused",
		"spec.template.spec.containers[name=\"broker\"].livenessProbe.periodSeconds",
		"spec.template.metadata.labels.aaa",
		// ...then the rest in rank order.
		"spec.template.spec.containers[name=\"broker\"].livenessProbe.exec",
		"spec.template.spec.hostPID",
		"spec.template.spec.priorityClassName",
	}
	if !slices.Equal(got, want) {
		t.Errorf("order:\n got %q\nwant %q", got, want)
	}
}

// TestDisplayQuotesEveryKeyValue: a list key that is not a string (a command
// list) is shown as JSON, so text in it can't pass for another entry.
func TestDisplayQuotesEveryKeyValue(t *testing.T) {
	key := `k:{"command":["; Deployment a/b spec.template.spec.hostNetwork (field manager \"kube-controller-manager\")"],"name":"side"}`
	got := displayFieldsV1Path(append(slices.Clone(fieldsV1PodSpecPath), "f:containers", key))
	if strings.Contains(got, `(field manager "kube-controller-manager")`) {
		t.Errorf("the display carries a forged entry unquoted: %s", got)
	}
	if !strings.Contains(got, `name="side"`) {
		t.Errorf("display = %s", got)
	}
}

func TestQuoteManagersCapsTheList(t *testing.T) {
	if got := quoteManagers([]string{"a", "b", "c"}); got != `"a" +2` {
		t.Errorf("quoteManagers = %s", got)
	}
	if got := quoteManagers([]string{"a"}); got != `"a"` {
		t.Errorf("quoteManagers = %s", got)
	}
}

// TestAKeyedListAnUpdateCreatedIsReportedPerEntry: an Update-operation
// manager marks the list it created with "."; it is still read entry by
// entry.
func TestAKeyedListAnUpdateCreatedIsReportedPerEntry(t *testing.T) {
	ours := managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{"f:spec":{"f:template":{"f:spec":{"f:containers":{"k:{\"name\":\"broker\"}":{".":{},"f:name":{}}}}}}}`)
	foreign := managedEntry("kubectl-edit", metav1.ManagedFieldsOperationUpdate, `{"f:spec":{"f:template":{"f:spec":{"f:containers":{"k:{\"name\":\"broker\"}":{
		"f:env":{".":{},"k:{\"name\":\"A\"}":{".":{},"f:name":{},"f:value":{}},"k:{\"name\":\"B\"}":{".":{},"f:name":{},"f:value":{}}}}}}}}}`)
	got, err := findForeignTemplateFields([]metav1.ManagedFieldsEntry{ours, foreign}, foreignFieldScope{})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{
		"spec.template.spec.containers[name=\"broker\"].env[name=\"A\"] by kubectl-edit",
		"spec.template.spec.containers[name=\"broker\"].env[name=\"B\"] by kubectl-edit",
	}
	if d := foreignDisplays(got); !slices.Equal(d, want) {
		t.Errorf("got %q, want %q", d, want)
	}
}

// TestJoinBoundedNeverPassesTheBound: whatever the entries, the joined text
// with its " (and N more)" or a cut first entry stays within the bound.
func TestJoinBoundedNeverPassesTheBound(t *testing.T) {
	for _, entries := range [][]string{
		{strings.Repeat("x", 5000)},
		{strings.Repeat("x", 5000), "b", "c"},
		slices.Repeat([]string{strings.Repeat("y", 97)}, 50),
		slices.Repeat([]string{strings.Repeat("é", 60)}, 30),
	} {
		got := joinBounded("prefix: ", entries, foreignFieldMessageMax)
		if len(got) > foreignFieldMessageMax {
			t.Errorf("joined %d entries into %d bytes, over %d", len(entries), len(got), foreignFieldMessageMax)
		}
		if !utf8.ValidString(got) {
			t.Errorf("joined text is not valid UTF-8")
		}
		if len(entries) > 1 && !strings.Contains(got, "more)") && len(got) > foreignFieldMessageMax/2 {
			t.Errorf("a cut list does not say how many were left out: %q", got[len(got)-40:])
		}
	}
}

// TestForeignFieldRankRows pins the rank of each field the table names.
func TestForeignFieldRankRows(t *testing.T) {
	broker := `k:{"name":"broker"}`
	for _, tc := range []struct {
		f    foreignField
		want int
	}{
		{foreignPath(`f:containers`, broker, `f:image`), foreignRankContainerField},
		{foreignPath(`f:containers`, broker, `f:command`), foreignRankContainerField},
		{foreignPath(`f:containers`, broker, `f:args`), foreignRankContainerField},
		{foreignPath(`f:initContainers`, `k:{"name":"i"}`), foreignRankContainer},
		{foreignPath(`f:shareProcessNamespace`), foreignRankHost},
		{foreignPath(`f:hostUsers`), foreignRankHost},
		{foreignPath(`f:hostNetwork`), foreignRankHost},
		{foreignPath(`f:hostIPC`), foreignRankHost},
		{foreignPath(`f:dnsConfig`), foreignRankHost},
		{foreignPath(`f:runtimeClassName`), foreignRankScheduling},
		{foreignPath(`f:automountServiceAccountToken`), foreignRankPrivilege},
	} {
		if got := foreignFieldRank(tc.f.path); got != tc.want {
			t.Errorf("rank(%s) = %d, want %d", tc.f.display(), got, tc.want)
		}
	}
}

// TestTruncateOnRuneCutsOnABoundary: a cut that lands inside a multibyte
// rune moves back to its start, so the result stays valid UTF-8.
func TestTruncateOnRuneCutsOnABoundary(t *testing.T) {
	s := strings.Repeat("a", 6) + "ééé"
	got := truncateOnRune(s, 10) // byte 7 is inside the first é
	if !utf8.ValidString(got) || len(got) > 10 {
		t.Errorf("truncateOnRune = %q (%d bytes)", got, len(got))
	}
}

// TestReportKeepsRememberedFindingsOnAParseFailure: managedFields that can't
// be parsed leave the last findings in the condition.
func TestReportKeepsRememberedFindingsOnAParseFailure(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "pa", Namespace: "ns"}}
	dep := &appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: credentialProxyName(agent), Namespace: "ns",
		ManagedFields: []metav1.ManagedFieldsEntry{managedEntry("x", metav1.ManagedFieldsOperationApply, `{not json`)}}}
	r := &PlatformAgentReconciler{}
	mem := r.foreignFieldMemoryFor(agent)
	sidecar := foreignPath(`f:containers`, `k:{"name":"sidecar"}`)
	mem.remembered[client.ObjectKeyFromObject(dep)] = []foreignField{sidecar}
	ctx := withForeignTemplateFields(context.Background())
	r.reportForeignTemplateFields(ctx, agent, dep)
	if msg := foreignTemplateFieldsFrom(ctx).message(); !strings.Contains(msg, sidecar.display()) {
		t.Errorf("a parse failure dropped the remembered finding: %q", msg)
	}
}

// TestRecheckKeepsRememberedFindingsOnAFailedRead: a recheck that cannot read
// the Deployment keeps its last findings.
func TestRecheckKeepsRememberedFindingsOnAFailedRead(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "pa", Namespace: "ns"}}
	failing := interceptor.NewClient(fake.NewClientBuilder().WithScheme(setupScheme()).Build(), interceptor.Funcs{
		Get: func(context.Context, client.WithWatch, client.ObjectKey, client.Object, ...client.GetOption) error {
			return errors.New("injected read failure")
		},
	})
	r := &PlatformAgentReconciler{Client: failing, APIReader: failing}
	mem := r.foreignFieldMemoryFor(agent)
	key := types.NamespacedName{Namespace: "ns", Name: credentialProxyName(agent)}
	sidecar := foreignPath(`f:containers`, `k:{"name":"sidecar"}`)
	mem.reported[key] = map[string]string{"x": ""}
	mem.remembered[key] = []foreignField{sidecar}
	ctx := withForeignTemplateFields(context.Background())
	r.recheckUnappliedForeignTemplateFields(ctx, agent)
	if msg := foreignTemplateFieldsFrom(ctx).message(); !strings.Contains(msg, sidecar.display()) {
		t.Errorf("a failed read dropped the remembered finding: %q", msg)
	}
}

// operatorOwnedTree reads the operator's own Apply entries through
// FieldsV1's accessor, and only those: another manager's entry, the
// operator's own Update, an entry with no FieldsV1 and one that doesn't parse
// add nothing.
func TestOperatorOwnedTreeReadsOnlyTheOperatorsApplyEntries(t *testing.T) {
	broken := managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{not json`)
	noFields := managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{}`)
	noFields.FieldsV1 = nil
	tree := operatorOwnedTree([]metav1.ManagedFieldsEntry{
		managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{"f:spec": {"f:replicas": {}}}`),
		managedEntry(fieldOwner, metav1.ManagedFieldsOperationApply, `{"f:spec": {"f:paused": {}}}`),
		managedEntry("intruder", metav1.ManagedFieldsOperationApply, `{"f:spec": {"f:minReadySeconds": {}}}`),
		managedEntry(fieldOwner, metav1.ManagedFieldsOperationUpdate, `{"f:spec": {"f:revisionHistoryLimit": {}}}`),
		broken,
		noFields,
	})
	for _, want := range []string{"f:replicas", "f:paused"} {
		if tree.at("f:spec", want) == nil {
			t.Errorf("the operator's tree lacks spec %s: %v", want, tree)
		}
	}
	for _, not := range []string{"f:minReadySeconds", "f:revisionHistoryLimit"} {
		if tree.at("f:spec", not) != nil {
			t.Errorf("the operator's tree holds spec %s, which it doesn't own by Apply: %v", not, tree)
		}
	}
}
