package controller

import (
	"context"
	"fmt"
	"sort"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus version walk's hold rule (docs/designs/spec-nats-deployment.md):
//  1. no server is started below N, the newest of the record and every
//     readable server;
//  2. a server moves at most one released minor line;
//  3. a readable server above the record raises the record, which the
//     operator lowers only to a version a server ran (#9227);
//  4. every decision in a reconcile comes from one read of the servers.

// a2aBusReleasedLines are nats-server's released 2.x minor lines. 2.13 was
// skipped: v2.14.0's release notes say "the 2.13.x version was skipped", and
// the 2.14 upgrade guide is written for users of v2.12.x.
var a2aBusReleasedLines = []int{10, 11, 12, 14, 15}

// a2aBusNextLine is the released minor line after minor, or the one after it
// numerically past the last known line.
func a2aBusNextLine(minor int) int {
	for _, l := range a2aBusReleasedLines {
		if l > minor {
			return l
		}
	}
	return minor + 1
}

// a2aBusStepAllowed reports whether a server on s may be started at x: x is
// s, or above s on the same major, on s's line or the next released one.
// Upstream names no patch floor for upgrading across a line.
func a2aBusStepAllowed(s, x a2aBusServerVersion) bool {
	if x == s {
		return true
	}
	if x.Less(s) || x.Major != s.Major {
		return false
	}
	return x.Minor <= a2aBusNextLine(s.Minor)
}

// a2aBusServers is one read of every bus server's /varz version.
type a2aBusServers struct {
	// read is whether the servers were read this reconcile.
	read bool
	// known is whether every server answered (a missing or non-running
	// pod, or a failed read, makes it false).
	known bool
	// running is every server's read, answered or not.
	running []a2aBusRunningVersion
	// newest is the newest version any server that answered reports.
	newest a2aBusServerVersion
	// anyRead is whether any server answered.
	anyRead bool
	// oldest is the oldest version any server that answered reports.
	oldest a2aBusServerVersion
}

// allRun reports whether every server answered and runs v.
func (s a2aBusServers) allRun(v a2aBusServerVersion) bool {
	if !s.known {
		return false
	}
	for _, rv := range s.running {
		if rv.Version != v {
			return false
		}
	}
	return true
}

// answeredRun reports whether any server was listed and every one that
// answered runs v; a server that didn't answer isn't counted against it.
func (s a2aBusServers) answeredRun(v a2aBusServerVersion) bool {
	if len(s.running) == 0 {
		return false
	}
	for _, rv := range s.running {
		if rv.Err == nil && !rv.Down && rv.Version != v {
			return false
		}
	}
	return true
}

// readA2ABusServers reads every bus server once.
func (r *PlatformAgentReconciler) readA2ABusServers(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet) a2aBusServers {
	out := a2aBusServers{read: true}
	if sts == nil {
		return out
	}
	running, err := r.readA2ABusRunningVersions(ctx, agent, sts)
	if err != nil || len(running) == 0 {
		return out
	}
	out.running, out.known = running, true
	for _, rv := range running {
		if rv.Err != nil || rv.Down {
			out.known = false
			continue
		}
		if !out.anyRead || out.newest.Less(rv.Version) {
			out.newest = rv.Version
		}
		if !out.anyRead || rv.Version.Less(out.oldest) {
			out.oldest = rv.Version
		}
		out.anyRead = true
	}
	return out
}

// a2aBusPodsSignature is each bus pod's name, UID, start time, server image,
// phase and server restart count, so a pod restarted or edited by hand shows
// as a change.
func (r *PlatformAgentReconciler) a2aBusPodsSignature(ctx context.Context, agent *agentv1alpha1.PlatformAgent) string {
	pods := &corev1.PodList{}
	if err := r.podReader().List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels{"app": a2aNATSName(agent)}); err != nil {
		return "unlisted"
	}
	parts := make([]string, 0, len(pods.Items))
	for _, p := range pods.Items {
		image := ""
		for _, c := range p.Spec.Containers {
			if c.Name == a2aNATSServerContainer {
				image = c.Image
			}
		}
		start := ""
		if p.Status.StartTime != nil {
			start = p.Status.StartTime.UTC().String()
		}
		restarts := 0
		for _, cs := range p.Status.ContainerStatuses {
			if cs.Name == a2aNATSServerContainer {
				restarts = int(cs.RestartCount)
			}
		}
		parts = append(parts, strings.Join([]string{p.Name, string(p.UID), start, image, string(p.Status.Phase), fmt.Sprint(restarts)}, "|"))
	}
	sort.Strings(parts)
	return strings.Join(parts, ";")
}

// a2aBusPodsChanged reports whether the bus pods differ from the last read,
// and remembers them.
func (r *PlatformAgentReconciler) a2aBusPodsChanged(ctx context.Context, agent *agentv1alpha1.PlatformAgent) bool {
	sig := r.a2aBusPodsSignature(ctx, agent)
	prev, ok := r.busServersSeen.Load(agent.UID)
	r.busServersSeen.Store(agent.UID, sig)
	return !ok || prev.(string) != sig
}

// a2aBusUnsafeRoll: the image the bus would run breaks the hold rule for at
// least one server.
const a2aBusUnsafeRoll = "UnsafeRoll"

// a2aBusUnsafeTarget reports which servers that answered x would move down
// or more than one released line, as "pod runs version" phrases; empty when
// x is safe for each of them. x below the newest version that has run is
// unsafe on its own, whatever the servers: the caller checks that first.
func a2aBusUnsafeTarget(x a2aBusServerVersion, servers a2aBusServers) []string {
	var bad []string
	for _, rv := range servers.running {
		if rv.Err != nil || rv.Down {
			continue
		}
		if !a2aBusStepAllowed(rv.Version, x) {
			bad = append(bad, fmt.Sprintf("%s runs %s", rv.Pod, rv.Version))
		}
	}
	return bad
}

