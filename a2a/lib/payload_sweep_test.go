package lib

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func sweepCluster(i int) ScopeCluster {
	return ScopeCluster{Project: fmt.Sprintf("p%d", i), Location: "us-central1", Cluster: fmt.Sprintf("c%d", i)}
}

func sweepOf(n, count int) ScopeClustersSweep {
	s := ScopeClustersSweep{Count: count, Clusters: make([]ScopeCluster, n)}
	for i := range n {
		s.Clusters[i] = sweepCluster(i)
	}
	s.NotListed = count - n
	s.Truncated = s.NotListed > 0
	return s
}

func TestScopeClustersSweepRoundTrip(t *testing.T) {
	t.Parallel()
	in := sweepOf(12, 40)
	in.Offset = 24
	p, err := ScopeClustersSweepPart(in)
	if err != nil {
		t.Fatal(err)
	}
	got, ok, err := ScopeClustersSweepOf([]Part{p})
	if err != nil || !ok {
		t.Fatalf("ScopeClustersSweepOf = %v, %v", ok, err)
	}
	if got.Count != 40 || got.Offset != 24 || len(got.Clusters) != 12 || got.NotListed != 28 || !got.Truncated {
		t.Fatalf("round trip = %+v", got)
	}
}

func TestScopeClustersSweepBounds(t *testing.T) {
	t.Parallel()
	long := strings.Repeat("a", 64)
	cases := []struct {
		name string
		mut  func(*ScopeClustersSweep)
	}{
		{"over the name cap", func(s *ScopeClustersSweep) {
			*s = sweepOf(ScopeClustersSweepMaxNames+1, ScopeClustersSweepMaxNames+1)
		}},
		{"a duplicate cluster", func(s *ScopeClustersSweep) { s.Clusters[3] = s.Clusters[1] }},
		{"a label past DNS-1123", func(s *ScopeClustersSweep) { s.Clusters[0].Cluster = long }},
		{"not listed that doesn't add up", func(s *ScopeClustersSweep) { s.NotListed = 1 }},
		{"truncated without anything unlisted", func(s *ScopeClustersSweep) { s.NotListed, s.Truncated, s.Count = 0, true, len(s.Clusters) }},
		{"unlisted but not flagged truncated", func(s *ScopeClustersSweep) { s.Truncated = false }},
		{"an offset past the count", func(s *ScopeClustersSweep) { s.Offset = s.Count }},
		{"a negative offset", func(s *ScopeClustersSweep) { s.Offset = -1 }},
		{"a count under the window", func(s *ScopeClustersSweep) { s.Count, s.NotListed, s.Truncated = 2, 0, false }},
		{"an offset on a zero count", func(s *ScopeClustersSweep) { *s = ScopeClustersSweep{Clusters: []ScopeCluster{}, Offset: 1} }},
		{"a negative not listed", func(s *ScopeClustersSweep) { s.Unknown, s.NotListed = true, -1 }},
		{"an unknown count not flagged truncated", func(s *ScopeClustersSweep) { s.Unknown, s.Truncated, s.NotListed = true, false, 20 }},
		{"an unknown count reporting fewer left out than it knows", func(s *ScopeClustersSweep) { s.Unknown, s.NotListed = true, 0 }},
		{"a count past the ceiling", func(s *ScopeClustersSweep) {
			s.Count, s.NotListed = ScopeClustersSweepCountMax+1, ScopeClustersSweepCountMax+1-len(s.Clusters)
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := sweepOf(10, 30)
			tc.mut(&s)
			if _, err := ScopeClustersSweepPart(s); err == nil {
				t.Fatalf("ScopeClustersSweepPart(%s) accepted", tc.name)
			}
		})
	}
	// An unknown count is a lower bound: NotListed is at least what it
	// knows is left out, and the part is flagged truncated.
	u := sweepOf(10, 30)
	u.Unknown, u.Truncated, u.NotListed = true, true, 25
	if _, err := ScopeClustersSweepPart(u); err != nil {
		t.Fatalf("an unknown count: %v", err)
	}
}

