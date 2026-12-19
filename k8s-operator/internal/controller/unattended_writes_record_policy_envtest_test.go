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
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The policy on the unattended writes record
// (config/admission/unattended-writes-record-policy.yaml) in a real API
// server: only the operator adds, changes or removes a PlatformAgent's
// status.unattendedWrites, and each other status write keeps its answer.

const (
	// The namespace and the two operator identities that the source file names:
	// the chart's (before the sync script puts the release name in) and the
	// kustomize path's.
	recordPolicyNamespace         = "kubeagents-system"
	recordPolicyOperator          = "kube-agents-operator-sa"
	recordPolicyKustomizeOperator = "kubeagents-controller"
	// An account that may write the status of a PlatformAgent, as the operator
	// may, so only the policy tells the two apart.
	recordPolicyWriter = "status-writer"
	// The operator of a second release in the cluster: the chart's form of the
	// name, in another namespace than the one of the policy file.
	recordPolicyOtherReleaseNamespace = "second-install"
	recordPolicyOtherReleaseOperator  = "second-operator-sa"
	recordPolicyAgent                 = "platform-agent"
	recordPolicyProbe                 = "probe"
	// A part of the policy's message that no other refusal has.
	recordPolicyRefusal = "only the operator may add, change or remove status.unattendedWrites"
	// The policy takes a moment to be enforced after it is stored. The limit is
	// a far backstop, not a measure.
	recordPolicyActivation = 30 * time.Second
	recordPolicyPoll       = 250 * time.Millisecond
)

var unattendedWritesRecordPolicyFile = filepath.Join("..", "..", "config", "admission", "unattended-writes-record-policy.yaml")

// recordPolicyRig is an API server with the policy in force, one namespace,
// and four ServiceAccounts with the same right to write the status of its
// PlatformAgents: the two operator identities, one other account, and the
// operator of another release. One RoleBinding names the four, and the wait
// for the policy uses it: the right of each account is in force when a test
// starts.
type recordPolicyRig struct {
	ctx       context.Context
	admin     client.Client
	operator  client.Client
	kustomize client.Client
	writer    client.Client
	other     client.Client
}

func newRecordPolicyRig(t *testing.T) *recordPolicyRig {
	t.Helper()
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	g := &recordPolicyRig{ctx: context.Background(), admin: admin}
	ns := recordPolicyNamespace
	mustCreate(g.ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	mustCreate(g.ctx, t, admin, &rbacv1.Role{
		ObjectMeta: metav1.ObjectMeta{Name: "status-write", Namespace: ns},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{agentv1alpha1.GroupVersion.Group},
			Resources: []string{"platformagents", "platformagents/status"},
			Verbs:     []string{"get", "update", "patch"},
		}},
	})
	binding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "status-write", Namespace: ns},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "status-write"},
	}
	for _, sa := range []string{recordPolicyOperator, recordPolicyKustomizeOperator, recordPolicyWriter} {
		mustCreate(g.ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: ns}})
		binding.Subjects = append(binding.Subjects, rbacv1.Subject{Kind: rbacv1.ServiceAccountKind, Name: sa, Namespace: ns})
	}
	binding.Subjects = append(binding.Subjects, rbacv1.Subject{Kind: rbacv1.ServiceAccountKind, Name: recordPolicyOtherReleaseOperator, Namespace: recordPolicyOtherReleaseNamespace})
	mustCreate(g.ctx, t, admin, binding)
	g.operator = impersonatedClientWith(t, cfg, scheme, ns, recordPolicyOperator)
	g.kustomize = impersonatedClientWith(t, cfg, scheme, ns, recordPolicyKustomizeOperator)
	g.writer = impersonatedClientWith(t, cfg, scheme, ns, recordPolicyWriter)
	g.other = impersonatedClientWith(t, cfg, scheme, recordPolicyOtherReleaseNamespace, recordPolicyOtherReleaseOperator)

	applyAdmissionPolicyFile(g.ctx, t, admin, unattendedWritesRecordPolicyFile)
	// The probe object takes each write of the wait, so the object of the test
	// has no record of a write that passed before the policy was enforced.
	g.create(t, recordPolicyProbe)
	g.awaitEnforced(t)
	g.create(t, recordPolicyAgent)
	return g
}

