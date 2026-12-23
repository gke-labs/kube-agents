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

package controller

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/event"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

var singleTestEpoch = time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)

func singleTestAgent(ns, name string, created time.Duration, deleting bool) agentv1alpha1.PlatformAgent {
	a := agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Namespace: ns, Name: name,
		CreationTimestamp: metav1.NewTime(singleTestEpoch.Add(created))}}
	if deleting {
		now := metav1.NewTime(singleTestEpoch.Add(time.Hour))
		a.DeletionTimestamp = &now
		a.Finalizers = []string{"x"}
	}
	return a
}

func TestTheClusterActiveAgent(t *testing.T) {
	for _, c := range []struct {
		name   string
		agents []agentv1alpha1.PlatformAgent
		want   string
	}{
		{"none", nil, ""},
		{"earliest created", []agentv1alpha1.PlatformAgent{singleTestAgent("b", "b", 2*time.Second, false), singleTestAgent("z", "z", time.Second, false), singleTestAgent("a", "a", 3*time.Second, false)}, "z/z"},
		{"a tie goes to namespace/name", []agentv1alpha1.PlatformAgent{singleTestAgent("b", "a", 0, false), singleTestAgent("a", "z", 0, false), singleTestAgent("a", "b", 0, false)}, "a/b"},
		{"one being deleted stays active until it is gone", []agentv1alpha1.PlatformAgent{singleTestAgent("b", "new", time.Second, false), singleTestAgent("a", "old", 0, true)}, "a/old"},
		{"all being deleted", []agentv1alpha1.PlatformAgent{singleTestAgent("a", "a", 0, true)}, "a/a"},
	} {
		got := ""
		if o := clusterActiveAgentOf(c.agents); o != nil {
			got = platformAgentKey(o)
		}
		if got != c.want {
			t.Errorf("%s: active %q, want %q", c.name, got, c.want)
		}
	}
	// Within one namespace it picks what activeAgentOf picks.
	inOne := []agentv1alpha1.PlatformAgent{singleTestAgent("ns", "zeta", 0, false), singleTestAgent("ns", "alpha", 0, false), singleTestAgent("ns", "mid", -time.Second, true)}
	if a, b := clusterActiveAgentOf(inOne), activeAgentOf(inOne); a.Name != b.Name {
		t.Errorf("in one namespace the cluster rule picked %s, the namespace rule %s", a.Name, b.Name)
	}
}

func TestTheSinglePlatformAgentCondition(t *testing.T) {
	alone := singleTestAgent("ns", "a", 0, false)
	if s, r, m := singlePlatformAgentCondition(platformAgentPeersOf(&alone, []agentv1alpha1.PlatformAgent{alone})); s != metav1.ConditionTrue || r != singlePlatformAgentReasonSingle || m != singlePlatformAgentSingleMessage {
		t.Fatalf("alone: %s %s %q", s, r, m)
	}
	newerDeleting := singleTestAgent("other", "b", time.Second, true)
	if s, _, _ := singlePlatformAgentCondition(platformAgentPeersOf(&alone, []agentv1alpha1.PlatformAgent{alone, newerDeleting})); s != metav1.ConditionTrue {
		t.Fatalf("beside a newer agent being deleted: %s, want True", s)
	}
	olderDeleting := singleTestAgent("other", "b", -time.Second, true)
	if s, _, m := singlePlatformAgentCondition(platformAgentPeersOf(&alone, []agentv1alpha1.PlatformAgent{alone, olderDeleting})); s != metav1.ConditionFalse ||
		!strings.Contains(m, "1 other PlatformAgent(s): other/b. ") || !strings.Contains(m, "is other/b, being deleted. ") {
		t.Fatalf("beside an older agent being deleted, which stays active until it is gone: %s %q", s, m)
	}

	older := singleTestAgent("ns-a", "a", 0, false)
	newer := singleTestAgent("ns-b", "b", time.Second, false)
	both := []agentv1alpha1.PlatformAgent{newer, older}
	s, r, m := singlePlatformAgentCondition(platformAgentPeersOf(&older, both))
	if s != metav1.ConditionFalse || r != singlePlatformAgentReasonOthers {
		t.Fatalf("the older of two: %s %s", s, r)
	}
	if want := "The cluster has 1 other PlatformAgent(s): ns-b/b. Only one PlatformAgent per cluster is supported. " +
		"The oldest, the active agent, is ns-a/a, this one. Every other PlatformAgent is parked: Ready reason AnotherPlatformAgentInNamespace " +
		"beside an older one in its namespace, AnotherPlatformAgentInCluster otherwise."; m != want {
		t.Fatalf("the older of two:\n got %q\nwant %q", m, want)
	}
	if _, _, m := singlePlatformAgentCondition(platformAgentPeersOf(&newer, both)); !strings.Contains(m, ": ns-a/a. ") || !strings.Contains(m, "is ns-a/a. Every other") {
		t.Fatalf("the newer of two names the older as the oldest, not itself: %q", m)
	}

	// The agent being reconciled need not be in the list (a cache behind its
	// create); it still counts.
	if p := platformAgentPeersOf(&older, []agentv1alpha1.PlatformAgent{newer}); !p.self || p.oldest != "ns-a/a" || !slices.Equal(p.others, []string{"ns-b/b"}) {
		t.Fatalf("self missing from the list: %+v", p)
	}

	many := []agentv1alpha1.PlatformAgent{older}
	for i := range 13 {
		many = append(many, singleTestAgent(fmt.Sprintf("ns-%02d", 12-i), "x", time.Duration(i+1)*time.Second, false))
	}
	_, _, m = singlePlatformAgentCondition(platformAgentPeersOf(&older, many))
	if !strings.HasPrefix(m, "The cluster has 13 other PlatformAgent(s): ns-00/x, ns-01/x,") || !strings.Contains(m, "ns-09/x and 3 more. ") || strings.Contains(m, "ns-10/x") {
		t.Fatalf("thirteen others, sorted and cut at 10: %q", m)
	}
}

