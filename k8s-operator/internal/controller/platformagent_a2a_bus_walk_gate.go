package controller

import (
	"context"
	"fmt"
	"sort"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// a2aBusGateResult is one read of the gate a hop passes before the walk
// renders the next. Failed names the first signal that didn't hold, in one
// line for the condition's message. Settled is whether the bus StatefulSet
// had finished rolling, which starts a stuck hop's clock.
type a2aBusGateResult struct {
	Pass    bool
	Settled bool
	Failed  string
}

// readA2ABusWalkGate reads whether the bus is current on hop: the StatefulSet
// settled with no provision Job running, every server reporting hop from its
// /varz, BusStreamsPresent True on one server (not False on several), and, on a bus of more than one server, the
// meta group formed with every server current and every stream's replicas
// current by its own leader's report, with at least one stream seen. It reads the servers only, never a client
// operation: an ephemeral consumer create can hang on these versions with a
// server down (#7104), which says nothing about the hop. One read; the walk
// counts reads (a2aBusWalkDwell), so a passing blip can't advance it.
func (r *PlatformAgentReconciler) readA2ABusWalkGate(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, hop a2aBusServerVersion) a2aBusGateResult {
	return r.readA2ABusWalkGateFrom(ctx, agent, sts, hop, a2aBusServers{})
}

// readA2ABusWalkGateFrom is readA2ABusWalkGate deciding the servers' versions
// from srv when it was read this reconcile, so the step is decided on the
// same read the guard's final gate checks (the hold rule's one read).
func (r *PlatformAgentReconciler) readA2ABusWalkGateFrom(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet, hop a2aBusServerVersion, srv a2aBusServers) a2aBusGateResult {
	fail := func(settled bool, format string, args ...any) a2aBusGateResult {
		return a2aBusGateResult{Settled: settled, Failed: fmt.Sprintf(format, args...)}
	}
	p := &BusStreamPoller{r: r}
	if sts == nil || !a2aBusSettledFor(sts, agent) {
		return fail(false, "the bus StatefulSet is still rolling")
	}
	if _, state, err := p.provisionJob(ctx, agent); err != nil {
		return fail(true, "the provision Job can't be read")
	} else if state == busJobRunning {
		return fail(true, "the provision Job is running")
	}
	versions, err := srv.running, error(nil)
	if !srv.read || len(srv.running) == 0 {
		versions, err = r.readA2ABusRunningVersions(ctx, agent, sts)
	}
	if err != nil {
		return fail(true, "the bus servers can't be listed")
	}
	servers := map[string]bool{}
	for _, v := range versions {
		switch {
		case v.Down:
			return fail(true, "server %s isn't running", v.Pod)
		case v.Err != nil:
			return fail(true, "server %s's version can't be read", v.Pod)
		case v.Version != hop:
			return fail(true, "server %s reports NATS server %s, not %s", v.Pod, v.Version, hop)
		}
		servers[v.Pod] = true
	}
	replicas := int(busServers(sts))
	// A one-server bus is judged by its server alone, so it needs
	// BusStreamsPresent True. A multi-server bus is judged from every
	// server's /jsz below; there BusStreamsPresent holds the gate only when
	// it is False (a stream the provision Job creates is missing), not while
	// it is Unknown, as it stays without the exporter image.
	c := meta.FindStatusCondition(agent.Status.Conditions, busStreamsPresentConditionType)
	if replicas <= 1 && (c == nil || c.Status != metav1.ConditionTrue) {
		return fail(true, "%s isn't True", busStreamsPresentConditionType)
	}
	if replicas > 1 && c != nil && c.Status == metav1.ConditionFalse {
		return fail(true, "%s is False", busStreamsPresentConditionType)
	}
	if replicas <= 1 {
		return a2aBusGateResult{Pass: true, Settled: true}
	}
	views, err := r.readA2ABusServerViews(ctx, agent, sts)
	if err != nil {
		return fail(true, "the meta group can't be read")
	}
	switch v := judgeA2ABusMeta(views, replicas); {
	case len(v.Down) > 0:
		return fail(true, "server %s isn't running", strings.Join(v.Down, ", "))
	case len(v.Unreadable) > 0:
		return fail(true, "server %s's meta group view can't be read", strings.Join(v.Unreadable, ", "))
	case !v.Known:
		return fail(true, "the meta group can't be read from every server")
	case v.Leader == "":
		return fail(true, "the meta group has no agreed leader")
	case len(v.Outside) > 0 || !v.Formed:
		return fail(true, "server %s is outside the meta group", strings.Join(v.Outside, ", "))
	}
	byServer := map[string]map[string]a2aBusStreamCluster{}
	for name := range servers {
		streams, err := r.readA2ABusServerStreams(ctx, agent, name)
		if err != nil {
			return fail(true, "server %s's streams can't be read", name)
		}
		byServer[name] = streams
	}
	seen := 0
	for _, streams := range byServer {
		seen += len(streams)
	}
	if seen == 0 {
		// Every bus provisions streams; a read that decodes none is no
		// evidence their replicas are current (#8571).
		return fail(true, "no stream was seen in any server's /jsz")
	}
	if stream := a2aBusStreamNotAllCurrent(servers, byServer); stream != "" {
		return fail(true, "stream %s doesn't have every replica current", stream)
	}
	return a2aBusGateResult{Pass: true, Settled: true}
}

// a2aBusSettledFor is the bus-stream poller's settled test (busSettled) for a
// StatefulSet already read: rolled out, at the server count the CR records,
// every replica ready and updated.
func a2aBusSettledFor(sts *appsv1.StatefulSet, agent *agentv1alpha1.PlatformAgent) bool {
	replicas := busServers(sts)
	want := replicas
	if recorded := agent.Status.BusReplicas; recorded == 1 || recorded == 3 {
		want = recorded
	}
	return sts.Status.ObservedGeneration >= sts.Generation &&
		replicas == want &&
		sts.Status.Replicas == replicas &&
		sts.Status.ReadyReplicas == replicas &&
		sts.Status.UpdatedReplicas == replicas &&
		sts.Status.CurrentRevision == sts.Status.UpdateRevision
}

// a2aBusStreamNotAllCurrent is the first stream, by name, whose replicas
// aren't all current by its own leader's report, or whose leader can't be
// told, or that has a member not among servers. "" when every stream's are.
func a2aBusStreamNotAllCurrent(servers map[string]bool, byServer map[string]map[string]a2aBusStreamCluster) string {
	names := map[string]bool{}
	for _, streams := range byServer {
		for name := range streams {
			names[name] = true
		}
	}
	sorted := make([]string, 0, len(names))
	for name := range names {
		sorted = append(sorted, name)
	}
	sort.Strings(sorted)
	for _, name := range sorted {
		leader := ""
		for server, streams := range byServer {
			if c, ok := streams[name]; ok && c.Leader == server {
				if leader != "" {
					return a2aBusStreamDisplayName(name)
				}
				leader = server
			}
		}
		if leader == "" {
			return a2aBusStreamDisplayName(name)
		}
		for _, m := range byServer[leader][name].Members {
			if !servers[m.Name] || !m.Current {
				return a2aBusStreamDisplayName(name)
			}
		}
	}
	return ""
}

// a2aBusStreamDisplayName drops the account from "account/stream".
func a2aBusStreamDisplayName(key string) string {
	if _, stream, ok := strings.Cut(key, "/"); ok {
		return stream
	}
	return key
}
