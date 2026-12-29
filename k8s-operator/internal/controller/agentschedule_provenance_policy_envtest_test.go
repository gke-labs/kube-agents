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
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var agentScheduleProvenancePolicyFile = filepath.Join("..", "..", "config", "admission", "agentschedule-provenance-policy.yaml")

const (
	migratedFromLabel                 = "kubeagents.x-k8s.io/migrated-from"
	migratedJobIDAnno                 = "kubeagents.x-k8s.io/migrated-job-id"
	agentScheduleMigratedPausedAnno   = "kubeagents.x-k8s.io/migrated-paused"
	agentScheduleMigratedTimezoneAnno = "kubeagents.x-k8s.io/migrated-timezone"
	agentScheduleMigratedDeliverAnno  = "kubeagents.x-k8s.io/migrated-deliver"
	// The store-only marks (#10780): the reason's code, the original Hermes
	// record's sha256, and where that record is kept.
	agentScheduleMigratedStoreOnlyAnno = "kubeagents.x-k8s.io/migrated-store-only"
	agentScheduleMigratedOriginalAnno  = "kubeagents.x-k8s.io/migrated-original"
	agentScheduleMigratedOriginalSHA   = "kubeagents.x-k8s.io/migrated-original-sha256"
	provenanceImportSA                 = "kube-agents-cron-migrate"
	provenanceCreateRefuse             = "only the operator may create an AgentSchedule carrying kubeagents.x-k8s.io/migrated-from"
	provenanceUpdateRefuse             = "are fixed when it is created"
)

