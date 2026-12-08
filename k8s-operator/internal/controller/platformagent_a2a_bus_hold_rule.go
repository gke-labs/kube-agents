package controller

import (
	"context"
	"fmt"
	"sort"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus version walk's hold rule (docs/designs/nats-bus-walk-hold-rule.md):
//  1. no server is started below N, the newest of the record and every
//     readable server;
//  2. a server moves at most one released minor line;
//  3. a readable server above the record raises the record, which the
//     operator never lowers;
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
		out.anyRead = true
	}
	return out
}

// a2aBusPodsSignature is each bus pod's name, UID, start time and server
// image, so a pod restarted or edited by hand shows as a change.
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
		parts = append(parts, strings.Join([]string{p.Name, string(p.UID), start, image, string(p.Status.Phase)}, "|"))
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

// a2aBusUnsafeTarget reports which servers x would start below n or move
// more than one released line, as "pod runs version" phrases; empty when x
// is safe for every server that answered.
func a2aBusUnsafeTarget(x, n a2aBusServerVersion, servers a2aBusServers) []string {
	var bad []string
	for _, rv := range servers.running {
		if rv.Err != nil || rv.Down {
			continue
		}
		if x.Less(n) || !a2aBusStepAllowed(rv.Version, x) {
			bad = append(bad, fmt.Sprintf("%s runs %s", rv.Pod, rv.Version))
		}
	}
	return bad
}

// a2aBusUnsafeRollMessage says why the bus is held under the hold rule and
// the ways out.
func a2aBusUnsafeRollMessage(kept string, x, n a2aBusServerVersion, bad []string) string {
	if a2aBusStepAllowedForAll(n, bad) && !x.Less(n) {
		return fmt.Sprintf("%s: NATS server %s is more than one released minor line above a server (%s), which upstream doesn't support in one step. The operator holds the bus; set an image at most one released line above every server, or leave the image to the operator, which steps one line at a time.",
			kept, x, strings.Join(bad, ", "))
	}
	return fmt.Sprintf("%s: NATS server %s has run on the stores (the %s annotation records it), and %s, more than one released minor line behind it, so no image is safe for every server: one below %s would start a server older than the stores, and one at or above it would take those servers past a released line in one step. The operator holds the bus. Bring each lagging server forward one released line at a time by hand, or remove the %s annotation, which loses the bus's data.",
		kept, n, a2aBusVersionAnnotation, strings.Join(bad, ", "), n, a2aBusVersionAnnotation)
}

// a2aBusStepAllowedForAll reports whether n itself is a safe image for the
// servers named in bad (their versions are the phrase's last word).
func a2aBusStepAllowedForAll(n a2aBusServerVersion, bad []string) bool {
	for _, b := range bad {
		f := strings.Fields(b)
		v, ok := parseA2ABusServerVersion(f[len(f)-1])
		if !ok || !a2aBusStepAllowed(v, n) {
			return false
		}
	}
	return true
}