func (g *recordPolicyRig) create(t *testing.T, name string) {
	t.Helper()
	mustCreate(g.ctx, t, g.admin, &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: recordPolicyNamespace},
		Spec: agentv1alpha1.PlatformAgentSpec{Harness: &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
		}},
	})
}

func (g *recordPolicyRig) stored(t *testing.T, name string) *agentv1alpha1.PlatformAgent {
	t.Helper()
	agent := &agentv1alpha1.PlatformAgent{}
	if err := g.admin.Get(g.ctx, types.NamespacedName{Namespace: recordPolicyNamespace, Name: name}, agent); err != nil {
		t.Fatal(err)
	}
	return agent
}

// setRecord is c's whole status update of the stored PlatformAgent with record
// in place of its status.unattendedWrites; nil removes the record.
func (g *recordPolicyRig) setRecord(t *testing.T, c client.Client, name string, record *agentv1alpha1.UnattendedWritesStatus) error {
	t.Helper()
	agent := g.stored(t, name)
	agent.Status.UnattendedWrites = record
	return c.Status().Update(g.ctx, agent)
}

// patchStatus is c's merge patch of the status subresource.
func (g *recordPolicyRig) patchStatus(c client.Client, name, patch string) error {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: recordPolicyNamespace}}
	return c.Status().Patch(g.ctx, agent, client.RawPatch(types.MergePatchType, []byte(patch)))
}

// awaitEnforced returns once the other account's write of a record on the
// probe object is refused with the policy's message.
func (g *recordPolicyRig) awaitEnforced(t *testing.T) {
	t.Helper()
	deadline := time.Now().Add(recordPolicyActivation)
	for generation := int64(1); ; generation++ {
		// Another record at each attempt: a write that passed before the policy
		// was enforced stored the record of the attempt before.
		err := g.setRecord(t, g.writer, recordPolicyProbe, recordFixture(generation))
		if err != nil && strings.Contains(err.Error(), recordPolicyRefusal) {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("after %s the policy does not refuse the write of a record by another account (last write: %v)", recordPolicyActivation, err)
		}
		time.Sleep(recordPolicyPoll)
	}
}

// recordFixture is a record as the operator writes one, with generation as
// the generation of its policy.
func recordFixture(generation int64) *agentv1alpha1.UnattendedWritesStatus {
	return &agentv1alpha1.UnattendedWritesStatus{
		Policy:  &agentv1alpha1.UnattendedWritesObjectVersion{UID: "policy-uid", Generation: generation},
		Binding: &agentv1alpha1.UnattendedWritesObjectVersion{UID: "binding-uid", Generation: 1},
		Settled: true,
		Entries: []agentv1alpha1.UnattendedWriteEntryStatus{
			{Digest: "digest-of-the-first-entry", Mark: agentv1alpha1.UnattendedWriteMarkUnchecked},
			{Digest: "digest-of-the-second-entry", Mark: agentv1alpha1.UnattendedWriteMarkChecked},
		},
	}
}

func recordPolicyAdmitted(t *testing.T, what string, err error) {
	t.Helper()
	if err != nil {
		t.Errorf("%s: refused, want admitted: %v", what, err)
	}
}

func recordPolicyRefused(t *testing.T, what string, err error) {
	t.Helper()
	if err == nil || !strings.Contains(err.Error(), recordPolicyRefusal) {
		t.Errorf("%s: err=%v, want the policy's refusal (%q)", what, err, recordPolicyRefusal)
	}
}

