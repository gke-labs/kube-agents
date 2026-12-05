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
	"io"
	"net"
	"net/http"
	"strconv"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The guarded one-time restart of a server left outside a provisioned bus's
// meta group (#7907 part 3, the maintainers' decision A).
//
// Once A2ABusServersCurrent names a server (outside for busMetaOutsideAfter),
// the poller restarts it by deleting its pod, the StatefulSet recreating it
// on the same volume, which is what brought the incident's server back by
// hand. Only when every guard holds:
//
//   - exactly one server is outside and the agreed leader lists the rest as
//     current, so they are a quorum without it;
//   - it hasn't been restarted for the StatefulSet's current revision, nor in
//     the last a2aBusMetaRepairWindow (then it is left for a person);
//   - the bus isn't rolling, no bus migration holds provisioning, and no
//     config reload is pending (a reload can restart a server itself);
//   - its meta lag hasn't fallen since the last poll: a server catching up is
//     left to finish;
//   - every stream it hosts, and every stream it is a member of, keeps a
//     majority of current replicas on the other servers (an R1 stream on it
//     alone refuses).
//
// The record goes on the StatefulSet before the delete, so a failed delete or
// an operator restart never leads to a second one. Every restart is a Warning
// Event; every refusal is named in the condition's message and, when it
// changes, in a Normal Event.
const (
	// a2aBusMetaRepairAnnotation, on the bus StatefulSet, records each
	// server restarted for being outside a provisioned bus's meta group: a
	// JSON object of pod name to a2aBusMetaRepair. Its own patch, so the
	// StatefulSet's server-side apply leaves it.
	a2aBusMetaRepairAnnotation = "kubeagents.x-k8s.io/a2a-meta-repaired"
	// a2aBusMetaRepairWindow: at most one restart per server in this long,
	// whatever the revision.
	a2aBusMetaRepairWindow = 24 * time.Hour
	// a2aBusMetaRepairedReason is the Warning Event on a restart; the same
	// reason the fresh-bus repair uses.
	a2aBusMetaRepairedReason = a2aBusMetaRestartedReason
	// a2aBusMetaRepairHeldReason is the Normal Event naming the guard that
	// held a restart back.
	a2aBusMetaRepairHeldReason = "A2ABusServerRepairHeld"
	// a2aBusJszStreamsQuery asks /jsz for each stream the server hosts, with
	// its replica group, and nothing about consumers.
	a2aBusJszStreamsQuery = "?streams=true"
)

// The guards, as the condition and the Events name them.
const (
	a2aBusRepairGuardOneOutside       = "more than one server is outside, or no leader is agreed"
	a2aBusRepairGuardOnce             = "it was already restarted once for this revision or in the last 24 hours, so it is left for a person"
	a2aBusRepairGuardRoll             = "the bus is rolling"
	a2aBusRepairGuardMigration        = "a bus migration holds provisioning"
	a2aBusRepairGuardReload           = "a config reload is pending"
	a2aBusRepairGuardLagFalling       = "its meta lag fell since the last poll, or there is no earlier reading, so it may still be catching up"
	a2aBusRepairGuardStreamQuorum     = "a stream it hosts would have no quorum without it"
	a2aBusRepairGuardUnreadable       = "the streams it hosts couldn't be read"
	a2aBusRepairGuardRecordUnreadable = "the restart record on the bus StatefulSet can't be read, so it is left for a person"
	a2aBusRepairGuardPodGone          = "its pod is gone, not this StatefulSet's, or already terminating"
)

// a2aBusMetaRepair is one server's restart record.
type a2aBusMetaRepair struct {
	Revision string `json:"revision"`
	At       int64  `json:"at"`
	// DeleteFailed is why the pod delete after the record failed, when it
	// did. The delete may still have happened, so the restart isn't tried
	// again, but it isn't reported as one either.
	DeleteFailed string `json:"deleteFailed,omitempty"`
}

// a2aBusStreamMember is one replica of a stream, as a server reports it.
type a2aBusStreamMember struct {
	Name    string
	Current bool
}

