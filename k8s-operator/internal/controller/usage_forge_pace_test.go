// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"reflect"
	"strings"
	"testing"
	"time"

	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// paceAgent declares one self-managed GitLab and one Gitea beside the GitOps
// repository on github.com, each with a stored token.
func paceAgent() *agentv1alpha1.PlatformAgent {
	agent := usageTestAgent(usageClock(0).Add(-time.Hour))
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{
			{Name: "github", Namespace: "acme"},
			{Name: "gl", Provider: "gitlab", Host: "gitlab.example.com", Namespace: "acme",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl-token"}},
			{Name: "tea", Provider: "gitea", Host: "gitea.example.com", Namespace: "ops",
				CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "tea-token"}},
		},
		Repositories: []agentv1alpha1.RepositorySpec{
			{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
			{Forge: "gl", Repository: "platform/tools", Role: agentv1alpha1.RepositoryRoleManaged},
			{Forge: "tea", Repository: "tools", Role: agentv1alpha1.RepositoryRoleManaged},
		},
	}
	return agent
}

func paceConditions(h *usageHarness) (behind, refused *metav1.Condition) {
	conditions := h.agent().Status.Conditions
	return meta.FindStatusCondition(conditions, forgePaceBehindCondition), meta.FindStatusCondition(conditions, forgePaceRefusedCondition)
}

// setPace gives addr's reading the broker's pace series.
func (s *stubUsageSource) setPace(addr string, watched int64, forges ...usageForgePace) {
	s.mu.Lock()
	defer s.mu.Unlock()
	reading := s.readings[addr]
	reading.Pace = &usageForgePaceReading{WatchedSeconds: watched, Forges: forges}
	s.readings[addr] = reading
}

func behindPace(provider string, calls int64, configured bool, repositories, needed int64) usageForgePace {
	return usageForgePace{Provider: provider, CallsPerHour: calls, Configured: configured, HasCalls: true,
		Repositories: repositories, Needed: needed, Behind: true}
}

func refusedPace(provider string, calls int64, configured bool) usageForgePace {
	return usageForgePace{Provider: provider, CallsPerHour: calls, Configured: configured, HasCalls: true, Refused: true}
}

func quietPace(provider string, calls int64) usageForgePace {
	return usageForgePace{Provider: provider, CallsPerHour: calls, HasCalls: true, Repositories: 20, Needed: 479}
}

const (
	paceBehindDefaultMessage = "gitlab (gitlab.example.com) reports no request quota, so the broker paces its background jobs there at the default of 1,000 requests an hour. " +
		"This install's 2,000 managed repositories there need about 26,666 an hour, so background work is running behind. " +
		"Set KUBEAGENTS_FORGE_CALLS_PER_HOUR in spec.deployment.env to what the forge allows, at least 26,666. The broker restarts to apply it."
	paceBehindConfiguredMessage = "gitlab (gitlab.example.com) reports no request quota, so the broker paces its background jobs there at the configured 5,000 requests an hour (KUBEAGENTS_FORGE_CALLS_PER_HOUR). " +
		"This install's 2,000 managed repositories there need about 26,666 an hour, so background work is running behind. " +
		"Raise KUBEAGENTS_FORGE_CALLS_PER_HOUR in spec.deployment.env to what the forge allows, at least 26,666. The broker restarts to apply it."
	paceBehindNoFigureMessage = "gitlab (gitlab.example.com) reports no request quota, so the broker paces its background jobs there at the configured 50,000 requests an hour (KUBEAGENTS_FORGE_CALLS_PER_HOUR). " +
		"The jobs are held at that pace, so background work is running behind. " +
		"Raise KUBEAGENTS_FORGE_CALLS_PER_HOUR in spec.deployment.env to what the forge allows. The broker restarts to apply it."
	paceBehindTwoForgesMessage = "gitea (gitea.example.com) reports no request quota, so the broker paces its background jobs there at the default of 1,000 requests an hour. " +
		"This install's 300 managed repositories there need about 4,000 an hour, so background work is running behind. " +
		"gitlab (gitlab.example.com) reports no request quota, so the broker paces its background jobs there at the default of 1,000 requests an hour. " +
		"This install's 2,000 managed repositories there need about 26,666 an hour, so background work is running behind. " +
		"Set KUBEAGENTS_FORGE_CALLS_PER_HOUR in spec.deployment.env to what the forge allows, at least 26,666. The broker restarts to apply it."
	paceRefusedConfiguredMessage = "gitlab (gitlab.example.com) keeps refusing requests for rate limit while the broker paces it at the configured 50,000 requests an hour (KUBEAGENTS_FORGE_CALLS_PER_HOUR). " +
		"The value looks higher than the forge allows. Lower it in spec.deployment.env; until then the broker pauses after each refusal, for up to an hour. The broker restarts to apply it."
	paceRefusedDefaultMessage = "gitlab (gitlab.example.com) keeps refusing requests for rate limit while the broker paces it at the default of 1,000 requests an hour. " +
		"The forge looks to allow fewer. Set KUBEAGENTS_FORGE_CALLS_PER_HOUR in spec.deployment.env to what it allows; until then the broker pauses after each refusal, for up to an hour. The broker restarts to apply it."
)

