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
	"fmt"
	"strconv"
	"strings"

	dto "github.com/prometheus/client_model/go"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The ForgePaceBehind and ForgePaceRefused conditions, from the broker's pace
// series, which the usage poller reads off the stateful broker's metrics
// listener as it reads the forge connection. Where a forge reports no request
// quota the broker paces its background jobs at a figure it assumes
// (KUBEAGENTS_FORGE_CALLS_PER_HOUR, 1,000 when unset), and the figure can be
// wrong two ways that nothing else shows: too low for the repository list, so
// the jobs that walk it run behind, or higher than the forge allows, so the
// forge refuses calls and the broker pauses. The broker judges both, with two
// thresholds each; the operator writes what it reports. Each condition is on
// the PlatformAgent only while its warning is raised, and neither touches
// Ready, since the agent still answers.
const (
	forgePaceBehindCondition  = "ForgePaceBehind"
	forgePaceRefusedCondition = "ForgePaceRefused"

	// The reasons, of either condition: where the figure in force came from.
	forgePaceReasonDefault    = "DefaultFigure"
	forgePaceReasonConfigured = "ConfiguredFigure"

	// forgePaceEnv is the setting the messages name, in spec.deployment.env.
	forgePaceEnv = "KUBEAGENTS_FORGE_CALLS_PER_HOUR"

	// forgePaceWatchSeconds is how long a broker's budget must have watched
	// before a warning it does not report is taken as over: its warnings look
	// back an hour, and a broker that restarted knows nothing of the hour
	// before (forge_budget.PACE_WINDOW_SECONDS).
	forgePaceWatchSeconds = 3600

	// The messages' text. The figure reads "the default of 1,000 requests an
	// hour" or "the configured 5,000 requests an hour
	// (KUBEAGENTS_FORGE_CALLS_PER_HOUR)".
	forgePaceDefaultFigureFormat    = "the default of %s requests an hour"
	forgePaceConfiguredFigureFormat = "the configured %s requests an hour (" + forgePaceEnv + ")"
	forgePaceOneRepository          = "1 managed repository"
	forgePaceRepositoriesFormat     = "%s managed repositories"
	forgePaceClauseSeparator        = " "
	forgePaceThousands              = ","
	forgePaceThousandsGroup         = 3

	forgePaceBehindFormat     = "%s reports no request quota, so the broker paces its background jobs there at %s."
	forgePaceBehindNeedFormat = " This install's %s there need about %s an hour, so background work is running behind."
	// With two or more hosts declared for the provider the broker's count is one
	// host's (the series are by provider), and the message says so.
	forgePaceBehindNeedOneHostFormat = " One of those hosts has %s, which need about %s an hour, so background work is running behind."
	// On a forge that keeps a request quota per repository owner the broker's
	// count is one owner's (forge_budget.Pace), and the message says so.
	forgePaceBehindNeedOneOwnerFormat = " One repository owner there has %s, which need about %s an hour, so background work is running behind."
	// forgePaceOwnerQuotaProvider is the provider whose forge keeps a quota
	// per repository owner (the broker's Forge.quota_scope): GitHub alone.
	forgePaceOwnerQuotaProvider  = "github"
	forgePaceBehindHeld          = " The jobs are held at that pace, so background work is running behind."
	forgePaceBehindSetVerb       = "Set"
	forgePaceBehindRaiseVerb     = "Raise"
	forgePaceBehindHintFormat    = "%s " + forgePaceEnv + " in spec.deployment.env to what the forge allows%s. The broker restarts to apply it."
	forgePaceBehindAtLeastFormat = ", at least %s"

	forgePaceRefusedFormat         = "%s keeps refusing requests for rate limit while the broker paces it at %s."
	forgePaceRefusedDefaultHint    = "The forge looks to allow fewer. Set " + forgePaceEnv + " in spec.deployment.env to what it allows; until then the broker pauses after each refusal, for up to an hour. The broker restarts to apply it."
	forgePaceRefusedConfiguredHint = "The value looks higher than the forge allows. Lower it in spec.deployment.env; until then the broker pauses after each refusal, for up to an hour. The broker restarts to apply it."
)

// usageForgePaceSeries is every pace family the stateful broker's body is
// read for.
var usageForgePaceSeries = []string{
	vcsForgePaceWatchedSeries,
	vcsForgePaceCallsSeries,
	vcsForgePaceRepositoriesSeries,
	vcsForgePaceNeededSeries,
	vcsForgePaceRefusalsSeries,
	vcsForgePaceWarningSeries,
}