// a2aBusUnsafeRollMessage says why the bus is held under the hold rule and
// the ways out.
func a2aBusUnsafeRollMessage(kept string, x, n a2aBusServerVersion, bad, atNewest []string) string {
	if len(atNewest) > 0 {
		bad = atNewest
	} else if x.Less(n) {
		return fmt.Sprintf("%s: it is NATS server %s, older than %s, which has run on the stores (the %s annotation records it), and an older server isn't promised to read a newer one's stores. Set an image at NATS server %s or later, at most one released line above every server.",
			kept, x, n, a2aBusVersionAnnotation, n)
	}
	if len(atNewest) == 0 {
		return fmt.Sprintf("%s: NATS server %s is more than one released minor line above a server (%s), which upstream doesn't support in one step. The operator holds the bus; set an image at most one released line above every server, and the operator steps the bus on from there, one line at a time.",
			kept, x, strings.Join(bad, ", "))
	}
	return fmt.Sprintf("%s: NATS server %s has run on the stores, and %s, more than one released minor line behind it, so no image is safe for every server: one below %s would start a server older than the stores, and one at or above it would take those servers past a released line in one step. The operator holds the bus. Bring each lagging server forward one released line at a time by hand, or remove the %s annotation, which loses the bus's data.",
		kept, n, strings.Join(bad, ", "), n, a2aBusVersionAnnotation)
}

// a2aBusContainerStarted reports whether the pod's server container has ever
// run: a pod waiting on its image (ErrImagePull, ImagePullBackOff) never
// started it, and wrote nothing to the stores.
func a2aBusContainerStarted(p *corev1.Pod) bool {
	for _, cs := range p.Status.ContainerStatuses {
		if cs.Name != a2aNATSServerContainer {
			continue
		}
		return cs.RestartCount > 0 || cs.State.Running != nil || cs.State.Terminated != nil || cs.LastTerminationState.Terminated != nil
	}
	// No status for the server container: a pending pod hasn't started it;
	// past that, it isn't known, so it counts as started.
	return p.Status.Phase != corev1.PodPending
}

// a2aBusUnreadBlockers names each server that didn't answer and may have run
// a version above rec, which blocks a roll to rec: a missing pod (its last
// version can't be known), and a pod whose server container has started on
// an image whose tag is above rec, says no version, or is a pre-release. A
// pod whose container never started is ignored, since it wrote nothing.
func (r *PlatformAgentReconciler) a2aBusUnreadBlockers(ctx context.Context, agent *agentv1alpha1.PlatformAgent, srv a2aBusServers, rec a2aBusServerVersion) []string {
	if len(srv.running) == 0 {
		// No server was listed (the list failed, or found none): nothing is
		// known about what ran.
		return []string{"the bus servers can't be listed"}
	}
	var out []string
	for _, rv := range srv.running {
		if rv.Err == nil && !rv.Down {
			continue
		}
		pod := &corev1.Pod{}
		if err := r.podReader().Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: rv.Pod}, pod); err != nil {
			if apierrors.IsNotFound(err) {
				out = append(out, rv.Pod+" (missing)")
			} else {
				out = append(out, rv.Pod+" (its pod can't be read)")
			}
			continue
		}
		if !a2aBusContainerStarted(pod) {
			continue
		}
		// The image it ran, as its spec names it and as its container
		// status reports it: either above rec, or unversioned, blocks.
		images := []string{}
		for _, c := range pod.Spec.Containers {
			if c.Name == a2aNATSServerContainer {
				images = append(images, c.Image)
			}
		}
		for _, cs := range pod.Status.ContainerStatuses {
			// The kubelet may report another tag or a bare digest for the
			// same image: a status image counts only when its tag names a
			// version.
			if _, versioned := a2aBusImageVersion(cs.Image); cs.Name == a2aNATSServerContainer && versioned && (len(images) == 0 || cs.Image != images[0]) {
				images = append(images, cs.Image)
			}
		}
		for _, image := range images {
			if v, ok := a2aBusImageVersion(image); !ok || rec.Less(v) {
				out = append(out, rv.Pod+" ("+image+")")
				break
			}
		}
	}
	return out
}

// a2aBusFloor is the newest version known to have run: the record, or the
// newest server that answered above it. ok is false when neither is known.
func a2aBusFloor(rec *a2aBusVersionRecord, srv a2aBusServers) (a2aBusServerVersion, bool) {
	var floor a2aBusServerVersion
	ok := false
	if rec != nil {
		floor, ok = rec.Version, true
	}
	if srv.anyRead && (!ok || floor.Less(srv.newest)) {
		floor, ok = srv.newest, true
	}
	return floor, ok
}

// a2aBusServersSettled reports whether the last read of the bus servers
// found every server that answered at the record.
func (r *PlatformAgentReconciler) a2aBusServersSettled(agent *agentv1alpha1.PlatformAgent) bool {
	v, ok := r.busServersSettled.Load(agent.UID)
	return ok && v.(bool)
}

// a2aBusServersBehind names each server that answered with a version below
// v, as "pod runs version" phrases.
func a2aBusServersBehind(srv a2aBusServers, v a2aBusServerVersion) []string {
	var behind []string
	for _, rv := range srv.running {
		if rv.Err == nil && !rv.Down && rv.Version.Less(v) {
			behind = append(behind, fmt.Sprintf("%s runs %s", rv.Pod, rv.Version))
		}
	}
	return behind
}