// a2aBusStreamCluster is a stream's replica group as one server reports it:
// its leader, and the leader and replicas as members.
type a2aBusStreamCluster struct {
	Leader  string
	Members []a2aBusStreamMember
}

// readA2ABusMetaRepairs reads the restart record; ok is false when the
// annotation is there but can't be read.
func readA2ABusMetaRepairs(sts *appsv1.StatefulSet) (map[string]a2aBusMetaRepair, bool) {
	out := map[string]a2aBusMetaRepair{}
	if raw := sts.Annotations[a2aBusMetaRepairAnnotation]; raw != "" {
		if err := json.Unmarshal([]byte(raw), &out); err != nil || out == nil {
			return map[string]a2aBusMetaRepair{}, false
		}
	}
	return out, true
}

// a2aBusStrayLag is the stray's meta lag as the leader reports it.
func a2aBusStrayLag(views []a2aBusServerView, leader, stray string) (uint64, bool) {
	for _, view := range views {
		if view.Pod != leader {
			continue
		}
		for _, peer := range view.Replicas {
			if peer.Name == stray {
				return peer.Lag, true
			}
		}
	}
	return 0, false
}

// a2aBusRepairInputs is what the guards read.
type a2aBusRepairInputs struct {
	verdict       a2aBusMetaVerdict
	sts           *appsv1.StatefulSet
	migrating     bool
	reloadPending bool
	lagNow        uint64
	haveNow       bool
	lagPrev       uint64
	havePrev      bool
	// unlistedNow and unlistedPrev: the leader didn't list the stray at
	// all at this poll and the last.
	unlistedNow  bool
	unlistedPrev bool
	record       map[string]a2aBusMetaRepair
	recordOK     bool
	now          time.Time
}

// a2aBusRepairRefusal is the first guard that holds the restart back, "" when
// none does. The stream-quorum guard is checked separately, since it reads
// the servers.
func a2aBusRepairRefusal(in a2aBusRepairInputs) string {
	v := in.verdict
	if v.Leader == "" || len(v.Outside) != 1 {
		return a2aBusRepairGuardOneOutside
	}
	if !in.recordOK {
		return a2aBusRepairGuardRecordUnreadable
	}
	if rec, ok := in.record[v.Outside[0]]; ok &&
		(rec.Revision == in.sts.Status.UpdateRevision || in.now.Sub(time.Unix(rec.At, 0)) < a2aBusMetaRepairWindow) {
		return a2aBusRepairGuardOnce
	}
	st := in.sts.Status
	replicas := busServers(in.sts)
	if st.CurrentRevision != st.UpdateRevision || st.ReadyReplicas != replicas || st.UpdatedReplicas != replicas || st.ObservedGeneration < in.sts.Generation {
		return a2aBusRepairGuardRoll
	}
	if in.migrating {
		return a2aBusRepairGuardMigration
	}
	if in.reloadPending {
		return a2aBusRepairGuardReload
	}
	// Not catching up: listed both times with a lag that didn't fall, or
	// not listed by the leader at all, both times.
	listedSteady := in.haveNow && in.havePrev && in.lagNow >= in.lagPrev
	unlistedSteady := in.unlistedNow && in.unlistedPrev
	if !listedSteady && !unlistedSteady {
		return a2aBusRepairGuardLagFalling
	}
	return ""
}

// a2aBusStreamsKeepQuorum reports whether every stream the stray hosts, or is
// a member of on another server's report, keeps a majority of current
// replicas without it. Each stream is judged from its own leader's report,
// the one whose replica states are first-hand: a stream the stray leads, or
// whose leader's report is missing, refuses. Only members that are this bus's
// servers count; a member nats-server couldn't name refuses, since it may be
// the stray.
func a2aBusStreamsKeepQuorum(stray string, servers map[string]bool, byServer map[string]map[string]a2aBusStreamCluster) bool {
	names := map[string]bool{}
	for name := range byServer[stray] {
		names[name] = true
	}
	for server, streams := range byServer {
		if server == stray {
			continue
		}
		for name, cluster := range streams {
			for _, m := range cluster.Members {
				if m.Name == stray {
					names[name] = true
				}
			}
		}
	}
	for name := range names {
		// The leader is the server whose own report names itself leader;
		// another server's view, the stray's above all, can be stale. None,
		// or more than one, refuses.
		leader := ""
		for server, streams := range byServer {
			if server == stray {
				continue
			}
			if c, ok := streams[name]; ok && c.Leader == server {
				if leader != "" {
					return false
				}
				leader = server
			}
		}
		if leader == "" {
			return false
		}
		cluster := byServer[leader][name]
		current := 0
		for _, m := range cluster.Members {
			if !servers[m.Name] {
				return false
			}
			if m.Name != stray && m.Current {
				current++
			}
		}
		if current < len(cluster.Members)/2+1 {
			return false
		}
	}
	return true
}