// The byte cap is sized so a full window of the longest targets the wire
// admits always fits, keeping the rotating window a constant width. A field
// is a DNS-1123 label of at most 63 characters, so the longest target
// encodes to 231 bytes with its separating comma, and 1,024 of them to
// 236,544, under ScopeClustersSweepMaxBytes. A change to the target's fields
// or to the label limit fails this test.
func TestAFullWindowOfTheLongestTargetsFitsTheByteCap(t *testing.T) {
	t.Parallel()
	label := strings.Repeat("a", 63)
	if !validDNS1123Label(label) || validDNS1123Label(label+"a") {
		t.Fatalf("the DNS-1123 label limit isn't 63")
	}
	raw, err := json.Marshal(ScopeCluster{Project: label, Location: label, Cluster: label})
	if err != nil {
		t.Fatal(err)
	}
	if got := len(raw) + 1; got != 231 {
		t.Fatalf("the longest target encodes to %d bytes with its comma, want 231", got)
	}
	s := ScopeClustersSweep{Count: ScopeClustersSweepMaxNames, Clusters: make([]ScopeCluster, ScopeClustersSweepMaxNames)}
	for i := range s.Clusters {
		n := fmt.Sprintf("%d", i)
		s.Clusters[i] = ScopeCluster{Project: label[:63-len(n)] + n, Location: label, Cluster: label}
	}
	p, err := ScopeClustersSweepPart(s)
	if err != nil {
		t.Fatalf("a full window of the longest targets: %v", err)
	}
	if len(p.Data) > ScopeClustersSweepMaxBytes {
		t.Fatalf("a full window encodes to %d bytes, over the %d cap", len(p.Data), ScopeClustersSweepMaxBytes)
	}
}

// A reader that only knows scopeClusters and delegateTargets passes over a
// sweep part, as a worker from before it does.
func TestTheOlderPartReadersSkipASweepPart(t *testing.T) {
	t.Parallel()
	sp, err := ScopeClustersSweepPart(sweepOf(5, 5))
	if err != nil {
		t.Fatal(err)
	}
	if _, ok, err := ScopeClustersOf([]Part{sp}); ok || err != nil {
		t.Fatalf("ScopeClustersOf read a sweep part: %v, %v", ok, err)
	}
	if _, ok, err := DelegateTargetsOf([]Part{sp}); ok || err != nil {
		t.Fatalf("DelegateTargetsOf read a sweep part: %v, %v", ok, err)
	}
}

func TestASecondSweepPartIsRefused(t *testing.T) {
	t.Parallel()
	sp, err := ScopeClustersSweepPart(sweepOf(5, 5))
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := ScopeClustersSweepOf([]Part{sp, sp}); err == nil {
		t.Fatal("two sweep parts were accepted")
	}
}

func TestDelegateTargetsCarryTheLeftOutClusters(t *testing.T) {
	t.Parallel()
	in := DelegateTargets{Targets: []DelegateTarget{}, LeftOut: &DelegateLeftOut{Count: 50, Clusters: []ScopeCluster{sweepCluster(1), sweepCluster(2)}}}
	if err := validateDelegateTargets(in); err != nil {
		t.Fatalf("left out: %v", err)
	}
	for _, bad := range []DelegateLeftOut{
		{Count: 1, Clusters: []ScopeCluster{sweepCluster(1), sweepCluster(2)}},
		{Count: 2, Clusters: []ScopeCluster{sweepCluster(1), {Project: "Bad_Name", Location: "x", Cluster: "y"}}},
		{Count: -1},
		{Count: DelegateLeftOutNamesMax + 1, Clusters: sweepOf(DelegateLeftOutNamesMax+1, DelegateLeftOutNamesMax+1).Clusters},
	} {
		in.LeftOut = &bad
		if err := validateDelegateTargets(in); err == nil {
			t.Fatalf("left out %+v accepted", bad)
		}
	}
}