// usageFoldForgePace reads one per-provider pace sample into its entry. A
// source or a warning outside the closed vocabularies is a newer broker's and
// is not read; the refusals count is read by nothing here, since a message
// carries no figure that moves from poll to poll.
func usageFoldForgePace(entry *usageForgePace, name string, metric *dto.Metric, value float64) {
	switch name {
	case vcsForgePaceCallsSeries:
		switch usageLabelValue(metric, vcsPaceSourceLabel) {
		case vcsPaceSourceDefault:
			entry.CallsPerHour, entry.Configured, entry.HasCalls = int64(value), false, true
		case vcsPaceSourceConfigured:
			entry.CallsPerHour, entry.Configured, entry.HasCalls = int64(value), true, true
		}
	case vcsForgePaceRepositoriesSeries:
		entry.Repositories = int64(value)
	case vcsForgePaceNeededSeries:
		entry.Needed = int64(value)
	case vcsForgePaceWarningSeries:
		raised := value == vcsPaceWarningRaised
		switch usageLabelValue(metric, vcsPaceWarningLabel) {
		case vcsPaceWarningBehind:
			entry.Behind = raised
		case vcsPaceWarningRefused:
			entry.Refused = raised
		}
	}
}

// usageForgePaceForPoll is the pace reading this poll projects: the stateful
// broker's, or nil when no body carried one, which leaves both conditions as
// they stand. During an active-standby rollout the poll can read two brokers:
// one that reports a paced forge is taken before one that reports none, and
// of two alike the one that has watched longer, which is the one serving.
func usageForgePaceForPoll(scraped []usageScrapedPod) *usageForgePaceReading {
	var best *usageForgePaceReading
	for _, s := range scraped {
		if s.Pace == nil {
			continue
		}
		if best == nil || (len(s.Pace.Forges) > 0) != (len(best.Forges) > 0) {
			if best == nil || len(s.Pace.Forges) > 0 {
				best = s.Pace
			}
			continue
		}
		if s.Pace.WatchedSeconds > best.WatchedSeconds {
			best = s.Pace
		}
	}
	return best
}

// forgePaceNumber writes a count with thousands separators, as the docs and
// the design write these figures: 26,666.
func forgePaceNumber(n int64) string {
	digits := strconv.FormatInt(n, 10)
	if n < 0 || len(digits) <= forgePaceThousandsGroup {
		return digits
	}
	var out strings.Builder
	lead := len(digits) % forgePaceThousandsGroup
	if lead > 0 {
		out.WriteString(digits[:lead])
	}
	for i := lead; i < len(digits); i += forgePaceThousandsGroup {
		if out.Len() > 0 {
			out.WriteString(forgePaceThousands)
		}
		out.WriteString(digits[i : i+forgePaceThousandsGroup])
	}
	return out.String()
}

func forgePaceRepositories(n int64) string {
	if n == 1 {
		return forgePaceOneRepository
	}
	return fmt.Sprintf(forgePaceRepositoriesFormat, forgePaceNumber(n))
}

// forgePaceFigure is the figure in force as a message says it, and the reason
// that goes with it.
func forgePaceFigure(entry usageForgePace) (figure, reason string) {
	if entry.Configured {
		return fmt.Sprintf(forgePaceConfiguredFigureFormat, forgePaceNumber(entry.CallsPerHour)), forgePaceReasonConfigured
	}
	return fmt.Sprintf(forgePaceDefaultFigureFormat, forgePaceNumber(entry.CallsPerHour)), forgePaceReasonDefault
}

// forgePaceRaised is the entries a warning is raised for, in the reading's
// provider order. An entry with no figure is left out: a message cannot say
// what paces it.
func forgePaceRaised(reading *usageForgePaceReading, raised func(usageForgePace) bool) []usageForgePace {
	var out []usageForgePace
	for _, entry := range reading.Forges {
		if entry.HasCalls && raised(entry) {
			out = append(out, entry)
		}
	}
	return out
}

// forgePaceBehind is the ForgePaceBehind condition a reading calls for, or nil
// when no forge is behind its figure or any forge is refusing. The message names each forge by provider
// and the hosts the spec declares for it, with the figure that paces it and,
// when the broker's arithmetic gives one above that figure, how many managed
// repositories it has and the figure they need (of one repository owner, said
// so, on a forge that keeps a quota per owner; of one of its hosts, said so,
// when the spec declares several); then, once, what to set. It names no
// repository.
func forgePaceBehind(agent *agentv1alpha1.PlatformAgent, reading *usageForgePaceReading) *metav1.Condition {
	// The setting is one figure for every forge: while any forge refuses at
	// it, no forge is told to raise it.
	if len(forgePaceRaised(reading, func(e usageForgePace) bool { return e.Refused })) > 0 {
		return nil
	}
	entries := forgePaceRaised(reading, func(e usageForgePace) bool { return e.Behind })
	if len(entries) == 0 {
		return nil
	}
	hosts := forgeHosts(agent)
	_, reason := forgePaceFigure(entries[0])
	clauses := make([]string, 0, len(entries))
	var most int64
	for _, entry := range entries {
		figure, _ := forgePaceFigure(entry)
		clause := fmt.Sprintf(forgePaceBehindFormat, forgeLabel(forgeProviderName(entry.Provider), hosts), figure)
		// A needed figure at or under the one in force would tell the reader
		// to set what is already set: the arithmetic does not cover every job.
		if entry.Repositories > 0 && entry.Needed > entry.CallsPerHour {
			format := forgePaceBehindNeedFormat
			switch {
			case entry.Provider == forgePaceOwnerQuotaProvider:
				format = forgePaceBehindNeedOneOwnerFormat
			case len(hosts[forgeProviderName(entry.Provider)]) > 1:
				format = forgePaceBehindNeedOneHostFormat
			}
			clause += fmt.Sprintf(format, forgePaceRepositories(entry.Repositories), forgePaceNumber(entry.Needed))
			most = max(most, entry.Needed)
		} else {
			clause += forgePaceBehindHeld
		}
		clauses = append(clauses, clause)
	}
	verb, atLeast := forgePaceBehindSetVerb, ""
	if entries[0].Configured {
		verb = forgePaceBehindRaiseVerb
	}
	if most > 0 {
		atLeast = fmt.Sprintf(forgePaceBehindAtLeastFormat, forgePaceNumber(most))
	}
	return &metav1.Condition{
		Type:               forgePaceBehindCondition,
		Status:             metav1.ConditionTrue,
		Reason:             reason,
		ObservedGeneration: agent.Generation,
		Message: strings.Join(clauses, forgePaceClauseSeparator) + forgePaceClauseSeparator +
			fmt.Sprintf(forgePaceBehindHintFormat, verb, atLeast),
	}
}