func TestTheSinglePlatformAgentConditionWithoutARead(t *testing.T) {
	agent := singleTestAgent("ns", "a", 0, false)
	agent.Status.Conditions = []metav1.Condition{{Type: singlePlatformAgentConditionType, Status: metav1.ConditionFalse, Reason: singlePlatformAgentReasonOthers, Message: "old"}}
	if !singlePlatformAgentConditionCurrent(&agent, nil) {
		t.Fatal("no read, yet the condition is not current: a failed list would rewrite it")
	}
	setSinglePlatformAgentCondition(&agent, nil, metav1.Now())
	if c := meta.FindStatusCondition(agent.Status.Conditions, singlePlatformAgentConditionType); c == nil || c.Message != "old" {
		t.Fatalf("no read changed the condition: %+v", c)
	}
	p := platformAgentPeersOf(&agent, nil)
	if singlePlatformAgentConditionCurrent(&agent, &p) {
		t.Fatal("a read that differs from the condition counts as current")
	}
	setSinglePlatformAgentCondition(&agent, &p, metav1.Now())
	if !singlePlatformAgentConditionCurrent(&agent, &p) {
		t.Fatal("not current after the write")
	}
}

func TestThePlatformAgentPeerEvents(t *testing.T) {
	a := singleTestAgent("ns", "a", 0, false)
	d := singleTestAgent("ns", "a", 0, true)
	edited := a.DeepCopy()
	edited.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
	edited.Status.Phase = "Running"
	if !platformAgentPeerEvents.Create(event.CreateEvent{Object: &a}) || !platformAgentPeerEvents.Delete(event.DeleteEvent{Object: &a}) {
		t.Fatal("a create or a delete is not passed on")
	}
	if !platformAgentPeerEvents.Update(event.UpdateEvent{ObjectOld: &a, ObjectNew: &d}) {
		t.Fatal("the start of a deletion is not passed on")
	}
	if platformAgentPeerEvents.Update(event.UpdateEvent{ObjectOld: &a, ObjectNew: edited}) || platformAgentPeerEvents.Update(event.UpdateEvent{ObjectOld: &d, ObjectNew: &d}) {
		t.Fatal("a spec or status change, or a change to an agent already being deleted, is passed on")
	}
	if platformAgentPeerEvents.Generic(event.GenericEvent{Object: &a}) {
		t.Fatal("a generic event is passed on")
	}
}

func TestAnEventOnOneAgentEnqueuesTheOthers(t *testing.T) {
	scheme := runtime.NewScheme()
	if err := agentv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	a, b, c := singleTestAgent("ns-a", "a", 0, false), singleTestAgent("ns-b", "b", 0, false), singleTestAgent("ns-a", "c", 0, false)
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(&a, &b, &c).Build()
	reqs := enqueueOtherPlatformAgents(cl)(context.Background(), &a)
	var got []string
	for _, r := range reqs {
		got = append(got, r.String())
	}
	slices.Sort(got)
	if want := []string{"ns-a/c", "ns-b/b"}; !slices.Equal(got, want) {
		t.Fatalf("enqueued %q, want %q", got, want)
	}
	gone := singleTestAgent("ns-z", "gone", 0, false)
	if n := len(enqueueOtherPlatformAgents(cl)(context.Background(), &gone)); n != 3 {
		t.Fatalf("a deleted agent's event enqueued %d, want all 3 others", n)
	}
}
