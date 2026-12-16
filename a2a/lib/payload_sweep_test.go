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
	// An unknown count is a lower bound: NotListed isn't checked against it,
	// and the part is flagged truncated.
	u := sweepOf(10, 10)
	u.Unknown, u.Truncated, u.NotListed = true, true, 0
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
	sp, err := ScopeClustersSweepPart(sweepOf(5, 5))
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := ScopeClustersSweepOf([]Part{sp, sp}); err == nil {
		t.Fatal("two sweep parts were accepted")
	}
}

func TestDelegateTargetsCarryTheLeftOutClusters(t *testing.T) {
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
