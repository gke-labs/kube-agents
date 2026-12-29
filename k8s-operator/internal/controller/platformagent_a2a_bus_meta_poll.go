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
	"encoding/json"
	"fmt"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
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
// that is settled (no roll, no conversion, no bus migration; the provision
// Job may be held or running, as it is after a roll that re-creates it), also
// reads each server's view of the meta group and writes A2ABusServersCurrent.
// A server the agreed leader hasn't listed as current for busMetaOutsideAfter
// turns it False, which Degraded follows (A2ABusServerOutsideMetaGroup), and
// a single stray is then restarted once under guards (repairBusMeta,
// platformagent_a2a_bus_meta_repair.go).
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
	// busMetaOutsideAnnotation records, while A2ABusServersCurrent names
	// servers outside, each one named and when it was first seen outside
	// (JSON, pod to RFC 3339 time). The clock itself is in the poller's
	// memory, which an operator restart or an unsettled poll empties; the
	// record keeps a server that is still outside named instead of reading
	// it as back. It is read only while the condition is False, so a record
	// a failed write left behind changes nothing.
	busMetaOutsideAnnotation = "kubeagents.x-k8s.io/a2a-bus-meta-outside"
)

// pollBusMeta judges the meta group of a settled, provisioned bus and writes
// A2ABusServersCurrent. A one-server bus has no meta group to judge and no
// condition. A server whose view can't be read pauses the clock and leaves the
// condition; a server not running restarts the clock.
func (p *BusStreamPoller) pollBusMeta(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, streak *busStreamStreak, now time.Time) error {
	replicas := int(busServers(sts))
	if replicas < 2 {
		streak.metaOutside, streak.metaLag, streak.metaUnlistedPrev, streak.metaRepairHeld = nil, nil, nil, ""
		if err := p.removeConditionOf(ctx, agent, busMetaCurrentConditionType); err != nil {
			return err
		}
		return p.writeBusMetaOutside(ctx, agent, nil)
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
		streak.metaOutside, streak.metaLag, streak.metaUnlistedPrev, streak.metaRepairHeld = nil, nil, nil, ""
		return nil
	}
	if v.Formed {
		streak.metaOutside, streak.metaLag, streak.metaUnlistedPrev, streak.metaRepairHeld = nil, nil, nil, ""
		if err := p.setCondition(ctx, agent, metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionTrue, Reason: busMetaReasonAllCurrent,
			Message: fmt.Sprintf("All %d servers agree on the JetStream meta leader %s, which lists every other server as current.", replicas, v.Leader)}); err != nil {
			return err
		}
		return p.writeBusMetaOutside(ctx, agent, nil)
	}
	// A server the standing report names, still outside, keeps the time the
	// report gives it when the poller's own memory of it is gone.
	var recorded map[string]time.Time
	if busMetaOutsideCondition(agent) != nil {
		recorded = busMetaOutsideRecord(agent)
	}
	lagPrev := streak.metaLag
	lags := map[string]uint64{}
	for _, pod := range v.Outside {
		if lag, ok := a2aBusStrayLag(views, v.Leader, pod); ok {
			lags[pod] = lag
		}
	}
	unlisted := map[string]bool{}
	if v.Leader != "" {
		for _, pod := range v.Outside {
			if _, ok := lags[pod]; !ok {
				unlisted[pod] = true
			}
		}
	}
	defer func() { streak.metaUnlistedPrev = unlisted }()
	streak.metaLag = lags
	seen := map[string]time.Time{}
	for _, pod := range v.Outside {
		since, ok := streak.metaOutside[pod]
		if !ok {
			since = now
			if at, named := recorded[pod]; named {
				since = at
			}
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
		// Every server it named is back: none is in the record and still
		// outside, or it would have been named above.
		if cond := busMetaOutsideCondition(agent); cond != nil {
			if err := p.setCondition(ctx, agent, metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionTrue, Reason: busMetaReasonNoneOutsideLong,
				Message: fmt.Sprintf("No server has been outside the JetStream meta group for %s; %s left it at the last poll and is named if it is still outside after that.",
					busMetaOutsideAfter, strings.Join(v.Outside, ", "))}); err != nil {
				return err
			}
		}
		return p.writeBusMetaOutside(ctx, agent, nil)
	}
	slices.Sort(named)
	// The record goes first: a condition written without it would be lost
	// to the next restart, while a record without the condition is never
	// read.
	record := make(map[string]time.Time, len(named))
	for _, pod := range named {
		record[pod] = seen[pod]
	}
	if err := p.writeBusMetaOutside(ctx, agent, record); err != nil {
		return err
	}
	note, err := p.repairBusMeta(ctx, agent, sts, views, v, lagPrev, streak, now)
	if err != nil {
		// The report doesn't wait on the repair: the server is named all the
		// same, and the message says the restart couldn't be tried.
		logf.FromContext(ctx).Error(err, "the A2A bus meta repair failed; trying again next poll", "agent", agent.Name)
		note = fmt.Sprintf("The operator couldn't try a restart this poll (%v); it tries again next poll.", err)
	}
	return p.setCondition(ctx, agent, metav1.Condition{Type: busMetaCurrentConditionType, Status: metav1.ConditionFalse, Reason: busMetaReasonServerOutside,
		Message: busMetaOutsideMessage(agent, v, named, earliest, note)})
}

