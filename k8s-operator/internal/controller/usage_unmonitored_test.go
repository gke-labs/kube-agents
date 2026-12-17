package controller

import (
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"k8s.io/utils/ptr"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// setWatcherRefs gives addr's watcher reading the named series, up or not, with
// the gauges they make, as the scrape would read them.
func (s *stubUsageSource) setWatcherRefs(addr string, refs ...usageClusterRef) {
	s.mu.Lock()
	defer s.mu.Unlock()
	reading := s.readings[addr]
	g := &usageClusterGauges{Registered: int64(len(refs)), Refs: append([]usageClusterRef(nil), refs...)}
	for _, r := range refs {
		if r.Up {
			g.Monitored++
		}
	}
	reading.Clusters = g
	s.readings[addr] = reading
}

func unmonitoredNames(list []agentv1alpha1.UsageClusterRef) string {
	var out []string
	for _, r := range list {
		out = append(out, r.Project+"/"+r.Location+"/"+r.Cluster)
	}
	return strings.Join(out, " ")
}

// The list is the refs not up, sorted, bounded at MaxClustersUnmonitoredListed,
// with More counting the rest and any series whose labels the type can't hold,
// so the two add up to Registered minus Monitored.
func TestUsageUnmonitoredFields_SortedBoundedAndCounted(t *testing.T) {
	if list, more := usageUnmonitoredFields(nil); list != nil || more != nil {
		t.Fatalf("no reading: %v %v, want nil, nil", list, more)
	}
	g := &usageClusterGauges{Refs: []usageClusterRef{
		{Name: "z", Project: "proj-b1", Location: "us-east1"},
		{Name: "up", Project: "proj-a1", Location: "us-east1", Up: true},
		{Name: "a", Project: "proj-b1", Location: "us-east1"},
		{Name: "home"}, // the directly reached cluster: no project or location yet
		{Name: "Bad_Name", Project: "proj-a1"},
		{Name: strings.Repeat("a", 64), Project: "proj-a1"},                 // one past the length limit
		{Name: "ok", Project: "proj-a1", Location: strings.Repeat("l", 64)}, // likewise
		{Name: "", Project: "proj-a1"},                                      // no name at all
	}}
	list, more := usageUnmonitoredFields(g)
	if got := unmonitoredNames(list); got != "//home proj-b1/us-east1/a proj-b1/us-east1/z" {
		t.Fatalf("list %q", got)
	}
	if more == nil || *more != 4 {
		t.Fatalf("more %v, want 4: the series whose labels the type can't hold", more)
	}
	var many []usageClusterRef
	for i := 0; i < agentv1alpha1.MaxClustersUnmonitoredListed+7; i++ {
		many = append(many, usageClusterRef{Name: fmt.Sprintf("c%02d", i), Project: "proj-a1", Location: "l"})
	}
	list, more = usageUnmonitoredFields(&usageClusterGauges{Refs: many})
	if len(list) != agentv1alpha1.MaxClustersUnmonitoredListed || more == nil || *more != 7 || list[0].Cluster != "c00" {
		t.Fatalf("%d listed, more %v, first %q; want the bound, 7 more, sorted", len(list), more, list[0].Cluster)
	}
	list, more = usageUnmonitoredFields(&usageClusterGauges{Refs: []usageClusterRef{{Name: "a", Up: true}}})
	if list == nil || len(list) != 0 || more != nil {
		t.Fatalf("none down: %v %v, want an empty list and no count", list, more)
	}
}

// Across replicas the gauges and the list are one replica's reading as a pair:
// the most registered (ties to the most monitored). The largest of each gauge
// taken separately could mix replicas, and the list wouldn't add up.
func TestUsagePoller_TheUnmonitoredListAndGaugesComeFromOneReplica(t *testing.T) {
	created := usageClock(0).Add(-time.Hour)
	b := usageGatewayPod("agent-gateway-bbb", "gw-b", usageTestGatewayB, created)
	h := newUsageHarness(t, usageTestAgent(created), append(usageDefaultObjects(created), b)...)
	bAddr := usageTestGatewayB + ":9095"
	h.stub.set(gatewayAddr(), 100, ptr.To(1.0))
	// Replica A: four clusters, two down.
	h.stub.setWatcherRefs(gatewayAddr(),
		usageClusterRef{Name: "c1", Project: "proj-a1", Location: "l"},
		usageClusterRef{Name: "c2", Project: "proj-a1", Location: "l"},
		usageClusterRef{Name: "c3", Project: "proj-a1", Location: "l", Up: true},
		usageClusterRef{Name: "c4", Project: "proj-a1", Location: "l", Up: true})
	// Replica B, mid-startup: three clusters, all up. The separate maxima
	// would read 4/3, which no replica reported.
	h.stub.set(bAddr, 100, ptr.To(1.0))
	h.stub.setWatcherRefs(bAddr,
		usageClusterRef{Name: "c1", Project: "proj-a1", Location: "l", Up: true},
		usageClusterRef{Name: "c3", Project: "proj-a1", Location: "l", Up: true},
		usageClusterRef{Name: "c4", Project: "proj-a1", Location: "l", Up: true})
	h.stub.set(brokerAddr(), 0, nil)
	h.poll(5)
	status := h.status()
	if gaugeValue(status.ClustersRegistered) != 4 || gaugeValue(status.ClustersMonitored) != 2 {
		t.Fatalf("gauges %d/%d, want replica A's 4/2", gaugeValue(status.ClustersRegistered), gaugeValue(status.ClustersMonitored))
	}
	more := int64(0)
	if status.ClustersUnmonitoredMore != nil {
		more = *status.ClustersUnmonitoredMore
	}
	if got := unmonitoredNames(status.ClustersUnmonitored); got != "proj-a1/l/c1 proj-a1/l/c2" || int64(len(status.ClustersUnmonitored))+more != 4-2 {
		t.Fatalf("list %q, more %d; want replica A's two down, adding up to the gauges", got, more)
	}
}

// The list is stamped on every poll with a current reading, the stamp moving
// even when nothing else does, and cleared with the gauges when the operator
// has no current reading.
func TestUsagePoller_TheUnmonitoredListIsStampedEveryPollAndClearedWithNoReading(t *testing.T) {
	created := usageClock(0).Add(-time.Hour)
	h := newUsageHarness(t, usageTestAgent(created), usageDefaultObjects(created)...)
	h.stub.set(gatewayAddr(), 100, ptr.To(1.0))
	h.stub.setWatcherRefs(gatewayAddr(), usageClusterRef{Name: "c1", Project: "proj-a1", Location: "l"}, usageClusterRef{Name: "c2", Project: "proj-a1", Location: "l", Up: true})
	h.stub.set(brokerAddr(), 0, nil)
	h.poll(5)
	first := h.status().ClustersUnmonitoredObservedAt
	if first == nil || unmonitoredNames(h.status().ClustersUnmonitored) != "proj-a1/l/c1" {
		t.Fatalf("first poll: %+v", h.status())
	}
	patches := h.patches
	h.poll(10)
	second := h.status().ClustersUnmonitoredObservedAt
	if second == nil || !second.After(first.Time) || h.patches != patches+1 || !usageTestStampOnlyPatch(h.lastPatch) {
		t.Fatalf("an unchanged poll: stamp %v after %v, %d patch(es), last %s; want the stamp alone moved", second, first, h.patches-patches, h.lastPatch)
	}
	// Two polls without a reading clear it, as they clear the gauges.
	h.stub.fail(gatewayAddr(), usageScrapeKindRefused)
	h.poll(15)
	h.poll(20)
	if s := h.status(); s.ClustersUnmonitored != nil || s.ClustersUnmonitoredMore != nil || s.ClustersUnmonitoredObservedAt != nil || s.ClustersRegistered != nil {
		t.Fatalf("no current reading: %+v, want the list, More, stamp and gauges cleared", s)
	}
}

// A CRD from before these fields prunes them: the gauges still flow, the
// record names the list's fields, and the poller stops stamping every poll
// until the record's reprobe interval.
func TestUsagePoller_AnOlderCRDPrunesTheUnmonitoredListAlone(t *testing.T) {
	created := usageClock(0).Add(-time.Hour)
	agent := usageTestAgent(created)
	h := newUsageHarness(t, agent, usageDefaultObjects(created)...)
	h.pruningUnmonitored = true
	h.stub.set(gatewayAddr(), 100, ptr.To(1.0))
	h.stub.setWatcherRefs(gatewayAddr(), usageClusterRef{Name: "c1", Project: "proj-a1", Location: "l"}, usageClusterRef{Name: "c2", Project: "proj-a1", Location: "l", Up: true})
	h.stub.set(brokerAddr(), 0, nil)
	h.poll(5)
	s := h.status()
	if gaugeValue(s.ClustersRegistered) != 2 || gaugeValue(s.ClustersMonitored) != 1 || s.ClustersUnmonitoredObservedAt != nil || s.ClustersUnmonitored != nil {
		t.Fatalf("older CRD: %+v, want the gauges and no list", s)
	}
	if !h.p.newerFieldPruned(agent, usageNewerFieldUnmonitored) || h.p.newerFieldPruned(agent, usageNewerFieldGauges) {
		t.Fatal("the list's absence wasn't recorded against the list alone")
	}
	patches := h.patches
	h.poll(7) // inside the reprobe interval, nothing else moving
	if h.patches != patches {
		t.Fatalf("a poll under a CRD without the list still stamped: %d patch(es)", h.patches-patches)
	}
}

// The generated CRD and the operator agree on the list: its MaxItems is the
// named bound, and each ref field's pattern and length are the ones the poller
// checks before writing, so a label it writes is one the API server accepts.
func TestTheUnmonitoredListsCRDSchemaMatchesTheOperator(t *testing.T) {
	raw, err := os.ReadFile("../../config/crd/bases/kubeagents.x-k8s.io_platformagents.yaml")
	if err != nil {
		t.Fatal(err)
	}
	var crd map[string]any
	if err := yaml.Unmarshal(raw, &crd); err != nil {
		t.Fatal(err)
	}
	node := crd["spec"].(map[string]any)["versions"].([]any)[0]
	for _, key := range []string{"schema", "openAPIV3Schema", "properties", "status", "properties", "usage", "properties", "clustersUnmonitored"} {
		next, ok := node.(map[string]any)[key]
		if !ok {
			t.Fatalf("the CRD has no %q on the way to status.usage.clustersUnmonitored", key)
		}
		node = next
	}
	list := node.(map[string]any)
	if got := list["maxItems"]; fmt.Sprint(got) != fmt.Sprint(agentv1alpha1.MaxClustersUnmonitoredListed) {
		t.Fatalf("maxItems %v, want MaxClustersUnmonitoredListed %d", got, agentv1alpha1.MaxClustersUnmonitoredListed)
	}
	props := list["items"].(map[string]any)["properties"].(map[string]any)
	for field, want := range map[string]struct {
		pattern string
		max     int
	}{
		"project":  {usageRefProjectPattern.String(), 30},
		"location": {usageRefLocationPattern.String(), 63},
		"cluster":  {usageRefClusterPattern.String(), 63},
	} {
		p := props[field].(map[string]any)
		if p["pattern"] != want.pattern || fmt.Sprint(p["maxLength"]) != fmt.Sprint(want.max) {
			t.Fatalf("%s: CRD pattern %v maxLength %v, the poller checks %q and %d", field, p["pattern"], p["maxLength"], want.pattern, want.max)
		}
	}
}

// ScopeUndeclared counts a cluster once when two replicas disagree on whether
// it's up: the refs are deduped on the cluster, not its up state.
func TestTheScopeRefsCountAClusterOnceWhenReplicasDisagreeOnUp(t *testing.T) {
	scraped := []usageScrapedPod{
		{Name: "gw-a", Clusters: &usageClusterGauges{Registered: 1, Refs: []usageClusterRef{{Name: "c1", Project: "proj-a1", Location: "l"}}}},
		{Name: "gw-b", Clusters: &usageClusterGauges{Registered: 1, Monitored: 1, Refs: []usageClusterRef{{Name: "c1", Project: "proj-a1", Location: "l", Up: true}}}},
	}
	refs, known := usageClusterRefsForPoll(usageTestAgent(usageClock(0)), scraped, true, false)
	if !known || len(refs) != 1 || refs[0].Name != "c1" {
		t.Fatalf("refs %+v, want c1 once", refs)
	}
}

// A replica restarting publishes cluster_up 0 before its informers sync: at an
// equal registered count, the replica watching more wins. At a full tie the
// pod whose name sorts first wins, whatever the scrape order, so a list two
// replicas disagree on doesn't swap between polls.
func TestTheReplicaReadingBreaksTiesOnMonitoredThenPodName(t *testing.T) {
	agent := usageTestAgent(usageClock(0))
	restarting := usageScrapedPod{Name: "gw-a", Clusters: &usageClusterGauges{Registered: 4, Monitored: 2}}
	healthy := usageScrapedPod{Name: "gw-b", Clusters: &usageClusterGauges{Registered: 4, Monitored: 4}}
	for _, order := range [][]usageScrapedPod{{restarting, healthy}, {healthy, restarting}} {
		if got, _ := usageClusterGaugesForPoll(agent, order, false); got.Monitored != 4 {
			t.Fatalf("order %s first: monitored %d, want the healthy replica's 4", order[0].Name, got.Monitored)
		}
	}
	a := usageScrapedPod{Name: "gw-a", Clusters: &usageClusterGauges{Registered: 2, Monitored: 1, Refs: []usageClusterRef{{Name: "c1"}, {Name: "c2", Up: true}}}}
	b := usageScrapedPod{Name: "gw-b", Clusters: &usageClusterGauges{Registered: 2, Monitored: 1, Refs: []usageClusterRef{{Name: "c1", Up: true}, {Name: "c2"}}}}
	for _, order := range [][]usageScrapedPod{{a, b}, {b, a}} {
		got, _ := usageClusterGaugesForPoll(agent, order, false)
		if list, _ := usageUnmonitoredFields(got); len(list) != 1 || list[0].Cluster != "c1" {
			t.Fatalf("order %s first: list %+v, want gw-a's (c1) either way", order[0].Name, list)
		}
	}
}