// The broker's body, as it renders the pace families.
func TestPodUsageSource_ReadsTheBrokersPace(t *testing.T) {
	reading, err := scrapeForges(t, forgeBody(
		"# TYPE kubeagents_vcs_forge_pace_watched_seconds gauge",
		"kubeagents_vcs_forge_pace_watched_seconds 4321.500",
		"# TYPE kubeagents_vcs_forge_pace_calls_per_hour gauge",
		`kubeagents_vcs_forge_pace_calls_per_hour{provider="gitea",source="configured"} 5000`,
		`kubeagents_vcs_forge_pace_calls_per_hour{provider="gitlab",source="default"} 1000`,
		`kubeagents_vcs_forge_pace_calls_per_hour{provider="other",source="a_newer_source"} 7`,
		"# TYPE kubeagents_vcs_forge_pace_repositories gauge",
		`kubeagents_vcs_forge_pace_repositories{provider="gitlab"} 2000`,
		"# TYPE kubeagents_vcs_forge_pace_needed_calls_per_hour gauge",
		`kubeagents_vcs_forge_pace_needed_calls_per_hour{provider="gitlab"} 26666`,
		"# TYPE kubeagents_vcs_forge_pace_refusals gauge",
		`kubeagents_vcs_forge_pace_refusals{provider="gitea"} 4`,
		`kubeagents_vcs_forge_pace_refusals{provider="gitlab"} 0`,
		"# TYPE kubeagents_vcs_forge_pace_warning gauge",
		`kubeagents_vcs_forge_pace_warning{provider="gitea",warning="behind"} 0`,
		`kubeagents_vcs_forge_pace_warning{provider="gitea",warning="refused"} 1`,
		`kubeagents_vcs_forge_pace_warning{provider="gitlab",warning="behind"} 1`,
		`kubeagents_vcs_forge_pace_warning{provider="gitlab",warning="refused"} 0`,
		`kubeagents_vcs_forge_pace_warning{provider="gitlab",warning="a_newer_warning"} 1`,
	), usageBrokerCounters)
	if err != nil {
		t.Fatal(err)
	}
	want := &usageForgePaceReading{WatchedSeconds: 4321, Forges: []usageForgePace{
		{Provider: "gitea", CallsPerHour: 5000, Configured: true, HasCalls: true, Refused: true},
		{Provider: "gitlab", CallsPerHour: 1000, HasCalls: true, Repositories: 2000, Needed: 26666, Behind: true},
		{Provider: "other"},
	}}
	if !reflect.DeepEqual(reading.Pace, want) {
		t.Fatalf("pace = %+v, want %+v", reading.Pace, want)
	}
}