// forgePaceRefused is the ForgePaceRefused condition a reading calls for, or
// nil when no paced forge keeps refusing. The message carries no count of
// refusals, which moves from poll to poll; the broker's series and its log do.
func forgePaceRefused(agent *agentv1alpha1.PlatformAgent, reading *usageForgePaceReading) *metav1.Condition {
	entries := forgePaceRaised(reading, func(e usageForgePace) bool { return e.Refused })
	if len(entries) == 0 {
		return nil
	}
	hosts := forgeHosts(agent)
	_, reason := forgePaceFigure(entries[0])
	clauses := make([]string, 0, len(entries)+1)
	for _, entry := range entries {
		figure, _ := forgePaceFigure(entry)
		clauses = append(clauses, fmt.Sprintf(forgePaceRefusedFormat, forgeLabel(forgeProviderName(entry.Provider), hosts), figure))
	}
	hint := forgePaceRefusedDefaultHint
	if entries[0].Configured {
		hint = forgePaceRefusedConfiguredHint
	}
	return &metav1.Condition{
		Type:               forgePaceRefusedCondition,
		Status:             metav1.ConditionTrue,
		Reason:             reason,
		ObservedGeneration: agent.Generation,
		Message:            strings.Join(append(clauses, hint), forgePaceClauseSeparator),
	}
}

// projectForgePace writes each pace condition when its reason or its message
// changed, and removes one whose warning is over. A reading that raises no
// warning removes a condition only once the broker's budget has watched for
// forgePaceWatchSeconds: a broker that restarted, as it does to apply a new
// figure, cannot yet say the forge keeps up, so the condition stays until it
// can, and is not taken off and put back around every restart. The one case
// that does not wait is a reading that raises the other warning: one that
// raises "refused" takes ForgePaceBehind off at once, and one that raises
// "behind" and no "refused" takes ForgePaceRefused off at once, so the advice
// to raise the figure never stands beside the advice to lower it. A poll that
// read no pace series leaves both as they stand. The messages hold no figure
// that moves from poll to poll, so a forge that stays in one state is written
// once. The patch carries the resource version, because it replaces the
// conditions list whole; a conflict is left for the next poll.
func (p *UsageCounterPoller) projectForgePace(ctx context.Context, agent *agentv1alpha1.PlatformAgent, reading *usageForgePaceReading) error {
	if reading == nil {
		return nil
	}
	base := agent.DeepCopy()
	changed := false
	behind, refused := forgePaceBehind(agent, reading), forgePaceRefused(agent, reading)
	for condition, want := range map[string]*metav1.Condition{
		forgePaceBehindCondition:  behind,
		forgePaceRefusedCondition: refused,
	} {
		existing := meta.FindStatusCondition(agent.Status.Conditions, condition)
		// The other warning raised by this reading ends this one at once.
		other := refused
		if condition == forgePaceRefusedCondition {
			other = behind
		}
		over := reading.WatchedSeconds >= forgePaceWatchSeconds || other != nil
		switch {
		case want == nil && existing != nil && over:
			meta.RemoveStatusCondition(&agent.Status.Conditions, condition)
			changed = true
		case want != nil && (existing == nil || existing.Status != want.Status || existing.Reason != want.Reason || existing.Message != want.Message):
			meta.SetStatusCondition(&agent.Status.Conditions, *want)
			changed = true
		}
	}
	if !changed {
		return nil
	}
	if err := p.r.Status().Patch(ctx, agent, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{})); err != nil {
		if apierrors.IsConflict(err) {
			logf.FromContext(ctx).WithName(usagePollerLogName).Info("the CR changed under the forge pace conditions write; it is retried next poll",
				"platformagent", client.ObjectKeyFromObject(agent).String())
			return nil
		}
		return fmt.Errorf("patching the %s and %s conditions: %w", forgePaceBehindCondition, forgePaceRefusedCondition, err)
	}
	return nil
}