// A nil clusters list is written as an empty one, and a part read back
// without a clusters list is refused.
func TestASweepsClustersListIsAlwaysPresent(t *testing.T) {
	t.Parallel()
	p, err := ScopeClustersSweepPart(ScopeClustersSweep{})
	if err != nil {
		t.Fatal(err)
	}
	if got, ok, err := ScopeClustersSweepOf([]Part{p}); err != nil || !ok || got.Clusters == nil {
		t.Fatalf("an empty sweep read back as %+v, %v, %v", got, ok, err)
	}
	bare := Part{Kind: "data", Data: json.RawMessage(`{"scopeClustersSweep":{"count":0,"offset":0,"truncated":false,"notListed":0}}`)}
	if _, _, err := ScopeClustersSweepOf([]Part{bare}); err == nil {
		t.Fatal("a sweep with no clusters list was accepted")
	}
}

// A part read back over the byte cap is refused before it is decoded.
func TestASweepReadOverTheByteCapIsRefused(t *testing.T) {
	t.Parallel()
	big := Part{Kind: "data", Data: json.RawMessage(`{"scopeClustersSweep":{"clusters":[],"pad":"` + strings.Repeat("x", ScopeClustersSweepMaxBytes) + `"}}`)}
	if _, _, err := ScopeClustersSweepOf([]Part{big}); err == nil {
		t.Fatal("a sweep over the byte cap was accepted")
	}
}

// leftOut survives a round trip through the delegateTargets part, and a
// cluster named twice is refused.
func TestLeftOutRoundTripsAndRefusesADuplicate(t *testing.T) {
	t.Parallel()
	in := DelegateTargets{Targets: []DelegateTarget{}, LeftOut: &DelegateLeftOut{Count: 9, Clusters: []ScopeCluster{sweepCluster(1)}}}
	p, err := DelegateTargetsPart(in)
	if err != nil {
		t.Fatal(err)
	}
	got, ok, err := DelegateTargetsOf([]Part{p})
	if err != nil || !ok || got.LeftOut == nil || got.LeftOut.Count != 9 || len(got.LeftOut.Clusters) != 1 {
		t.Fatalf("leftOut read back as %+v (%v, %v)", got.LeftOut, ok, err)
	}
	in.LeftOut = &DelegateLeftOut{Count: 2, Clusters: []ScopeCluster{sweepCluster(1), sweepCluster(1)}}
	if err := validateDelegateTargets(in); err == nil {
		t.Fatal("a left-out cluster named twice was accepted")
	}
}

// A window holds at least every cluster one run can delegate to at the
// widest fan-out the wire allows, whatever that width is.
func TestTheSweepWindowCoversAFullRunAtTheWidestFanOut(t *testing.T) {
	t.Parallel()
	if run := DelegateBatchMax * DelegateRoundsCeiling; ScopeClustersSweepMaxNames < run {
		t.Fatalf("a sweep window holds %d clusters, under the %d one run delegates to (%d rounds of %d)",
			ScopeClustersSweepMaxNames, run, DelegateRoundsCeiling, DelegateBatchMax)
	}
}

// A leftOut of count 0 is a valid part: under an unknown sweep count the
// gateway sends the lower bound, which can be 0, rather than no leftOut.
func TestALeftOutOfCountZeroRoundTrips(t *testing.T) {
	t.Parallel()
	in := DelegateTargets{Targets: []DelegateTarget{}, LeftOut: &DelegateLeftOut{Count: 0}}
	p, err := DelegateTargetsPart(in)
	if err != nil {
		t.Fatalf("left out of count 0: %v", err)
	}
	got, ok, err := DelegateTargetsOf([]Part{p})
	if err != nil || !ok || got.LeftOut == nil || got.LeftOut.Count != 0 {
		t.Fatalf("read back = %+v (%t, %v), want a leftOut of count 0", got.LeftOut, ok, err)
	}
}