// repairBusMeta applies the guards to the named stray and restarts it when
// they all hold. It returns the note for the condition's message.
func (p *BusStreamPoller) repairBusMeta(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, views []a2aBusServerView, v a2aBusMetaVerdict, lagPrev map[string]uint64, streak *busStreamStreak, now time.Time) (string, error) {
	record, recordOK := readA2ABusMetaRepairs(sts)
	in := a2aBusRepairInputs{verdict: v, sts: sts, migrating: busMigrationHoldsProvision(agent), record: record, recordOK: recordOK, now: now}
	if len(v.Outside) == 1 {
		stray := v.Outside[0]
		in.lagNow, in.haveNow = a2aBusStrayLag(views, v.Leader, stray)
		in.lagPrev, in.havePrev = lagPrev[stray]
		in.unlistedNow = !in.haveNow && v.Leader != ""
		in.unlistedPrev = streak.metaUnlistedPrev[stray]
	}
	pending, err := p.busReloadPending(ctx, agent)
	if err != nil {
		return "", err
	}
	in.reloadPending = pending
	refusal := a2aBusRepairRefusal(in)
	if refusal == a2aBusRepairGuardOnce && len(v.Outside) == 1 {
		if rec := record[v.Outside[0]]; rec.DeleteFailed != "" {
			refusal = fmt.Sprintf("it tried a restart at %s but the delete failed (%s); not knowing whether it happened, it doesn't try again for this revision or in 24 hours, so it is left for a person",
				time.Unix(rec.At, 0).UTC().Format(time.RFC3339), rec.DeleteFailed)
		}
	}
	if refusal == "" {
		byServer := map[string]map[string]a2aBusStreamCluster{}
		servers := map[string]bool{}
		for _, view := range views {
			servers[view.Pod] = true
		}
		for _, view := range views {
			streams, err := p.r.readA2ABusServerStreams(ctx, agent, view.Pod)
			if err != nil {
				refusal = a2aBusRepairGuardUnreadable
				break
			}
			byServer[view.Pod] = streams
		}
		if refusal == "" && !a2aBusStreamsKeepQuorum(v.Outside[0], servers, byServer) {
			refusal = a2aBusRepairGuardStreamQuorum
		}
	}
	if refusal != "" {
		if streak.metaRepairHeld != refusal {
			streak.metaRepairHeld = refusal
			p.r.Recorder.Eventf(agent, corev1.EventTypeNormal, a2aBusMetaRepairHeldReason,
				"Not restarting A2A bus server %s, outside the JetStream meta group: %s.", a2aBusStrayName(v), refusal)
		}
		return "The operator isn't restarting it: " + refusal + ".", nil
	}
	stray := v.Outside[0]
	note, restarted, err := p.restartBusStray(ctx, agent, sts, stray, in, now)
	if err != nil || restarted {
		streak.metaRepairHeld = ""
		return note, err
	}
	if note != "" {
		// The delete deleted nothing, or failed: no restart to report.
		if streak.metaRepairHeld != note {
			streak.metaRepairHeld = note
			p.r.Recorder.Eventf(agent, corev1.EventTypeNormal, a2aBusMetaRepairHeldReason,
				"Not restarting A2A bus server %s, outside the JetStream meta group: %s", stray, note)
		}
		return note, nil
	}
	if streak.metaRepairHeld != a2aBusRepairGuardPodGone {
		streak.metaRepairHeld = a2aBusRepairGuardPodGone
		p.r.Recorder.Eventf(agent, corev1.EventTypeNormal, a2aBusMetaRepairHeldReason,
			"Not restarting A2A bus server %s, outside the JetStream meta group: %s.", stray, a2aBusRepairGuardPodGone)
	}
	return "The operator isn't restarting it: " + a2aBusRepairGuardPodGone + ".", nil
}