// A broker that paces no forge at the assumed figure serves the watched gauge
// alone: an empty reading, which is what clears a condition. A broker that
// predates the series, and any other target's body, carries none.
func TestPodUsageSource_APaceReadingNeedsTheWatchedGauge(t *testing.T) {
	reading, err := scrapeForges(t, forgeBody("kubeagents_vcs_forge_pace_watched_seconds 12.000"), usageBrokerCounters)
	if err != nil {
		t.Fatal(err)
	}
	if reading.Pace == nil || reading.Pace.WatchedSeconds != 12 || len(reading.Pace.Forges) != 0 {
		t.Fatalf("pace = %+v, want an empty reading that has watched 12 s", reading.Pace)
	}
	if reading, err = scrapeForges(t, forgeBody(), usageBrokerCounters); err != nil || reading.Pace != nil {
		t.Fatalf("a broker that predates the series: pace %+v, err %v, want none", reading.Pace, err)
	}
	body := forgeBody("kubeagents_vcs_forge_pace_watched_seconds 12.000", `kubeagents_vcs_forge_pace_warning{provider="gitlab",warning="behind"} 1`)
	for name, counters := range map[string][]string{"the exec tier": usageExecTierCounters, "the chat listener": usageChatCounters} {
		reading, err := scrapeForges(t, body, counters)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if reading.Pace != nil {
			t.Fatalf("%s: pace = %+v, want none", name, reading.Pace)
		}
	}
}

func TestPodUsageSource_APaceBodyPastItsBoundsFailsTheScrape(t *testing.T) {
	series := []string{"kubeagents_vcs_forge_pace_watched_seconds 12.000"}
	for i := 0; i <= usageForgeProviderCeiling; i++ {
		series = append(series, `kubeagents_vcs_forge_pace_refusals{provider="p`+string(rune('a'+i%26))+string(rune('a'+i/26))+`"} 0`)
	}
	if _, err := scrapeForges(t, forgeBody(series...), usageBrokerCounters); err == nil {
		t.Fatal("a body naming more providers than the ceiling was read")
	}
	if _, err := scrapeForges(t, forgeBody("kubeagents_vcs_forge_pace_watched_seconds 1e19"), usageBrokerCounters); err == nil {
		t.Fatal("a watched time past a duration was read")
	}
}

// The wording of each message, whole.
func TestForgePace_TheMessagesReadAsWritten(t *testing.T) {
	agent := paceAgent()
	for name, tc := range map[string]struct {
		forges  []usageForgePace
		behind  string
		refused string
		reason  string
	}{
		"behind the default": {
			forges: []usageForgePace{behindPace("gitlab", 1000, false, 2000, 26666)},
			behind: paceBehindDefaultMessage, reason: forgePaceReasonDefault,
		},
		"behind a configured figure": {
			forges: []usageForgePace{behindPace("gitlab", 5000, true, 2000, 26666)},
			behind: paceBehindConfiguredMessage, reason: forgePaceReasonConfigured,
		},
		// The arithmetic covers the jobs it knows: a figure at or under the one
		// in force is not offered as the one to set.
		"behind with no figure above the one in force": {
			forges: []usageForgePace{behindPace("gitlab", 50000, true, 2000, 26666)},
			behind: paceBehindNoFigureMessage, reason: forgePaceReasonConfigured,
		},
		"behind with the repositories not counted": {
			forges: []usageForgePace{behindPace("gitlab", 50000, true, 0, 0)},
			behind: paceBehindNoFigureMessage, reason: forgePaceReasonConfigured,
		},
		"two forges behind": {
			forges: []usageForgePace{behindPace("gitea", 1000, false, 300, 4000), behindPace("gitlab", 1000, false, 2000, 26666)},
			behind: paceBehindTwoForgesMessage, reason: forgePaceReasonDefault,
		},
		"refused at a configured figure": {
			forges:  []usageForgePace{refusedPace("gitlab", 50000, true)},
			refused: paceRefusedConfiguredMessage, reason: forgePaceReasonConfigured,
		},
		"refused at the default": {
			forges:  []usageForgePace{refusedPace("gitlab", 1000, false)},
			refused: paceRefusedDefaultMessage, reason: forgePaceReasonDefault,
		},
		// A forge that refuses is not asked for more: the broker reports it
		// refused alone, and an entry that says both is read as refused.
		"refused and behind": {
			forges: []usageForgePace{{Provider: "gitlab", CallsPerHour: 1000, HasCalls: true, Repositories: 2000, Needed: 26666,
				Behind: true, Refused: true}},
			refused: paceRefusedDefaultMessage, reason: forgePaceReasonDefault,
		},
		// The setting is one figure for every forge, so a forge that refuses
		// takes the advice to raise it off for the others too.
		"one forge behind and one refused": {
			forges:  []usageForgePace{refusedPace("gitea", 1000, false), behindPace("gitlab", 1000, false, 2000, 26666)},
			refused: "gitea (gitea.example.com)" + paceRefusedDefaultMessage[len("gitlab (gitlab.example.com)"):],
			reason:  forgePaceReasonDefault,
		},
		"a paced forge with no warning": {forges: []usageForgePace{quietPace("gitlab", 1000)}},
		"an entry with no figure":       {forges: []usageForgePace{{Provider: "gitlab", Behind: true, Refused: true}}},
		"no paced forge":                {},
	} {
		t.Run(name, func(t *testing.T) {
			reading := &usageForgePaceReading{WatchedSeconds: 7200, Forges: tc.forges}
			for condition, got := range map[string]*metav1.Condition{
				forgePaceBehindCondition:  forgePaceBehind(agent, reading),
				forgePaceRefusedCondition: forgePaceRefused(agent, reading),
			} {
				want := tc.behind
				if condition == forgePaceRefusedCondition {
					want = tc.refused
				}
				if want == "" {
					if got != nil {
						t.Errorf("%s: %+v, want none", condition, got)
					}
					continue
				}
				if got == nil {
					t.Fatalf("%s: none, want %q", condition, want)
				}
				if got.Message != want {
					t.Errorf("%s message:\n got %q\nwant %q", condition, got.Message, want)
				}
				if got.Type != condition || got.Status != metav1.ConditionTrue || got.Reason != tc.reason || got.ObservedGeneration != agent.Generation {
					t.Errorf("%s: %+v, want True %s at the CR's generation", condition, got, tc.reason)
				}
			}
		})
	}
}