// TestOnlyTheOperatorChangesTheUnattendedWritesRecord: another account with
// the right to write the status is refused when its write adds the record,
// changes a part of it or removes it, by an update and by a patch. The chart's
// operator identity is admitted for an add, a change by a patch and a
// removal; the kustomize identity for a change. A refused write leaves the
// stored record as it was.
func TestOnlyTheOperatorChangesTheUnattendedWritesRecord(t *testing.T) {
	g := newRecordPolicyRig(t)
	name := recordPolicyAgent

	recordPolicyRefused(t, "another account adding the record", g.setRecord(t, g.writer, name, recordFixture(1)))
	recordPolicyRefused(t, "another account adding an empty record by a patch",
		g.patchStatus(g.writer, name, `{"status":{"unattendedWrites":{}}}`))
	if got := g.stored(t, name).Status.UnattendedWrites; got != nil {
		t.Fatalf("the refused writes stored a record: %+v", got)
	}

	recordPolicyAdmitted(t, "the operator adding the record", g.setRecord(t, g.operator, name, recordFixture(1)))
	want := g.stored(t, name).Status.UnattendedWrites
	if !reflect.DeepEqual(want, recordFixture(1)) {
		t.Fatalf("the stored record is %+v, want the record of the operator", want)
	}

	// Each part of the record, changed by the other account.
	changes := map[string]func(*agentv1alpha1.UnattendedWritesStatus){
		"the version of the policy":  func(r *agentv1alpha1.UnattendedWritesStatus) { r.Policy.Generation = 2 },
		"the version of the binding": func(r *agentv1alpha1.UnattendedWritesStatus) { r.Binding.UID = "another-uid" },
		"settled":                    func(r *agentv1alpha1.UnattendedWritesStatus) { r.Settled = false },
		"the mark of an entry": func(r *agentv1alpha1.UnattendedWritesStatus) {
			r.Entries[0].Mark = agentv1alpha1.UnattendedWriteMarkChecked
		},
		"the digest of an entry": func(r *agentv1alpha1.UnattendedWritesStatus) { r.Entries[1].Digest = "another-digest" },
		"one entry more": func(r *agentv1alpha1.UnattendedWritesStatus) {
			r.Entries = append(r.Entries, agentv1alpha1.UnattendedWriteEntryStatus{Digest: "a-third", Mark: agentv1alpha1.UnattendedWriteMarkChecked})
		},
		"one entry less":       func(r *agentv1alpha1.UnattendedWritesStatus) { r.Entries = r.Entries[:1] },
		"the order of entries": func(r *agentv1alpha1.UnattendedWritesStatus) { r.Entries[0], r.Entries[1] = r.Entries[1], r.Entries[0] },
		"no policy version":    func(r *agentv1alpha1.UnattendedWritesStatus) { r.Policy = nil },
	}
	for what, change := range changes {
		record := recordFixture(1)
		change(record)
		recordPolicyRefused(t, "another account changing "+what, g.setRecord(t, g.writer, name, record))
	}
	recordPolicyRefused(t, "another account removing the record by an update", g.setRecord(t, g.writer, name, nil))
	recordPolicyRefused(t, "another account removing the record by a patch",
		g.patchStatus(g.writer, name, `{"status":{"unattendedWrites":null}}`))
	recordPolicyRefused(t, "another account changing a mark by a patch",
		g.patchStatus(g.writer, name, `{"status":{"unattendedWrites":{"settled":false}}}`))
	// The envtest administrator is not the operator: the policy has no other exemption.
	recordPolicyRefused(t, "the cluster administrator removing the record", g.setRecord(t, g.admin, name, nil))
	if got := g.stored(t, name).Status.UnattendedWrites; !reflect.DeepEqual(got, want) {
		t.Fatalf("the stored record changed under the refused writes: %+v, want %+v", got, want)
	}

	// The same writes by each operator identity.
	recordPolicyAdmitted(t, "the kustomize operator changing the record", g.setRecord(t, g.kustomize, name, recordFixture(2)))
	recordPolicyAdmitted(t, "the operator changing the record by a patch",
		g.patchStatus(g.operator, name, `{"status":{"unattendedWrites":{"settled":false}}}`))
	if got := g.stored(t, name).Status.UnattendedWrites; got == nil || got.Policy.Generation != 2 || got.Settled {
		t.Fatalf("the stored record does not hold the two writes of the operator: %+v", got)
	}
	// An operator of a release without the record sends its status with no record.
	recordPolicyAdmitted(t, "the operator removing the record", g.setRecord(t, g.operator, name, nil))
	if got := g.stored(t, name).Status.UnattendedWrites; got != nil {
		t.Fatalf("the operator's removal left a record: %+v", got)
	}
}