// restartBusStray records the restart on the StatefulSet, then deletes the
// stray's pod.
func (p *BusStreamPoller) restartBusStray(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, stray string, in a2aBusRepairInputs, now time.Time) (string, bool, error) {
	pod := &corev1.Pod{}
	if err := p.r.podReader().Get(ctx, client.ObjectKey{Namespace: sts.Namespace, Name: stray}, pod); err != nil {
		return "", false, client.IgnoreNotFound(err)
	}
	if owner := metav1.GetControllerOf(pod); owner == nil || owner.UID != sts.UID || pod.DeletionTimestamp != nil {
		return "", false, nil
	}
	record := in.record
	record[stray] = a2aBusMetaRepair{Revision: sts.Status.UpdateRevision, At: now.Unix()}
	raw, err := json.Marshal(record)
	if err != nil {
		return "", false, err
	}
	// Optimistically locked: a roll the reconciler started since the read
	// changes the StatefulSet, fails this patch, and leaves no record and
	// no delete; the next poll judges the bus again.
	patch := client.MergeFromWithOptions(sts.DeepCopy(), client.MergeFromWithOptimisticLock{})
	if sts.Annotations == nil {
		sts.Annotations = map[string]string{}
	}
	sts.Annotations[a2aBusMetaRepairAnnotation] = string(raw)
	if err := p.r.Patch(ctx, sts, patch); err != nil {
		return "", false, err
	}
	var opts []client.DeleteOption
	if pod.UID != "" {
		uid := pod.UID
		opts = append(opts, client.Preconditions{UID: &uid})
	}
	if err := p.r.Delete(ctx, pod, opts...); err != nil {
		if apierrors.IsNotFound(err) || apierrors.IsConflict(err) {
			// Nothing was deleted: the pod went, or changed since it was
			// read (the UID precondition). The record entry goes back, so
			// the next poll judges the server afresh.
			delete(record, stray)
			if perr := p.writeBusMetaRepairs(ctx, sts, record); perr != nil {
				return fmt.Sprintf("The operator didn't restart it: its pod changed or went before the delete, so nothing was restarted, but its restart record couldn't be taken back (%v), so it is left for a person.", perr), false, nil
			}
			return "The operator didn't restart it: its pod changed or went before the delete, so nothing was restarted; the next poll looks again.", false, nil
		}
		// The delete may still have happened: the record stands, so no
		// second restart, and says the delete failed.
		reason := err.Error()
		if len(reason) > 200 {
			reason = reason[:200]
		}
		record[stray] = a2aBusMetaRepair{Revision: sts.Status.UpdateRevision, At: now.Unix(), DeleteFailed: reason}
		_ = p.writeBusMetaRepairs(ctx, sts, record)
		return fmt.Sprintf("The operator tried to restart it at %s, but the delete failed (%s); not knowing whether it happened, it doesn't try again for this revision or in 24 hours, so it is left for a person.",
			now.UTC().Format(time.RFC3339), reason), false, nil
	}
	lag := "not listed by the leader on two polls"
	if in.haveNow {
		lag = fmt.Sprintf("its meta lag not falling (%d, was %d)", in.lagNow, in.lagPrev)
	}
	p.r.Recorder.Eventf(agent, corev1.EventTypeWarning, a2aBusMetaRepairedReason,
		"Restarted A2A bus server %s once: outside the JetStream meta group led by %s for at least %s, %s, every stream it hosts keeping a quorum without it, and no roll, migration or reload under way.",
		stray, in.verdict.Leader, busMetaOutsideAfter, lag)
	return fmt.Sprintf("The operator restarted it once at %s.", now.UTC().Format(time.RFC3339)), true, nil
}