// A provider the operator does not know is named "other" with no host, and
// the host of a known one comes from the spec, never from the broker's label.
func TestForgePace_AProviderIsNamedFromTheSpec(t *testing.T) {
	reading := &usageForgePaceReading{Forges: []usageForgePace{refusedPace(`evil" host`, 1000, false)}}
	cond := forgePaceRefused(paceAgent(), reading)
	if cond == nil || cond.Message != "other"+paceRefusedDefaultMessage[len("gitlab (gitlab.example.com)"):] {
		t.Fatalf("condition %+v, want the provider named other", cond)
	}
}

func TestForgePaceNumber(t *testing.T) {
	for n, want := range map[int64]string{0: "0", 7: "7", 999: "999", 1000: "1,000", 26666: "26,666", 100000: "100,000", 1000000: "1,000,000"} {
		if got := forgePaceNumber(n); got != want {
			t.Errorf("forgePaceNumber(%d) = %q, want %q", n, got, want)
		}
	}
	if got := forgePaceRepositories(1); got != "1 managed repository" {
		t.Errorf("one repository: %q", got)
	}
}

// The conditions follow the broker through the poller: nothing while no forge
// is paced or none is behind, the condition when the broker raises a warning,
// written once while it holds, and gone when the broker reports it over.
// Ready is never written.
func TestForgePace_ConditionsFollowTheBroker(t *testing.T) {
	h := forgeHarness(t, paceAgent())
	h.poll(5)
	if behind, refused := paceConditions(h); behind != nil || refused != nil {
		t.Fatalf("before the broker serves the series: %+v %+v, want none", behind, refused)
	}
	// A forge that reports its quota, and a list short enough: nothing new.
	h.stub.setPace(brokerAddr(), 7200)
	h.poll(10)
	h.stub.setPace(brokerAddr(), 7500, quietPace("gitlab", 1000))
	h.poll(15)
	if behind, refused := paceConditions(h); behind != nil || refused != nil {
		t.Fatalf("with no warning raised: %+v %+v, want none", behind, refused)
	}
	h.stub.setPace(brokerAddr(), 7800, behindPace("gitlab", 1000, false, 2000, 26666))
	h.poll(20)
	behind, refused := paceConditions(h)
	if behind == nil || behind.Status != metav1.ConditionTrue || behind.Reason != forgePaceReasonDefault || behind.Message != paceBehindDefaultMessage {
		t.Fatalf("a forge behind: %+v", behind)
	}
	if refused != nil {
		t.Fatalf("a forge behind set %s: %+v", forgePaceRefusedCondition, refused)
	}
	// A state that holds is written once, though the broker has watched longer.
	version, patches := h.agent().ResourceVersion, h.patches
	h.stub.setPace(brokerAddr(), 8100, behindPace("gitlab", 1000, false, 2000, 26666))
	h.poll(25)
	if h.patches != patches || h.agent().ResourceVersion != version {
		t.Fatalf("a state that holds was written again: %d patches after %d", h.patches, patches)
	}
	// The forge starts refusing: one condition goes and the other comes.
	h.stub.setPace(brokerAddr(), 8400, refusedPace("gitlab", 1000, false))
	h.poll(30)
	behind, refused = paceConditions(h)
	if behind != nil || refused == nil || refused.Message != paceRefusedDefaultMessage {
		t.Fatalf("a refusing forge: behind %+v, refused %+v", behind, refused)
	}
	h.stub.setPace(brokerAddr(), 12000, quietPace("gitlab", 1000))
	h.poll(35)
	if behind, refused := paceConditions(h); behind != nil || refused != nil {
		t.Fatalf("after the warnings ended: %+v %+v, want none", behind, refused)
	}
	if ready := meta.FindStatusCondition(h.agent().Status.Conditions, "Ready"); ready != nil {
		t.Fatalf("the poller wrote Ready: %+v", ready)
	}
}