// TestAStatusWriteThatLeavesTheRecordAsItIsPasses: the policy holds the one
// field. Another account's write of another status field is admitted, with no
// record stored and with one, by a whole status update and by a patch. The
// operator's writes of the other status fields are admitted too.
func TestAStatusWriteThatLeavesTheRecordAsItIsPasses(t *testing.T) {
	g := newRecordPolicyRig(t)
	name := recordPolicyAgent
	phase := func(c client.Client, value string) error {
		return g.patchStatus(c, name, `{"status":{"phase":"`+value+`"}}`)
	}
	update := func(c client.Client, value string) error {
		agent := g.stored(t, name)
		agent.Status.Phase = value
		return c.Status().Update(g.ctx, agent)
	}

	recordPolicyAdmitted(t, "another account patching another status field, with no record stored", phase(g.writer, "Provisioning"))
	recordPolicyAdmitted(t, "another account updating the whole status, with no record stored", update(g.writer, "Ready"))
	recordPolicyAdmitted(t, "the operator patching another status field, with no record stored", phase(g.operator, "Provisioning"))

	recordPolicyAdmitted(t, "the operator adding the record", g.setRecord(t, g.operator, name, recordFixture(1)))
	recordPolicyAdmitted(t, "another account patching another status field, with a record stored", phase(g.writer, "Ready"))
	recordPolicyAdmitted(t, "another account updating the whole status with the stored record in it", update(g.writer, "Provisioning"))
	recordPolicyAdmitted(t, "the kustomize operator updating the whole status", update(g.kustomize, "Ready"))
	stored := g.stored(t, name)
	if stored.Status.Phase != "Ready" || !reflect.DeepEqual(stored.Status.UnattendedWrites, recordFixture(1)) {
		t.Fatalf("after the admitted writes the status is phase=%q record=%+v", stored.Status.Phase, stored.Status.UnattendedWrites)
	}
}

// TestAStatusUpdateWithNoStatusInItsBodyIsHeldToo: the API server takes a
// status update whose body has no status key as a status with nothing in it.
// For another account that is admitted while no record is stored, and it is
// the removal of a stored record, which the policy refuses. The policy reads
// a new object with no status without an error: an error would refuse the
// first write, since the policy fails closed.
func TestAStatusUpdateWithNoStatusInItsBodyIsHeldToo(t *testing.T) {
	g := newRecordPolicyRig(t)
	name := recordPolicyAgent
	bare := func() *unstructured.Unstructured {
		t.Helper()
		agent := &unstructured.Unstructured{}
		agent.SetGroupVersionKind(agentv1alpha1.GroupVersion.WithKind("PlatformAgent"))
		if err := g.admin.Get(g.ctx, types.NamespacedName{Namespace: recordPolicyNamespace, Name: name}, agent); err != nil {
			t.Fatal(err)
		}
		unstructured.RemoveNestedField(agent.Object, "status")
		return agent
	}

	recordPolicyAdmitted(t, "another account's status update with no status in its body, with no record stored", g.writer.Status().Update(g.ctx, bare()))
	recordPolicyAdmitted(t, "the operator adding the record", g.setRecord(t, g.operator, name, recordFixture(1)))
	recordPolicyRefused(t, "another account's status update with no status in its body, with a record stored", g.writer.Status().Update(g.ctx, bare()))
	if got := g.stored(t, name).Status.UnattendedWrites; !reflect.DeepEqual(got, recordFixture(1)) {
		t.Fatalf("the refused write changed the stored record: %+v", got)
	}
	recordPolicyAdmitted(t, "the operator's status update with no status in its body", g.operator.Status().Update(g.ctx, bare()))
	if got := g.stored(t, name).Status.UnattendedWrites; got != nil {
		t.Fatalf("the operator's status update with no status left a record: %+v", got)
	}
}

// TestTheOperatorOfAnotherReleaseIsAnotherAccount: the policy leaves out the
// two user names of its file and no other one. An operator that runs under
// another name, as the operator of a second release in the cluster does, is
// refused when its write changes the record, and admitted when its write
// leaves the record as it is.
func TestTheOperatorOfAnotherReleaseIsAnotherAccount(t *testing.T) {
	g := newRecordPolicyRig(t)
	name := recordPolicyAgent
	other := g.other

	recordPolicyRefused(t, "the operator of another release adding the record", g.setRecord(t, other, name, recordFixture(1)))
	recordPolicyAdmitted(t, "the operator adding the record", g.setRecord(t, g.operator, name, recordFixture(1)))
	recordPolicyRefused(t, "the operator of another release changing the record", g.setRecord(t, other, name, recordFixture(2)))
	recordPolicyAdmitted(t, "the operator of another release sending the stored record again", g.setRecord(t, other, name, recordFixture(1)))
	recordPolicyAdmitted(t, "the operator of another release patching another status field",
		g.patchStatus(other, name, `{"status":{"phase":"Ready"}}`))
	if got := g.stored(t, name).Status.UnattendedWrites; !reflect.DeepEqual(got, recordFixture(1)) {
		t.Fatalf("the stored record is %+v, want the record of the operator", got)
	}
}