// writeBusMetaRepairs stores record on the StatefulSet's restart-record
// annotation with an optimistically locked patch.
func (p *BusStreamPoller) writeBusMetaRepairs(ctx context.Context, sts *appsv1.StatefulSet, record map[string]a2aBusMetaRepair) error {
	raw, err := json.Marshal(record)
	if err != nil {
		return err
	}
	patch := client.MergeFromWithOptions(sts.DeepCopy(), client.MergeFromWithOptimisticLock{})
	if sts.Annotations == nil {
		sts.Annotations = map[string]string{}
	}
	sts.Annotations[a2aBusMetaRepairAnnotation] = string(raw)
	return p.r.Patch(ctx, sts, patch)
}

func a2aBusStrayName(v a2aBusMetaVerdict) string {
	if len(v.Outside) == 1 {
		return v.Outside[0]
	}
	return fmt.Sprint(v.Outside)
}

// busReloadPending reports whether a config reload the operator asked for is
// pending, from the config Secret's metadata alone.
func (p *BusStreamPoller) busReloadPending(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	meta := &metav1.PartialObjectMetadata{}
	meta.SetGroupVersionKind(corev1.SchemeGroupVersion.WithKind("Secret"))
	if err := p.r.a2aReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: a2aNATSConfigSecretName(agent)}, meta); err != nil {
		return false, client.IgnoreNotFound(err)
	}
	_, pending := meta.Annotations[a2aBusReloadRequestedAnnotation]
	return pending, nil
}

// readA2ABusServerStreams reads one server's streams with their replica
// groups from /jsz?streams=true at its pod IP.
func (r *PlatformAgentReconciler) readA2ABusServerStreams(ctx context.Context, agent *agentv1alpha1.PlatformAgent, podName string) (map[string]a2aBusStreamCluster, error) {
	if r.busServerStreams != nil {
		return r.busServerStreams(ctx, agent, podName)
	}
	pod := &corev1.Pod{}
	if err := r.podReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: podName}, pod); err != nil {
		return nil, err
	}
	if pod.Status.PodIP == "" {
		return nil, fmt.Errorf("pod %s has no IP yet", podName)
	}
	ctx, cancel := context.WithTimeout(ctx, a2aBusVarzTimeout)
	defer cancel()
	url := "http://" + net.JoinHostPort(pod.Status.PodIP, strconv.Itoa(a2aNATSMonitorPort)) + a2aBusJszPath + a2aBusJszStreamsQuery
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	resp, err := a2aBusJszClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("%s answered %s", url, resp.Status)
	}
	return decodeA2ABusServerStreams(io.LimitReader(resp.Body, a2aBusJszMaxBytes))
}

func decodeA2ABusServerStreams(body io.Reader) (map[string]a2aBusStreamCluster, error) {
	var jsz struct {
		Accounts []struct {
			Name    string `json:"name"`
			Streams []struct {
				Name    string `json:"name"`
				Cluster *struct {
					Leader   string `json:"leader"`
					Replicas []struct {
						Name    string `json:"name"`
						Current bool   `json:"current"`
						Offline bool   `json:"offline"`
					} `json:"replicas"`
				} `json:"cluster"`
			} `json:"stream_detail"`
		} `json:"account_details"`
	}
	if err := json.NewDecoder(body).Decode(&jsz); err != nil {
		return nil, err
	}
	out := map[string]a2aBusStreamCluster{}
	for _, acct := range jsz.Accounts {
		for _, s := range acct.Streams {
			var c a2aBusStreamCluster
			if s.Cluster != nil {
				c.Leader = s.Cluster.Leader
				if s.Cluster.Leader != "" {
					c.Members = append(c.Members, a2aBusStreamMember{Name: s.Cluster.Leader, Current: true})
				}
				for _, r := range s.Cluster.Replicas {
					c.Members = append(c.Members, a2aBusStreamMember{Name: r.Name, Current: r.Current && !r.Offline})
				}
			}
			out[acct.Name+"/"+s.Name] = c
		}
	}
	return out, nil
}
