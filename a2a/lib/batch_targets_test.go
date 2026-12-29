package lib

import (
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
)

// batchTargets is n distinct member clusters, the first the one batchParams
// names.
func batchTargets(n int) []TaskTarget {
	out := make([]TaskTarget, n)
	for i := range out {
		out[i] = TaskTarget{Project: "proj-1", Location: "us-central1", Cluster: fmt.Sprintf("prod-%d", i+1)}
	}
	return out
}

var batchParams = map[string]string{"project": "proj-1", "location": "us-central1", "cluster": "prod-1"}

// The gateway's admission and the dispatcher's both read this bound; a
// change to it is a change to both, made on purpose.
func TestBatchTargetsMaxIsTwelve(t *testing.T) {
	t.Parallel()
	if BatchTargetsMax != 12 {
		t.Errorf("BatchTargetsMax = %d, want 12", BatchTargetsMax)
	}
}

// A batch's members round-trip in order under the key targets, with a start
// namespace only where one is set; a task with none writes no key at all, so
// its part is byte for byte what it was before the field.
func TestTaskParametersCarryABatchsTargetsInOrder(t *testing.T) {
	t.Parallel()
	targets := batchTargets(3)
	targets[1].StartNamespace = "kube-system"
	p, err := TaskParametersPart(TaskParameters{Parameters: batchParams, Targets: targets})
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(p.Data), `"targets":[{"project":"proj-1","location":"us-central1","cluster":"prod-1"}`) ||
		!strings.Contains(string(p.Data), `"startNamespace":"kube-system"`) {
		t.Errorf("part %s does not carry the targets under their keys", p.Data)
	}
	got, ok, err := TaskParametersOf([]Part{p})
	if err != nil || !ok || !slices.Equal(got.Targets, targets) {
		t.Fatalf("TaskParametersOf = %+v, %v, %v; want the targets back in order", got, ok, err)
	}

	for name, tp := range map[string]TaskParameters{
		"nil":   {Parameters: batchParams},
		"empty": {Parameters: batchParams, Targets: []TaskTarget{}},
	} {
		p, err := TaskParametersPart(tp)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if strings.Contains(string(p.Data), "targets") {
			t.Errorf("%s: part %s carries targets for no batch", name, p.Data)
		}
		got, _, err := TaskParametersOf([]Part{p})
		if err != nil || got.Targets != nil {
			t.Errorf("%s: read back %+v, %v; want no batch", name, got.Targets, err)
		}
	}
}

// Each bound on a batch's members refuses the part, on the way out and on
// the way in; a list present but empty is no writer's and is refused on
// the way in.
func TestTaskParametersRefuseABatchOutsideItsBounds(t *testing.T) {
	t.Parallel()
	edit := func(f func(ts []TaskTarget)) []TaskTarget { ts := batchTargets(2); f(ts); return ts }
	for name, tc := range map[string]struct {
		targets []TaskTarget
		want    string
	}{
		"too many":          {batchTargets(BatchTargetsMax + 1), "at most 12"},
		"a slash":           {edit(func(ts []TaskTarget) { ts[1].Cluster = "a/b" }), "the cluster is not one token"},
		"a dot step":        {edit(func(ts []TaskTarget) { ts[1].Location = ".." }), "the location is not one token"},
		"no project":        {edit(func(ts []TaskTarget) { ts[1].Project = "" }), "the project is not one token"},
		"too long":          {edit(func(ts []TaskTarget) { ts[0].Cluster = strings.Repeat("a", TaskParameterValueMaxLen+1) }), "the cluster is not one token"},
		"namespace upper":   {edit(func(ts []TaskTarget) { ts[0].StartNamespace = "Kube" }), "DNS-1123"},
		"namespace dash":    {edit(func(ts []TaskTarget) { ts[0].StartNamespace = "-a" }), "DNS-1123"},
		"namespace too big": {edit(func(ts []TaskTarget) { ts[0].StartNamespace = strings.Repeat("a", 64) }), "DNS-1123"},
		"a duplicate":       {edit(func(ts []TaskTarget) { ts[1] = ts[0]; ts[1].StartNamespace = "other" }), "named twice"},
	} {
		if _, err := TaskParametersPart(TaskParameters{Parameters: batchParams, Targets: tc.targets}); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: TaskParametersPart = %v, want an error saying %q", name, err, tc.want)
		}
		data, err := json.Marshal(map[string]TaskParameters{taskParametersKey: {Parameters: batchParams, Targets: tc.targets}})
		if err != nil {
			t.Fatal(err)
		}
		if _, ok, err := TaskParametersOf([]Part{{Kind: "data", Data: data}}); !ok || err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: TaskParametersOf = %v, %v; want an error saying %q", name, ok, err, tc.want)
		}
	}
	empty := []byte(`{"taskParameters":{"parameters":{"cluster":"prod-1"},"targets":[]}}`)
	if _, ok, err := TaskParametersOf([]Part{{Kind: "data", Data: empty}}); !ok || err == nil || !strings.Contains(err.Error(), "empty") {
		t.Errorf("a present but empty targets list: TaskParametersOf = %v, %v; want it refused", ok, err)
	}
	null := []byte(`{"taskParameters":{"parameters":{"cluster":"prod-1"},"targets":null}}`)
	if got, _, err := TaskParametersOf([]Part{{Kind: "data", Data: null}}); err != nil || got.Targets != nil {
		t.Errorf("a null targets list: TaskParametersOf = %+v, %v; want no batch", got.Targets, err)
	}
	if _, err := TaskParametersPart(TaskParameters{Parameters: batchParams, Targets: batchTargets(BatchTargetsMax)}); err != nil {
		t.Errorf("a batch of exactly BatchTargetsMax: %v", err)
	}
}

