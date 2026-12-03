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
	"fmt"
	"slices"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The running bus's JetStream meta group (#7907).
//
// checkA2ABusMeta (platformagent_a2a_nats_meta.go) looks at the meta group
// only before a provision Job is created, so a server that drops out of a
// provisioned bus, or rejoins it after an upgrade's roll and never catches up,
// went unseen: Ready stays True (BusProvisioned is a provisioned-once record),
// and A2ABusMetaGroup is the provision path's, cleared on every pass that
// doesn't look. Once in an upgrade a server stayed outside for over ten
// minutes, its meta lag rising, until a person deleted its pod.
//
// So the bus-stream poller, on every poll of a provisioned multi-server bus
// that is settled (no roll, no conversion, no provision Job running), also
// reads each server's view of the meta group and writes A2ABusServersCurrent.
// A server the agreed leader hasn't listed as current for busMetaOutsideAfter
// turns it False, which Degraded follows (A2ABusServerOutsideMetaGroup).
// Ready doesn't: every bus stream is created at the bus's replica count, so
// with one server out the rest still hold each stream's quorum and the bus
// serves; what is lost is the room for one more failure.
//
// Measured (#7907): a server restarted on a provisioned three-server bus is
// listed current within about a second of its pod turning Ready, across
// same-config and nats.conf-changing rolls alike, so the floor is two orders
// of magnitude above a healthy rejoin.
const (
	busMetaCurrentConditionType = "A2ABusServersCurrent"
	// busMetaReasonAllCurrent: the servers agree on a leader that lists
	// every other server as current.
	busMetaReasonAllCurrent = "AllCurrent"
	// busMetaReasonServerOutside: a server has been outside the meta group
	// for at least busMetaOutsideAfter.
	busMetaReasonServerOutside = "ServerOutsideMetaGroup"
	// busMetaReasonNoneOutsideLong: a server is outside, but none has been
	// for busMetaOutsideAfter; written only to replace a False that named a
	// server since back.
	busMetaReasonNoneOutsideLong = "NoneOutsideLong"
	// busMetaOutsideAfter is how long a server stays outside before it is
	// named.
	busMetaOutsideAfter = 5 * time.Minute
	// busMetaPollSlack is how far short of busMetaOutsideAfter a sighting may
	// fall and still count: the polls are busStreamsPollInterval apart, and
	// a tick's per-agent clock can land a few seconds earlier than the
	// last, which would otherwise hold the report a whole extra poll.
	busMetaPollSlack = busStreamsPollInterval / 10
	// conditionReasonA2ABusServerOutsideMetaGroup is Degraded's reason
	// while A2ABusServersCurrent names a server outside.
	conditionReasonA2ABusServerOutsideMetaGroup = "A2ABusServerOutsideMetaGroup"
)

// pollBusMeta judges the meta group of a settled, provisioned bus and writes
// A2ABusServersCurrent. A one-server bus has no meta group to judge and no
// condition. A server whose view can't be read pauses the clock and leaves the
// condition; a server not running restarts the clock.
func (p *BusStreamPoller) pollBusMeta(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, streak *busStreamStreak, now time.Time) error {
	replicas := int(busServers(sts))
	if replicas < 2 {
		streak.metaOutside = nil
		return p.removeConditionOf(ctx, agent, busMetaCurrentConditionType)
	}
	views, err := p.r.readA2ABusServerViews(ctx, agent, sts)
	if err != nil {
		return err
	}
	v := judgeA2ABusMeta(views, replicas)
	if !v.Known {
		// A server whose view couldn't be read says nothing either way: the
		// record stands, so the clock pauses, and nothing is written. A stuck
		// server whose /jsz sometimes times out is still named.
		return nil
	}
	if len(v.Down) > 0 {
		// A server not running is usually one being restarted: whatever was
		// outside starts again from its return.
		streak.metaOutside = nil
		return nil
	}
	if v.Formed {
		streak.metaOutside = nil
		return p.setCondition(ctx, agent, metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionTrue, Reason: busMetaReasonAllCurrent,
			Message: fmt.Sprintf("All %d servers agree on the JetStream meta leader %s, which lists every other server as current.", replicas, v.Leader)})
	}
	seen := map[string]time.Time{}
	for _, pod := range v.Outside {
		since, ok := streak.metaOutside[pod]
		if !ok {
			since = now
		}
		seen[pod] = since
	}
	streak.metaOutside = seen
	var named []string
	var earliest time.Time
	for _, pod := range v.Outside {
		if since := seen[pod]; now.Sub(since) >= busMetaOutsideAfter-busMetaPollSlack {
			named = append(named, pod)
			if earliest.IsZero() || since.Before(earliest) {
				earliest = since
			}
		}
	}
	if len(named) == 0 {
		// Nobody has been outside long enough. A False naming a server that
		// has since rejoined (while another left a moment ago) gives way.
		if cond := busMetaOutsideCondition(agent); cond != nil {
			return p.setCondition(ctx, agent, metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionTrue, Reason: busMetaReasonNoneOutsideLong,
				Message: fmt.Sprintf("No server has been outside the JetStream meta group for %s; %s left it at the last poll and is named if it is still outside after that.",
					busMetaOutsideAfter, strings.Join(v.Outside, ", "))})
		}
		return nil
	}
	slices.Sort(named)
	return p.setCondition(ctx, agent, metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionFalse, Reason: busMetaReasonServerOutside,
		Message: busMetaOutsideMessage(agent, v, named, earliest)})
}

// busMetaOutsideMessage names the servers outside, since when, and what to do.
func busMetaOutsideMessage(agent *agentv1alpha1.PlatformAgent, v a2aBusMetaVerdict, named []string, since time.Time) string {
	who := strings.Join(named, ", ")
	if v.Leader == "" {
		return fmt.Sprintf("The A2A bus's servers (%s) have agreed on no JetStream meta leader since %s: the bus can't place or change streams until they do, and a server outage now stops it. This isn't one stray to restart; read each server's log for its meta-group votes.",
			who, since.UTC().Format(time.RFC3339))
	}
	cmds := make([]string, 0, len(named))
	for _, pod := range named {
		cmds = append(cmds, fmt.Sprintf("kubectl -n %s delete pod %s", agent.Namespace, pod))
	}
	return fmt.Sprintf("%s has been outside the JetStream meta group led by %s since %s: the leader doesn't list it as current. The other servers hold quorum, so the bus serves, but one more server down stops it. Restarting the server usually brings it back: %s.",
		who, v.Leader, since.UTC().Format(time.RFC3339), strings.Join(cmds, "; "))
}

// removeConditionOf removes one of the poller's conditions, if present.
func (p *BusStreamPoller) removeConditionOf(ctx context.Context, agent *agentv1alpha1.PlatformAgent, condType string) error {
	if meta.FindStatusCondition(agent.Status.Conditions, condType) == nil || agent.DeletionTimestamp != nil {
		return nil
	}
	base := agent.DeepCopy()
	meta.RemoveStatusCondition(&agent.Status.Conditions, condType)
	return p.r.Status().Patch(ctx, agent, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{}))
}

// busMetaOutsideCondition returns A2ABusServersCurrent while it names a
// server outside the meta group, for Degraded; nil otherwise.
func busMetaOutsideCondition(agent *agentv1alpha1.PlatformAgent) *metav1.Condition {
	cond := meta.FindStatusCondition(agent.Status.Conditions, busMetaCurrentConditionType)
	if cond == nil || cond.Status != metav1.ConditionFalse {
		return nil
	}
	return cond
}
