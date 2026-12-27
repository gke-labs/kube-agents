package lib

import (
	"encoding/json"
	"strings"
	"testing"
)

const triageTestCluster = "project/p1/location/us-central1/cluster/web-1"

func triageTestRow() TriageRequest {
	return TriageRequest{
		Cluster:   triageTestCluster,
		Namespace: "shop",
		Kind:      "Deployment",
		Name:      "checkout",
		Reason:    "generation-lag",
		Since:     "2026-12-22T08:00:00Z",
		Episode:   triageTestCluster + "/shop/deploy-checkout",
	}
}

func TestTriageRequestsRoundTrip(t *testing.T) {
	in := TriageRequests{V: TriageRequestsVersion, Requests: []TriageRequest{triageTestRow()}, DroppedRows: 2}
	p, err := TriageRequestsPart(in)
	if err != nil {
		t.Fatal(err)
	}
	got, ok, err := TriageRequestsOf([]Part{{Kind: "text", Text: "done"}, p})
	if err != nil || !ok {
		t.Fatalf("read back: ok %v, err %v", ok, err)
	}
	if len(got.Requests) != 1 || got.Requests[0] != in.Requests[0] || got.DroppedRows != 2 {
		t.Fatalf("read back %+v, want %+v", got, in)
	}
}

func TestTriageRequestsOfWithNoPart(t *testing.T) {
	if _, ok, err := TriageRequestsOf([]Part{{Kind: "text", Text: "done"}}); ok || err != nil {
		t.Fatalf("ok %v, err %v; want no part and no error", ok, err)
	}
}

func TestTriageRequestsOfRefusesThePartAsAWhole(t *testing.T) {
	good, _ := TriageRequestsPart(TriageRequests{V: 1, Requests: []TriageRequest{triageTestRow()}})
	raw := func(v any) Part {
		b, _ := json.Marshal(map[string]any{triageRequestsKey: v})
		return Part{Kind: "data", Data: b}
	}
	many := make([]TriageRequest, TriageRequestsMax+1)
	for i := range many {
		many[i] = triageTestRow()
	}
	big := triageTestRow()
	big.Name = strings.Repeat("a", 200)
	bigs := make([]TriageRequest, 0, TriageRequestsMax)
	for range TriageRequestsMax {
		bigs = append(bigs, big)
	}
	for name, parts := range map[string][]Part{
		"a second part":                  {good, good},
		"not decodable":                  {{Kind: "data", Data: []byte(`{"triageRequests": 7}`)}},
		"another version":                {raw(map[string]any{"v": 2, "requests": []TriageRequest{}})},
		"no requests list":               {raw(map[string]any{"v": 1})},
		"too many rows":                  {raw(map[string]any{"v": 1, "requests": many})},
		"negative dropped":               {raw(map[string]any{"v": 1, "requests": []TriageRequest{}, "droppedRows": -1})},
		"over the byte cap":              {raw(map[string]any{"v": 1, "requests": bigs, "pad": strings.Repeat("x", TriageRequestsMaxBytes)})},
		"over the byte cap, key escaped": {{Kind: "data", Data: []byte(`{"\u0074riageRequests": {"v": 1, "requests": [], "pad": "` + strings.Repeat("x", TriageRequestsMaxBytes) + `"}}`)}},
	} {
		t.Run(name, func(t *testing.T) {
			if _, ok, err := TriageRequestsOf(parts); !ok || err == nil {
				t.Fatalf("ok %v, err %v; want the part found and refused", ok, err)
			}
		})
	}
}

func TestTriageRequestRefusalReadsEachRowBound(t *testing.T) {
	if why := TriageRequestRefusal(triageTestRow()); why != "" {
		t.Fatalf("a good row is refused: %s", why)
	}
	for name, edit := range map[string]func(*TriageRequest){
		"empty cluster":          func(r *TriageRequest) { r.Cluster = "" },
		"cluster with a blank":   func(r *TriageRequest) { r.Cluster = "project/p1 x" },
		"cluster with a newline": func(r *TriageRequest) { r.Cluster = "a\nb" },
		"long cluster":           func(r *TriageRequest) { r.Cluster = strings.Repeat("c", 257) },
		"bad namespace":          func(r *TriageRequest) { r.Namespace = "Shop_1" },
		"long namespace":         func(r *TriageRequest) { r.Namespace = strings.Repeat("n", 64) },
		"bad kind":               func(r *TriageRequest) { r.Kind = "Deploy ment" },
		"long kind":              func(r *TriageRequest) { r.Kind = strings.Repeat("K", 64) },
		"bad name":               func(r *TriageRequest) { r.Name = "Checkout" },
		"long name":              func(r *TriageRequest) { r.Name = strings.Repeat("a", 254) },
		"unknown reason":         func(r *TriageRequest) { r.Reason = "something-else" },
		"since not UTC":          func(r *TriageRequest) { r.Since = "2026-12-22T08:00:00+01:00" },
		"since not RFC3339":      func(r *TriageRequest) { r.Since = "yesterday" },
		"episode of another ns":  func(r *TriageRequest) { r.Episode = triageTestCluster + "/other/x" },
		"episode with no slash":  func(r *TriageRequest) { r.Episode = triageTestCluster + "/shop" },
		"long episode": func(r *TriageRequest) {
			r.Episode = triageTestCluster + "/shop/" + strings.Repeat("e", triageEpisodeTokenMax+1)
		},
		"empty episode key":      func(r *TriageRequest) { r.Episode = triageTestCluster + "/shop/" },
		"episode key with blank": func(r *TriageRequest) { r.Episode = triageTestCluster + "/shop/a b" },
		"episode key with tick":  func(r *TriageRequest) { r.Episode = triageTestCluster + "/shop/a`b" },
		"episode key with lf":    func(r *TriageRequest) { r.Episode = triageTestCluster + "/shop/a\nb" },
		"episode key non-ascii":  func(r *TriageRequest) { r.Episode = triageTestCluster + "/shop/a\u00e9" },
	} {
		t.Run(name, func(t *testing.T) {
			r := triageTestRow()
			edit(&r)
			if TriageRequestRefusal(r) == "" {
				t.Fatalf("row %+v passes", r)
			}
		})
	}
}