// A broker that restarted knows nothing of the hour before, so a warning it
// does not report is not taken as over until it has watched an hour: the
// condition stays through the restart that applies a new figure, is rewritten
// at once if the broker raises it again, and goes once the hour has passed.
func TestForgePace_ARestartedBrokerDoesNotClearUntilItHasWatchedAnHour(t *testing.T) {
	h := forgeHarness(t, paceAgent())
	h.stub.setPace(brokerAddr(), 9000, behindPace("gitlab", 1000, false, 2000, 26666))
	h.poll(5)
	h.stub.setPace(brokerAddr(), 30)
	h.poll(10)
	h.stub.setPace(brokerAddr(), forgePaceWatchSeconds-1, quietPace("gitlab", 30000))
	h.poll(15)
	if behind, _ := paceConditions(h); behind == nil || behind.Message != paceBehindDefaultMessage {
		t.Fatalf("under an hour after a restart: %+v, want the condition as it stood", behind)
	}
	// Raised again inside the hour, at the new figure: written at once.
	h.stub.setPace(brokerAddr(), 1800, behindPace("gitlab", 5000, true, 2000, 26666))
	h.poll(20)
	if behind, _ := paceConditions(h); behind == nil || behind.Message != paceBehindConfiguredMessage || behind.Reason != forgePaceReasonConfigured {
		t.Fatalf("raised again after a restart: %+v", behind)
	}
	h.stub.setPace(brokerAddr(), forgePaceWatchSeconds, quietPace("gitlab", 30000))
	h.poll(25)
	if behind, _ := paceConditions(h); behind != nil {
		t.Fatalf("an hour after a restart with no warning: %+v, want none", behind)
	}
}

// A restart to a higher figure can turn "behind" into "refused" inside the
// hour: the advice to raise the figure goes at once, it does not stand beside
// the advice to lower it until the broker has watched an hour.
func TestForgePace_ARefusingForgeTakesBehindOffAtOnceAfterARestart(t *testing.T) {
	h := forgeHarness(t, paceAgent())
	h.stub.setPace(brokerAddr(), 9000, behindPace("gitlab", 1000, false, 2000, 26666))
	h.poll(5)
	if behind, _ := paceConditions(h); behind == nil {
		t.Fatal("the forge behind set no condition")
	}
	h.stub.setPace(brokerAddr(), 1200, refusedPace("gitlab", 50000, true))
	h.poll(10)
	behind, refused := paceConditions(h)
	if behind != nil {
		t.Fatalf("%s stayed beside %s: %q", forgePaceBehindCondition, forgePaceRefusedCondition, behind.Message)
	}
	if refused == nil || refused.Message != paceRefusedConfiguredMessage {
		t.Fatalf("the refusing forge: %+v", refused)
	}
	// Refused itself still waits out the hour after a restart.
	h.stub.setPace(brokerAddr(), 60, quietPace("gitlab", 20000))
	h.poll(15)
	if _, refused := paceConditions(h); refused == nil {
		t.Fatalf("%s was removed by a broker that had watched a minute", forgePaceRefusedCondition)
	}
}

