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

package webhook

import (
	"context"
	"strings"
	"testing"

	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func gcpNamesAgent(h agentv1alpha1.HarnessSpec, gc *agentv1alpha1.GoogleChatSpec) *agentv1alpha1.PlatformAgent {
	pa := &agentv1alpha1.PlatformAgent{}
	pa.Name = "platform-agent"
	pa.Spec.Harness = &h
	if gc != nil {
		chat := *gc // each agent its own copy, so editing one leaves another alone
		pa.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{GoogleChat: &chat}
	}
	return pa
}

var (
	goodHarness = agentv1alpha1.HarnessSpec{ProjectID: "my-project-1", Location: "us-central1", ClusterName: "ka-next-4"}
	goodChat    = agentv1alpha1.GoogleChatSpec{Enabled: ptr.To(true), ProjectID: "my-project-1", TopicName: "platform-agent-chat-events", SubscriptionName: "platform-agent-chat-events-sub"}
)

// Each name that reaches gcloud as an argument is refused unless it is a GCP
// resource name, on the field that carries it.
func TestGCPResourceNamesAreRefusedOnCreate(t *testing.T) {
	val := &PlatformAgentCustomValidator{}
	if _, err := val.ValidateCreate(context.Background(), gcpNamesAgent(goodHarness, &goodChat)); err != nil {
		t.Fatalf("valid names refused: %v", err)
	}
	for _, ok := range []string{"example.com:my-project", "eu0:my-project", "123456789012"} {
		h, gc := goodHarness, goodChat
		h.ProjectID, gc.ProjectID = ok, ok
		if _, err := val.ValidateCreate(context.Background(), gcpNamesAgent(h, &gc)); err != nil {
			t.Errorf("project %q refused: %v", ok, err)
		}
	}
	for _, bad := range []string{"-x:my-project", ":my-project", "a:" + strings.Repeat("b", 127)} {
		h := goodHarness
		h.ProjectID = bad
		if _, err := val.ValidateCreate(context.Background(), gcpNamesAgent(h, &goodChat)); err == nil {
			t.Errorf("project %q admitted", bad)
		}
	}
	for _, bad := range []string{"--flags-file=/x", "-p", "Upper", "a b", "a_b"} {
		for field, set := range map[string]func(h *agentv1alpha1.HarnessSpec, gc *agentv1alpha1.GoogleChatSpec){
			"spec.harness.projectId":                func(h *agentv1alpha1.HarnessSpec, _ *agentv1alpha1.GoogleChatSpec) { h.ProjectID = bad },
			"spec.harness.location":                 func(h *agentv1alpha1.HarnessSpec, _ *agentv1alpha1.GoogleChatSpec) { h.Location = bad },
			"spec.harness.clusterName":              func(h *agentv1alpha1.HarnessSpec, _ *agentv1alpha1.GoogleChatSpec) { h.ClusterName = bad },
			"spec.integration.googleChat.projectId": func(_ *agentv1alpha1.HarnessSpec, gc *agentv1alpha1.GoogleChatSpec) { gc.ProjectID = bad },
		} {
			h, gc := goodHarness, goodChat
			set(&h, &gc)
			_, err := val.ValidateCreate(context.Background(), gcpNamesAgent(h, &gc))
			if err == nil || !strings.Contains(err.Error(), field) {
				t.Errorf("%s=%q: err %v; want refused on that field", field, bad, err)
			}
		}
	}
	for _, long := range map[string]func(h *agentv1alpha1.HarnessSpec){
		"spec.harness.location":    func(h *agentv1alpha1.HarnessSpec) { h.Location = strings.Repeat("a", 64) },
		"spec.harness.clusterName": func(h *agentv1alpha1.HarnessSpec) { h.ClusterName = strings.Repeat("a", 64) },
	} {
		h := goodHarness
		long(&h)
		if _, err := val.ValidateCreate(context.Background(), gcpNamesAgent(h, &goodChat)); err == nil {
			t.Errorf("a 64-character name admitted: %+v", h)
		}
	}
	for _, bad := range []string{"--impersonate-service-account=x", "-t", "1topic", "ab", "a b", "a/b", strings.Repeat("a", 256)} {
		for field, set := range map[string]func(gc *agentv1alpha1.GoogleChatSpec){
			"spec.integration.googleChat.topicName":        func(gc *agentv1alpha1.GoogleChatSpec) { gc.TopicName = bad },
			"spec.integration.googleChat.subscriptionName": func(gc *agentv1alpha1.GoogleChatSpec) { gc.SubscriptionName = bad },
		} {
			gc := goodChat
			set(&gc)
			_, err := val.ValidateCreate(context.Background(), gcpNamesAgent(goodHarness, &gc))
			if err == nil || !strings.Contains(err.Error(), field) {
				t.Errorf("%s=%q: err %v; want refused on that field", field, bad, err)
			}
		}
	}
}

// On an update an unchanged value is not checked, so an object stored before
// the patterns can still be edited; a changed one is.
func TestGCPResourceNamesSkipUnchangedFieldsOnUpdate(t *testing.T) {
	val := &PlatformAgentCustomValidator{}
	legacyHarness := goodHarness
	legacyHarness.ClusterName = "Legacy_Cluster"
	legacyChat := goodChat
	legacyChat.TopicName = "1legacy"
	stored := gcpNamesAgent(legacyHarness, &legacyChat)

	edited := gcpNamesAgent(legacyHarness, &legacyChat)
	edited.Spec.Harness.Location = "europe-west1"
	if _, err := val.ValidateUpdate(context.Background(), stored, edited); err != nil {
		t.Errorf("an edit leaving the stored names alone was refused: %v", err)
	}

	changed := gcpNamesAgent(legacyHarness, &legacyChat)
	changed.Spec.Harness.ClusterName = "-x"
	if _, err := val.ValidateUpdate(context.Background(), stored, changed); err == nil || !strings.Contains(err.Error(), "spec.harness.clusterName") {
		t.Errorf("a changed clusterName: err %v; want refused", err)
	}
	changedTopic := gcpNamesAgent(legacyHarness, &legacyChat)
	changedTopic.Spec.Integration.GoogleChat.TopicName = "-t"
	if _, err := val.ValidateUpdate(context.Background(), stored, changedTopic); err == nil || !strings.Contains(err.Error(), "spec.integration.googleChat.topicName") {
		t.Errorf("a changed topicName: err %v; want refused", err)
	}
}