func TestTriageRequestsPartRefusesABadRowWhereTheReaderDropsItAlone(t *testing.T) {
	bad := triageTestRow()
	bad.Reason = "something-else"
	if _, err := TriageRequestsPart(TriageRequests{V: 1, Requests: []TriageRequest{triageTestRow(), bad}}); err == nil {
		t.Fatal("the writer took a bad row")
	}
	b, _ := json.Marshal(map[string]any{triageRequestsKey: TriageRequests{V: 1, Requests: []TriageRequest{triageTestRow(), bad}}})
	got, ok, err := TriageRequestsOf([]Part{{Kind: "data", Data: b}})
	if !ok || err != nil || len(got.Requests) != 2 {
		t.Fatalf("ok %v, err %v, %d rows: the reader must keep the part and leave the row to TriageRequestRefusal", ok, err, len(got.Requests))
	}
	if TriageRequestRefusal(got.Requests[1]) == "" {
		t.Fatal("the bad row passes its bound")
	}
}

func TestTriageReasonsAreTheStallWatchsHeuristics(t *testing.T) {
	want := []string{"generation-lag", "stale-condition", "repeating-warnings", "dangling-reference"}
	if strings.Join(TriageReasons, ",") != strings.Join(want, ",") {
		t.Fatalf("TriageReasons = %v, want %v", TriageReasons, want)
	}
}

// The episode bound fits the longest cluster and namespace: a row with every
// field at its bound is admitted, one byte more of token is refused for its
// length, and a wrong prefix is refused for its prefix, each with its own
// reason.
func TestTriageEpisodeBoundFitsTheLongestClusterAndNamespace(t *testing.T) {
	if triageEpisodeMaxBytes < triageClusterMaxBytes+1+triageNamespaceMax+1+1 {
		t.Fatalf("episode bound %d leaves no token after the longest prefix", triageEpisodeMaxBytes)
	}
	// Every key the old fixed 256-byte bound admitted is still admitted: its
	// shortest prefix (one-byte cluster and namespace) left 252 bytes of token.
	if triageEpisodeTokenMax < 256-len("c/n/") {
		t.Fatalf("token bound %d refuses a key the old bound admitted", triageEpisodeTokenMax)
	}
	r := triageTestRow()
	r.Cluster = "project/" + strings.Repeat("p", triageClusterMaxBytes-len("project/"))
	r.Namespace = strings.Repeat("n", triageNamespaceMax)
	prefix := r.Cluster + "/" + r.Namespace + "/"
	r.Episode = prefix + strings.Repeat("e", triageEpisodeTokenMax)
	if len(r.Episode) != triageEpisodeMaxBytes {
		t.Fatalf("the longest key is %d bytes, the bound %d", len(r.Episode), triageEpisodeMaxBytes)
	}
	if why := TriageRequestRefusal(r); why != "" {
		t.Fatalf("a row at every bound is refused: %s", why)
	}
	r.Episode = prefix + strings.Repeat("e", triageEpisodeTokenMax+1)
	if why := TriageRequestRefusal(r); why != "episode key is longer than its bound" {
		t.Fatalf("a token one byte over: %q", why)
	}
	for _, token := range []string{strings.Repeat("e", 8), strings.Repeat("e", triageEpisodeTokenMax+64)} {
		r.Episode = r.Cluster + "/other/" + token
		if why := TriageRequestRefusal(r); why != "episode does not start with its cluster and namespace" {
			t.Fatalf("a wrong prefix with a %d-byte token: %q", len(token), why)
		}
	}
}