// TestUnderACRDWithoutTheRecordThePolicyRefusesNoStatusWrite: the policy in a
// cluster whose served CRD has no status.unattendedWrites, as after a chart
// upgrade that did not apply the CRDs. The API server drops the field from
// each write and from each read, so no write changes it, and the policy
// refuses no status write of another account. The policy is enforced before
// the CRD changes, so an admitted write here is not a policy that is not
// enforced yet.
func TestUnderACRDWithoutTheRecordThePolicyRefusesNoStatusWrite(t *testing.T) {
	g := newRecordPolicyRig(t)
	name := recordPolicyAgent
	recordPolicyAdmitted(t, "the operator adding the record", g.setRecord(t, g.operator, name, recordFixture(1)))

	served := &unstructured.Unstructured{}
	served.SetGroupVersionKind(crdGVK)
	if err := g.admin.Get(g.ctx, client.ObjectKey{Name: platformAgentCRDName}, served); err != nil {
		t.Fatal(err)
	}
	versions, _, err := unstructured.NestedSlice(served.Object, "spec", "versions")
	if err != nil || len(versions) == 0 {
		t.Fatalf("the served CRD has no version: %v", err)
	}
	for _, version := range versions {
		unstructured.RemoveNestedField(version.(map[string]any), "schema", "openAPIV3Schema", "properties", "status", "properties", "unattendedWrites")
	}
	if err := unstructured.SetNestedSlice(served.Object, versions, "spec", "versions"); err != nil {
		t.Fatal(err)
	}
	if err := g.admin.Update(g.ctx, served); err != nil {
		t.Fatal(err)
	}
	// The CRD is served once the operator's write of a record comes back with none.
	deadline := time.Now().Add(crdSettleTimeout)
	for generation := int64(2); ; generation++ {
		recordPolicyAdmitted(t, "the operator writing a record under the changed CRD", g.setRecord(t, g.operator, name, recordFixture(generation)))
		if g.stored(t, name).Status.UnattendedWrites == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("after %s the API server still stores the record: the CRD without it is not served", crdSettleTimeout)
		}
		time.Sleep(crdSettlePoll)
	}

	recordPolicyAdmitted(t, "another account patching another status field", g.patchStatus(g.writer, name, `{"status":{"phase":"Provisioning"}}`))
	agent := g.stored(t, name)
	agent.Status.Phase = "Ready"
	recordPolicyAdmitted(t, "another account updating the whole status", g.writer.Status().Update(g.ctx, agent))
	recordPolicyAdmitted(t, "another account sending a record, which the API server drops", g.setRecord(t, g.writer, name, recordFixture(1)))
	recordPolicyAdmitted(t, "another account sending a record by a patch, which the API server drops",
		g.patchStatus(g.writer, name, `{"status":{"unattendedWrites":{"settled":true}}}`))
	stored := g.stored(t, name)
	if stored.Status.Phase != "Ready" || stored.Status.UnattendedWrites != nil {
		t.Fatalf("after the admitted writes the status is phase=%q record=%+v, want Ready and no record", stored.Status.Phase, stored.Status.UnattendedWrites)
	}
}

// TestAWriteOfTheMainResourceCannotChangeTheRecord: the policy does not match
// the main resource, and it does not have to: the API server keeps the stored
// status for such a write.
func TestAWriteOfTheMainResourceCannotChangeTheRecord(t *testing.T) {
	g := newRecordPolicyRig(t)
	name := recordPolicyAgent
	recordPolicyAdmitted(t, "the operator adding the record", g.setRecord(t, g.operator, name, recordFixture(1)))

	agent := g.stored(t, name)
	agent.Status.UnattendedWrites = recordFixture(7)
	agent.Annotations = map[string]string{"example.com/touched": "1"}
	recordPolicyAdmitted(t, "another account updating the main resource with another record in its status", g.writer.Update(g.ctx, agent))
	stored := g.stored(t, name)
	if stored.Annotations["example.com/touched"] != "1" {
		t.Fatalf("the update of the main resource did not store its annotation: %+v", stored.Annotations)
	}
	if !reflect.DeepEqual(stored.Status.UnattendedWrites, recordFixture(1)) {
		t.Fatalf("the update of the main resource changed the record: %+v", stored.Status.UnattendedWrites)
	}
}