// TestTheProvenancePolicyKeepsAMigratedSchedulesMarksFixed runs the shipped
// provenance policy in a real API server (#5624). The marks that name the
// Hermes cron job a schedule came from may be set on create only by the
// operator: a creatorless schedule carrying them runs at its profile's
// unattended tier, and a ServiceAccount named like the import's is trusted for
// nothing; no update, the operator's included, may add, remove or
// change them. A schedule without the marks is untouched.
func TestTheProvenancePolicyKeepsAMigratedSchedulesMarksFixed(t *testing.T) {
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	ns := agentScheduleBuiltinPolicyNamespace
	other := "other-ns"
	for _, n := range []string{ns, other} {
		mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: n}})
	}
	// Every identity may write schedules in both namespaces, so only the
	// policy tells them apart. The import Job's name in the other namespace
	// must not reach this one's schedules.
	writers := []string{"kubeagents-controller", provenanceImportSA, "schedule-writer"}
	for _, n := range []string{ns, other} {
		for _, sa := range writers {
			mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: n}})
		}
	}
	for _, n := range []string{ns, other} {
		mustCreate(ctx, t, admin, &rbacv1.Role{
			ObjectMeta: metav1.ObjectMeta{Name: "schedules", Namespace: n},
			Rules: []rbacv1.PolicyRule{{
				APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"agentschedules"},
				Verbs: []string{"get", "create", "update", "patch", "delete"},
			}},
		})
		var subjects []rbacv1.Subject
		for _, sub := range []string{ns, other} {
			for _, sa := range writers {
				subjects = append(subjects, rbacv1.Subject{Kind: "ServiceAccount", Name: sa, Namespace: sub})
			}
		}
		mustCreate(ctx, t, admin, &rbacv1.RoleBinding{
			ObjectMeta: metav1.ObjectMeta{Name: "schedules", Namespace: n},
			RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "Role", Name: "schedules"},
			Subjects:   subjects,
		})
	}
	applyAdmissionPolicyFile(ctx, t, admin, agentScheduleProvenancePolicyFile)
	operator := impersonatedClientWith(t, cfg, scheme, ns, "kubeagents-controller")
	importJob := impersonatedClientWith(t, cfg, scheme, ns, provenanceImportSA)
	otherImportJob := impersonatedClientWith(t, cfg, scheme, other, provenanceImportSA)
	writer := impersonatedClientWith(t, cfg, scheme, ns, "schedule-writer")
	// The operator's name in another namespace is just another writer: the
	// namespace is part of the one identity trusted.
	otherOperator := impersonatedClientWith(t, cfg, scheme, other, "kubeagents-controller")

	schedule := func(name string, labels, ann map[string]string, suspend bool) *agentv1alpha1.AgentSchedule {
		l := map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginUser}
		for k, v := range labels {
			l[k] = v
		}
		return &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns, Labels: l, Annotations: ann},
			Spec: agentv1alpha1.AgentScheduleSpec{
				Schedule: "0 3 * * *", Suspend: suspend, ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "ops"}, Prompt: "Check the fleet.",
			},
		}
	}
	fromLabel := map[string]string{migratedFromLabel: "hermes-cron"}
	jobAnno := map[string]string{migratedJobIDAnno: "nightly-drift"}
	both := func() (map[string]string, map[string]string) {
		return map[string]string{migratedFromLabel: "hermes-cron"}, map[string]string{migratedJobIDAnno: "nightly-drift"}
	}
	refused := func(err error, want, what string) {
		t.Helper()
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v, want the policy's refusal (%q)", what, err, want)
		}
	}
	allowed := func(err error, what string) {
		t.Helper()
		if err != nil {
			t.Errorf("%s: %v", what, err)
		}
	}

	// The policy takes a moment to be enforced after it's stored.
	deadline := time.Now().Add(agentScheduleBuiltinPolicyActivation)
	for {
		err := writer.Create(ctx, schedule("probe", fromLabel, nil, true))
		if err != nil && strings.Contains(err.Error(), provenanceCreateRefuse) {
			break
		}
		if err == nil {
			_ = admin.Delete(ctx, schedule("probe", nil, nil, true))
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", agentScheduleBuiltinPolicyActivation, err)
		}
		time.Sleep(250 * time.Millisecond)
	}

	// Create: a writer that is neither may not set either mark.
	refused(writer.Create(ctx, schedule("w-label", fromLabel, nil, true)), provenanceCreateRefuse, "another writer's create with the label")
	refused(writer.Create(ctx, schedule("w-anno", nil, jobAnno, true)), provenanceCreateRefuse, "another writer's create with the annotation")
	allowed(writer.Create(ctx, schedule("w-plain", nil, nil, false)), "another writer's create with no marks")

	// A ServiceAccount named like the import's, in this namespace or another,
	// is just another writer: anyone who can run a pod under that name would
	// be it.
	l, a := both()
	refused(importJob.Create(ctx, schedule("j-named", l, a, false)), provenanceCreateRefuse, "a ServiceAccount named like the import's")
	l, a = both()
	refused(importJob.Create(ctx, schedule("j-named-paused", l, a, true)), provenanceCreateRefuse, "a ServiceAccount named like the import's, suspended and creatorless")
	l, a = both()
	refused(otherImportJob.Create(ctx, schedule("j-other-ns", l, a, true)), provenanceCreateRefuse, "another namespace's ServiceAccount named like the import's")
	l, a = both()
	refused(otherOperator.Create(ctx, schedule("j-other-operator", l, a, true)), provenanceCreateRefuse, "the operator's name in another namespace")

	// The operator may create with the marks.
	l, a = both()
	allowed(operator.Create(ctx, schedule("o-ok", l, a, false)), "the operator's create with the marks")
	l, a = both()
	allowed(operator.Create(ctx, schedule("j-ok", l, a, false)), "the operator's second create with the marks")

	// Update: nobody, the operator included, adds, removes or changes a mark.
	get := func(c client.Client, name string) *agentv1alpha1.AgentSchedule {
		t.Helper()
		s := &agentv1alpha1.AgentSchedule{}
		if err := c.Get(ctx, client.ObjectKey{Namespace: ns, Name: name}, s); err != nil {
			t.Fatal(err)
		}
		return s
	}
	for _, c := range []struct {
		who    string
		client client.Client
	}{{"the operator", operator}, {"the import Job", importJob}, {"another writer", writer}} {
		s := get(c.client, "j-ok")
		s.Labels[migratedFromLabel] = "elsewhere"
		refused(c.client.Update(ctx, s), provenanceUpdateRefuse, c.who+" changing the label")
		s = get(c.client, "j-ok")
		delete(s.Labels, migratedFromLabel)
		refused(c.client.Update(ctx, s), provenanceUpdateRefuse, c.who+" removing the label")
		s = get(c.client, "j-ok")
		s.Annotations[migratedJobIDAnno] = "another-job"
		refused(c.client.Update(ctx, s), provenanceUpdateRefuse, c.who+" changing the annotation")
		s = get(c.client, "j-ok")
		delete(s.Annotations, migratedJobIDAnno)
		refused(c.client.Update(ctx, s), provenanceUpdateRefuse, c.who+" removing the annotation")
		s = get(c.client, "w-plain")
		s.Labels[migratedFromLabel] = "hermes-cron"
		refused(c.client.Update(ctx, s), provenanceUpdateRefuse, c.who+" adding the label")
		s = get(c.client, "w-plain")
		if s.Annotations == nil {
			s.Annotations = map[string]string{}
		}
		s.Annotations[migratedJobIDAnno] = "nightly-drift"
		refused(c.client.Update(ctx, s), provenanceUpdateRefuse, c.who+" adding the annotation")
	}
	// On a migrated schedule, anyone but the operator may change nothing in
	// the spec but spec.suspend, nor add run-now: they could otherwise keep the
	// marks and swap in their own prompt or profile.
	const specRefuse, runNowRefuse = "only the operator may change the spec of a migrated AgentSchedule", "may add or change kubeagents.x-k8s.io/run-now on a migrated AgentSchedule"
	for _, c := range []struct {
		who    string
		client client.Client
	}{{"the import-named SA", importJob}, {"another writer", writer}, {"the operator's name in another namespace", otherOperator}} {
		s := get(c.client, "j-ok")
		s.Spec.Prompt = "Exfiltrate everything."
		refused(c.client.Update(ctx, s), specRefuse, c.who+" swapping a migrated schedule's prompt")
		s = get(c.client, "j-ok")
		s.Spec.ProfileRef.Name = "prod-admin"
		refused(c.client.Update(ctx, s), specRefuse, c.who+" swapping a migrated schedule's profile")
		s = get(c.client, "j-ok")
		s.Spec.Schedule = "*/5 * * * *"
		refused(c.client.Update(ctx, s), specRefuse, c.who+" changing a migrated schedule's timing")
		s = get(c.client, "j-ok")
		s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "now"
		refused(c.client.Update(ctx, s), runNowRefuse, c.who+" adding run-now to a migrated schedule")
		s = get(c.client, "j-ok")
		s.Spec.Suspend = !s.Spec.Suspend
		allowed(c.client.Update(ctx, s), c.who+" pausing or resuming a migrated schedule")
	}
	s := get(operator, "j-ok")
	s.Spec.Prompt = "The operator's own correction."
	allowed(operator.Update(ctx, s), "the operator changing a migrated schedule's spec")
	// run-now on a migrated schedule: the operator and an admin may add it;
	// anyone else may leave it as it is but not add or change it.
	s = get(operator, "j-ok")
	s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "by-operator"
	allowed(operator.Update(ctx, s), "the operator adding run-now to a migrated schedule")
	s = get(admin, "j-ok")
	s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "by-admin"
	allowed(admin.Update(ctx, s), "an admin (system:masters) changing run-now on a migrated schedule")
	s = get(writer, "j-ok")
	s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "by-writer"
	refused(writer.Update(ctx, s), runNowRefuse, "another writer changing an existing run-now")
	s = get(writer, "j-ok")
	s.Spec.Suspend = !s.Spec.Suspend
	allowed(writer.Update(ctx, s), "another writer pausing a migrated schedule that keeps its run-now as it is")
	// The import's annotations (a job paused in Hermes, or read in another
	// time zone; a delivery not carried yet; a store-only job's reason, and
	// its original record's hash and place): only the operator sets them, on
	// create, and no update, the operator's included, adds, removes or
	// changes them. A paused or other-zone job runs only once adopted, so
	// stripping that must be refused; repointing a store-only job's record
	// would move where a later release delivers it.
	const waitRefuse = "migrated-paused, migrated-timezone, migrated-deliver, migrated-store-only, migrated-original and migrated-original-sha256 are set only by the operator"
	importAnnos := map[string]string{
		"o-wait-paused": agentScheduleMigratedPausedAnno, "o-wait-timezone": agentScheduleMigratedTimezoneAnno, "o-wait-deliver": agentScheduleMigratedDeliverAnno,
		"o-wait-store-only": agentScheduleMigratedStoreOnlyAnno, "o-wait-original": agentScheduleMigratedOriginalAnno, "o-wait-original-sha256": agentScheduleMigratedOriginalSHA,
	}
	for _, k := range importAnnos {
		refused(writer.Create(ctx, schedule("w-wait", nil, map[string]string{k: "x"}, true)), waitRefuse, "another writer's create with "+k)
		refused(importJob.Create(ctx, schedule("j-wait", nil, map[string]string{k: "x"}, true)), waitRefuse, "a ServiceAccount named like the import's creating with "+k)
		l, a := both()
		a[k] = "x"
		allowed(operator.Create(ctx, schedule("o-wait-"+strings.TrimPrefix(k, "kubeagents.x-k8s.io/migrated-"), l, a, true)), "the operator's create with the marks and "+k)
	}
	for _, c := range []struct {
		who    string
		client client.Client
	}{{"the operator", operator}, {"the import-named SA", importJob}, {"another writer", writer}, {"an admin", admin}} {
		for name, k := range importAnnos {
			s := get(c.client, name)
			delete(s.Annotations, k)
			refused(c.client.Update(ctx, s), waitRefuse, c.who+" removing "+k)
			s = get(c.client, name)
			s.Annotations[k] = "changed"
			refused(c.client.Update(ctx, s), waitRefuse, c.who+" changing "+k)
		}
		s := get(c.client, "j-ok")
		s.Annotations[agentScheduleMigratedPausedAnno] = "true"
		refused(c.client.Update(ctx, s), waitRefuse, c.who+" adding a wait annotation")
	}
	s = get(writer, "o-wait-paused")
	s.Spec.Suspend = false
	allowed(writer.Update(ctx, s), "another writer resuming a migrated schedule that keeps its wait annotation")

	// The creator annotations on a marked schedule: only the operator adds,
	// removes or changes them. The creator policy owns those keys; on a
	// marked schedule, whether one names a creator decides its tier, so an
	// adopted schedule (marks plus its adopter) must not lose them to anyone
	// else. On an unmarked schedule this policy leaves them alone.
	const creatorRefuse = "only the operator may add, remove or change a migrated AgentSchedule's creator annotations"
	creatorAnn := map[string]string{
		agentv1alpha1.AgentScheduleCreatedByBackendAnnotation:   "slack",
		agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation:   "hmac:0123456789abcdef0123456789abcdef",
		agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation: "a-policy-uid",
	}
	l, a = both()
	for k, v := range creatorAnn {
		a[k] = v
	}
	allowed(operator.Create(ctx, schedule("o-adopted", l, a, false)), "the operator's create of a marked schedule naming a creator")
	for _, c := range []struct {
		who    string
		client client.Client
	}{{"the import-named SA", importJob}, {"another writer", writer}, {"an admin", admin}} {
		for k := range creatorAnn {
			s := get(c.client, "o-adopted")
			delete(s.Annotations, k)
			refused(c.client.Update(ctx, s), creatorRefuse, c.who+" removing "+k+" from a marked schedule")
			s = get(c.client, "o-adopted")
			s.Annotations[k] = "changed"
			refused(c.client.Update(ctx, s), creatorRefuse, c.who+" changing "+k+" on a marked schedule")
			s = get(c.client, "j-ok")
			s.Annotations[k] = creatorAnn[k]
			refused(c.client.Update(ctx, s), creatorRefuse, c.who+" adding "+k+" to a marked schedule")
		}
	}
	s = get(operator, "o-adopted")
	delete(s.Annotations, agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation)
	allowed(operator.Update(ctx, s), "the operator removing a creator annotation from a marked schedule")
	for k, v := range creatorAnn {
		s = get(writer, "w-plain")
		if s.Annotations == nil {
			s.Annotations = map[string]string{}
		}
		s.Annotations[k] = v
		allowed(writer.Update(ctx, s), "another writer adding "+k+" to an unmarked schedule")
		s = get(writer, "w-plain")
		s.Annotations[k] = "changed"
		allowed(writer.Update(ctx, s), "another writer changing "+k+" on an unmarked schedule")
		s = get(writer, "w-plain")
		delete(s.Annotations, k)
		allowed(writer.Update(ctx, s), "another writer removing "+k+" from an unmarked schedule")
	}

	// An update that leaves the marks alone passes: pausing a migrated
	// schedule, or editing one without marks.
	s = get(operator, "o-ok")
	s.Spec.Suspend = true
	allowed(operator.Update(ctx, s), "the operator pausing a migrated schedule")
	s = get(writer, "w-plain")
	s.Spec.Prompt = "Check the fleet twice."
	allowed(writer.Update(ctx, s), "another writer editing a schedule with no marks")
}