// Two providers that disagree: the one that refuses decides. ForgePaceBehind
// is not written beside ForgePaceRefused, and one already there goes at once.
func TestForgePace_ARefusingForgeTakesBehindOffForAnotherProviderToo(t *testing.T) {
	h := forgeHarness(t, paceAgent())
	h.stub.setPace(brokerAddr(), 600, behindPace("gitlab", 1000, false, 2000, 26666))
	h.poll(5)
	if behind, _ := paceConditions(h); behind == nil {
		t.Fatal("the forge behind set no condition")
	}
	h.stub.setPace(brokerAddr(), 900, refusedPace("gitea", 1000, false), behindPace("gitlab", 1000, false, 2000, 26666))
	h.poll(10)
	behind, refused := paceConditions(h)
	if behind != nil {
		t.Fatalf("%s stands beside %s: %q", forgePaceBehindCondition, forgePaceRefusedCondition, behind.Message)
	}
	if refused == nil || !strings.HasPrefix(refused.Message, "gitea (gitea.example.com) keeps refusing") {
		t.Fatalf("the refusing forge: %+v", refused)
	}
}

// The other way round: a restart to a lower figure can turn "refused" into
// "behind" inside the hour, and the advice to lower the figure goes at once.
func TestForgePace_AForgeBehindTakesRefusedOffAtOnceAfterARestart(t *testing.T) {
	h := forgeHarness(t, paceAgent())
	h.stub.setPace(brokerAddr(), 9000, refusedPace("gitlab", 50000, true))
	h.poll(5)
	if _, refused := paceConditions(h); refused == nil {
		t.Fatal("the refusing forge set no condition")
	}
	h.stub.setPace(brokerAddr(), 1500, behindPace("gitlab", 5000, true, 2000, 26666))
	h.poll(10)
	behind, refused := paceConditions(h)
	if refused != nil {
		t.Fatalf("%s stayed beside %s: %q", forgePaceRefusedCondition, forgePaceBehindCondition, refused.Message)
	}
	if behind == nil || behind.Message != paceBehindConfiguredMessage {
		t.Fatalf("the forge behind: %+v", behind)
	}
}

// On GitHub the broker keeps a quota per repository owner, so its count is one
// owner's, and the message says that and not "this install's".
func TestForgePace_ACountIsSaidToBeOneOwnersOnAForgeWithAQuotaPerOwner(t *testing.T) {
	reading := &usageForgePaceReading{WatchedSeconds: 7200, Forges: []usageForgePace{behindPace("github", 1000, false, 2000, 13333)}}
	want := "github (github.com) reports no request quota, so the broker paces its background jobs there at the default of 1,000 requests an hour. " +
		"One repository owner there has 2,000 managed repositories, which need about 13,333 an hour, so background work is running behind. " +
		"Set KUBEAGENTS_FORGE_CALLS_PER_HOUR in spec.deployment.env to what the forge allows, at least 13,333. The broker restarts to apply it."
	if cond := forgePaceBehind(paceAgent(), reading); cond == nil || cond.Message != want {
		t.Fatalf("message:\n got %+v\nwant %q", cond, want)
	}
}

// With two hosts declared for one provider the broker's count is one host's,
// and the message says that and does not put the count on both.
func TestForgePace_ACountIsSaidToBeOneHostsWhenTheProviderHasTwo(t *testing.T) {
	agent := paceAgent()
	agent.Spec.Integration.Forges = append(agent.Spec.Integration.Forges, agentv1alpha1.ForgeSpec{
		Name: "gl2", Provider: "gitlab", Host: "gitlab.internal.example", Namespace: "acme",
		CredentialsRef: &agentv1alpha1.ForgeCredentialsRef{Name: "gl2-token"}})
	reading := &usageForgePaceReading{WatchedSeconds: 7200, Forges: []usageForgePace{behindPace("gitlab", 1000, false, 2000, 26666)}}
	want := "gitlab (gitlab.example.com, gitlab.internal.example) reports no request quota, so the broker paces its background jobs there at the default of 1,000 requests an hour. " +
		"One of those hosts has 2,000 managed repositories, which need about 26,666 an hour, so background work is running behind. " +
		"Set KUBEAGENTS_FORGE_CALLS_PER_HOUR in spec.deployment.env to what the forge allows, at least 26,666. The broker restarts to apply it."
	if cond := forgePaceBehind(agent, reading); cond == nil || cond.Message != want {
		t.Fatalf("message:\n got %+v\nwant %q", cond, want)
	}
}