// busMetaOutsideRecord reads busMetaOutsideAnnotation; a missing or
// unreadable record is empty, which only restarts the clock.
func busMetaOutsideRecord(agent *agentv1alpha1.PlatformAgent) map[string]time.Time {
	raw := agent.Annotations[busMetaOutsideAnnotation]
	if raw == "" {
		return nil
	}
	var stored map[string]time.Time
	if err := json.Unmarshal([]byte(raw), &stored); err != nil {
		return nil
	}
	return stored
}

// writeBusMetaOutside stores record on busMetaOutsideAnnotation, or removes
// it when record is empty, skipping a write that would change nothing.
func (p *BusStreamPoller) writeBusMetaOutside(ctx context.Context, agent *agentv1alpha1.PlatformAgent, record map[string]time.Time) error {
	raw := ""
	if len(record) > 0 {
		utc := make(map[string]time.Time, len(record))
		for pod, at := range record {
			utc[pod] = at.UTC().Truncate(time.Second)
		}
		b, err := json.Marshal(utc)
		if err != nil {
			return err
		}
		raw = string(b)
	}
	if agent.Annotations[busMetaOutsideAnnotation] == raw || agent.DeletionTimestamp != nil {
		return nil
	}
	base := agent.DeepCopy()
	if raw == "" {
		delete(agent.Annotations, busMetaOutsideAnnotation)
	} else {
		if agent.Annotations == nil {
			agent.Annotations = map[string]string{}
		}
		agent.Annotations[busMetaOutsideAnnotation] = raw
	}
	if err := p.r.Patch(ctx, agent, client.MergeFrom(base)); err != nil {
		agent.Annotations = base.Annotations
		return err
	}
	return nil
}

// busMetaOutsideMessage names the servers outside, since when, and what to do.
// note is the operator's own repair of one stray (repairBusMeta): that it
// restarted it, or which guard holds the restart back. With a note, the
// repair's outcome is the next step, so the message gives no delete command;
// without one, it says how to restart the stray by hand.
func busMetaOutsideMessage(agent *agentv1alpha1.PlatformAgent, v a2aBusMetaVerdict, named []string, since time.Time, note string) string {
	who := strings.Join(named, ", ")
	withNote := func(msg string) string {
		if note == "" {
			return msg
		}
		return msg + " " + note
	}
	if v.Leader == "" {
		return withNote(fmt.Sprintf("The A2A bus's servers (%s) have agreed on no JetStream meta leader since %s: the bus can't place or change streams until they do, and a server outage now stops it. This isn't one stray to restart; read each server's log for its meta-group votes.",
			who, since.UTC().Format(time.RFC3339)))
	}
	if len(named) > 1 {
		return withNote(fmt.Sprintf("%s have been outside the JetStream meta group led by %s since %s: the leader lists none of them as current. With more than one server out this isn't a stray to restart, so leave the pods as they are: deleting them takes the streams' other copies away. Read each server's log, and open an issue with each server's /jsz output.",
			who, v.Leader, since.UTC().Format(time.RFC3339)))
	}
	outside := fmt.Sprintf("%s has been outside the JetStream meta group led by %s since %s: the leader doesn't list it as current. The other servers hold quorum, so the bus serves, but one more server down stops it.",
		who, v.Leader, since.UTC().Format(time.RFC3339))
	if note != "" {
		return withNote(outside)
	}
	cmds := make([]string, 0, len(named))
	for _, pod := range named {
		cmds = append(cmds, fmt.Sprintf("kubectl -n %s delete pod %s", agent.Namespace, pod))
	}
	return fmt.Sprintf("%s Restarting the server usually brings it back: %s.", outside, strings.Join(cmds, "; "))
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