func batchProxyTokens(n int) []DispatchProxyToken {
	out := make([]DispatchProxyToken, n)
	for i, t := range batchTargets(n) {
		out[i] = DispatchProxyToken{Project: t.Project, Location: t.Location, Cluster: t.Cluster, Token: fmt.Sprintf("token-%d", i+1)}
	}
	return out
}

// A batch confirm's per-member proxy tokens survive the wire in order, and
// ride a confirm only, never beside ProxyToken, never past the bound, never
// with a field missing or a cluster twice.
func TestPerMemberProxyTokensRideOnABatchConfirmOnly(t *testing.T) {
	t.Parallel()
	confirm := DispatchMessage{Type: DispatchConfirm, TaskID: "t1", TaskCredential: "nats-token", ProxyTokens: batchProxyTokens(2)}
	raw, err := json.Marshal(confirm)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"proxyTokens":[{"project":"proj-1","location":"us-central1","cluster":"prod-1","token":"token-1"}`) || strings.Contains(string(raw), `"proxyToken":`) {
		t.Errorf("the batch confirm's wire form %s", raw)
	}
	var back DispatchMessage
	if err := json.Unmarshal(raw, &back); err != nil {
		t.Fatal(err)
	}
	if err := back.Validate(); err != nil || !slices.Equal(back.ProxyTokens, confirm.ProxyTokens) {
		t.Errorf("a batch confirm: Validate = %v, back %+v", err, back.ProxyTokens)
	}
	if bare, _ := json.Marshal(DispatchMessage{Type: DispatchConfirm, TaskID: "t1", ProxyToken: "p"}); strings.Contains(string(bare), "proxyTokens") {
		t.Errorf("a single-token confirm carries proxyTokens: %s", bare)
	}

	withTokens := func(m DispatchMessage, f func(ts []DispatchProxyToken) []DispatchProxyToken) DispatchMessage {
		m.ProxyTokens = f(batchProxyTokens(2))
		return m
	}
	same := func(ts []DispatchProxyToken) []DispatchProxyToken { return ts }
	for name, tc := range map[string]struct {
		m    DispatchMessage
		want string
	}{
		"on an offer":   {withTokens(validOffer(), same), "confirm only"},
		"on an abandon": {withTokens(DispatchMessage{Type: DispatchAbandon, TaskID: "t1", Reason: "stopped"}, same), "confirm only"},
		"beside a proxy token": {withTokens(DispatchMessage{Type: DispatchConfirm, TaskID: "t1", ProxyToken: "p"}, same),
			"not both"},
		"too many": {withTokens(confirm, func([]DispatchProxyToken) []DispatchProxyToken { return batchProxyTokens(BatchTargetsMax + 1) }),
			"at most 12"},
		"no token": {withTokens(confirm, func(ts []DispatchProxyToken) []DispatchProxyToken { ts[1].Token = ""; return ts }),
			"missing"},
		"no cluster": {withTokens(confirm, func(ts []DispatchProxyToken) []DispatchProxyToken { ts[0].Cluster = ""; return ts }),
			"missing"},
		"a duplicate": {withTokens(confirm, func(ts []DispatchProxyToken) []DispatchProxyToken { ts[1].Cluster = ts[0].Cluster; return ts }),
			"twice"},
	} {
		if err := tc.m.Validate(); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: Validate = %v, want an error saying %q", name, err, tc.want)
		}
	}
}