// A poll that reads no broker, or a broker that predates the series, leaves
// both conditions as they are.
func TestForgePace_AnUnreadBrokerLeavesTheConditions(t *testing.T) {
	h := forgeHarness(t, paceAgent())
	h.stub.setPace(brokerAddr(), 9000, refusedPace("gitlab", 50000, true))
	h.poll(5)
	h.stub.fail(brokerAddr(), usageScrapeKindConnect)
	h.poll(10)
	if _, refused := paceConditions(h); refused == nil || refused.Message != paceRefusedConfiguredMessage {
		t.Fatalf("after an unread poll: %+v, want it as it stood", refused)
	}
	if err := h.p.projectForgePace(context.Background(), h.agent(), nil); err != nil {
		t.Fatal(err)
	}
	if _, refused := paceConditions(h); refused == nil {
		t.Fatal("a poll with no pace reading removed the condition")
	}
}

// The patch carries the resource version: a CR that changed since the poll
// read it refuses the write, which the next poll makes.
func TestForgePace_AWriteOverAChangedCRIsLeftForTheNextPoll(t *testing.T) {
	h := forgeHarness(t, paceAgent())
	ctx := context.Background()
	read := h.agent()
	other := h.agent()
	meta.SetStatusCondition(&other.Status.Conditions, metav1.Condition{
		Type: "AnotherWriters", Status: metav1.ConditionTrue, Reason: "Set", Message: "set after the poll read the CR",
	})
	if err := h.cl.Status().Update(ctx, other); err != nil {
		t.Fatal(err)
	}
	reading := &usageForgePaceReading{WatchedSeconds: 7200, Forges: []usageForgePace{behindPace("gitlab", 1000, false, 2000, 26666)}}
	if err := h.p.projectForgePace(ctx, read, reading); err != nil {
		t.Fatalf("a conflict is not an error: %v", err)
	}
	if behind, _ := paceConditions(h); behind != nil {
		t.Fatalf("the write went over a changed CR: %+v", behind)
	}
	if err := h.p.projectForgePace(ctx, h.agent(), reading); err != nil {
		t.Fatal(err)
	}
	if behind, _ := paceConditions(h); behind == nil {
		t.Fatal("the next write did not set the condition")
	}
	if meta.FindStatusCondition(h.agent().Status.Conditions, "AnotherWriters") == nil {
		t.Fatal("the other writer's condition was lost")
	}
}

// During a rollout the poll can read two brokers: the one that reports a paced
// forge is taken, and of two alike the one that has watched longer.
func TestUsageForgePaceForPoll_TheServingBrokersReadingIsTaken(t *testing.T) {
	paced := &usageForgePaceReading{WatchedSeconds: 40, Forges: []usageForgePace{quietPace("gitlab", 1000)}}
	older := &usageForgePaceReading{WatchedSeconds: 9000}
	young := &usageForgePaceReading{WatchedSeconds: 5}
	for name, tc := range map[string]struct {
		pods []usageScrapedPod
		want *usageForgePaceReading
	}{
		"no broker":                    {pods: []usageScrapedPod{{}}, want: nil},
		"a paced forge before none":    {pods: []usageScrapedPod{{Pace: older}, {Pace: paced}, {}}, want: paced},
		"a paced forge stays":          {pods: []usageScrapedPod{{Pace: paced}, {Pace: older}}, want: paced},
		"the longer watch of two":      {pods: []usageScrapedPod{{Pace: young}, {Pace: older}}, want: older},
		"the longer watch, either way": {pods: []usageScrapedPod{{Pace: older}, {Pace: young}}, want: older},
	} {
		if got := usageForgePaceForPoll(tc.pods); got != tc.want {
			t.Errorf("%s: %+v, want %+v", name, got, tc.want)
		}
	}
}
