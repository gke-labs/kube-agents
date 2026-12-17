package lib

import (
	"encoding/json"
	"errors"
	"fmt"
)

// ScopeClustersSweep is the list of clusters a script-run parent sweeps over
// several delegation rounds: the clusters the parent's scope accepts, by the
// same checks and in the same (project, location, cluster) order as the
// scopeClusters page, of which the page is the first entries. Only a script
// run gets it; a reader that predates it passes over the part, so that run
// gets the page and one round.
//
// Count is every cluster accepted (a lower bound when Unknown, and then
// NotListed is at least Count less the window). Clusters is a
// window of them starting at Offset in that order, wrapping, so a run lists at
// most ScopeClustersSweepMaxNames. The window moves from run to run (the
// gateway picks Offset), so every cluster is listed within a bounded number of
// runs. NotListed is how many accepted clusters this window leaves out, and
// Truncated says whether it leaves any out: the parent reports those as not
// checked rather than dropping them silently.
type ScopeClustersSweep struct {
	Count     int            `json:"count"`
	Offset    int            `json:"offset"`
	Clusters  []ScopeCluster `json:"clusters"`
	Truncated bool           `json:"truncated"`
	NotListed int            `json:"notListed"`
	Unknown   bool           `json:"unknown,omitempty"`
}

const (
	// ScopeClustersSweepMaxNames bounds a sweep window: DelegateRoundsCeiling
	// rounds of the widest fan-out (DelegateBatchMax) is the most children a
	// run delegates, and the window is wider so the parent's rotation can
	// choose among more clusters than one run checks
	// (TestTheSweepWindowCoversAFullRunAtTheWidestFanOut).
	ScopeClustersSweepMaxNames = 1024
	// ScopeClustersSweepMaxBytes bounds the encoded part. A target's fields
	// are DNS-1123 labels of at most 63 characters, so the longest target
	// encodes to 231 bytes with its separating comma and a full window to
	// 236,544; this cap fits a full window of the longest targets, keeping
	// the window a constant width (TestAFullWindowOfTheLongestTargetsFitsTheByteCap),
	// and leaves the message far under the bus's 1 MiB per-message ceiling.
	ScopeClustersSweepMaxBytes = 256 * 1024
	// ScopeClustersSweepCountMax bounds a sweep's Count: far past any install,
	// and small enough that offset arithmetic on it can't overflow.
	ScopeClustersSweepCountMax = 1 << 20
	// DelegateLeftOutNamesMax bounds the clusters a delegateTargets part
	// names as left out; the count covers the rest.
	DelegateLeftOutNamesMax = 32
)

const scopeClustersSweepKey = "scopeClustersSweep"

// DelegateLeftOut is the clusters a script run's sweep won't reach this run:
// past the rounds it is allowed, or not listed in its window. The parent
// reports them as not checked. Count is all of them; Clusters names up to
// DelegateLeftOutNamesMax.
type DelegateLeftOut struct {
	Count    int            `json:"count"`
	Clusters []ScopeCluster `json:"clusters,omitempty"`
}

func validateDelegateLeftOut(l DelegateLeftOut) error {
	if l.Count < len(l.Clusters) {
		return fmt.Errorf("delegate targets: left out count %d is under the %d named", l.Count, len(l.Clusters))
	}
	if len(l.Clusters) > DelegateLeftOutNamesMax {
		return fmt.Errorf("delegate targets: %d left-out clusters named, at most %d", len(l.Clusters), DelegateLeftOutNamesMax)
	}
	seen := make(map[ScopeCluster]bool, len(l.Clusters))
	for _, c := range l.Clusters {
		if !validClusterTarget(c) {
			return fmt.Errorf("delegate targets: left out %q/%q/%q is not a cluster target", c.Project, c.Location, c.Cluster)
		}
		if seen[c] {
			return fmt.Errorf("delegate targets: left out %q/%q/%q is named twice", c.Project, c.Location, c.Cluster)
		}
		seen[c] = true
	}
	return nil
}

func validClusterTarget(c ScopeCluster) bool {
	return validDNS1123Label(c.Project) && validDNS1123Label(c.Location) && validDNS1123Label(c.Cluster)
}

func validateScopeClustersSweep(s ScopeClustersSweep) error {
	if len(s.Clusters) > ScopeClustersSweepMaxNames {
		return fmt.Errorf("scope clusters sweep: a window of %d, at most %d", len(s.Clusters), ScopeClustersSweepMaxNames)
	}
	if s.Count > ScopeClustersSweepCountMax {
		return fmt.Errorf("scope clusters sweep: count %d, at most %d", s.Count, ScopeClustersSweepCountMax)
	}
	if s.Count < len(s.Clusters) {
		return fmt.Errorf("scope clusters sweep: count %d is under the window's %d", s.Count, len(s.Clusters))
	}
	if s.Offset < 0 || (s.Count > 0 && s.Offset >= s.Count) || (s.Count == 0 && s.Offset != 0) {
		return fmt.Errorf("scope clusters sweep: offset %d outside a count of %d", s.Offset, s.Count)
	}
	if s.NotListed < 0 {
		return fmt.Errorf("scope clusters sweep: not listed %d", s.NotListed)
	}
	if s.Unknown {
		// The count is only a lower bound, so the window can't be shown to
		// be complete, and NotListed is at least what is known to be left
		// out: never fewer, so a reader never reports less than that.
		if !s.Truncated {
			return errors.New("scope clusters sweep: an unknown count is always truncated")
		}
		if s.NotListed < s.Count-len(s.Clusters) {
			return fmt.Errorf("scope clusters sweep: not listed %d, under the %d an unknown count of %d already leaves out", s.NotListed, s.Count-len(s.Clusters), s.Count)
		}
	} else {
		if s.NotListed != s.Count-len(s.Clusters) {
			return fmt.Errorf("scope clusters sweep: not listed %d, but count %d less the window's %d is %d", s.NotListed, s.Count, len(s.Clusters), s.Count-len(s.Clusters))
		}
		if s.Truncated != (s.NotListed > 0) {
			return fmt.Errorf("scope clusters sweep: truncated is %t with %d not listed", s.Truncated, s.NotListed)
		}
	}
	seen := make(map[ScopeCluster]bool, len(s.Clusters))
	for _, c := range s.Clusters {
		if !validClusterTarget(c) {
			return fmt.Errorf("scope clusters sweep: %q/%q/%q is not a cluster target", c.Project, c.Location, c.Cluster)
		}
		if seen[c] {
			return fmt.Errorf("scope clusters sweep: %q/%q/%q is listed twice", c.Project, c.Location, c.Cluster)
		}
		seen[c] = true
	}
	return nil
}

// ScopeClustersSweepPart is s as a data part, refused when s breaks the
// bounds.
func ScopeClustersSweepPart(s ScopeClustersSweep) (Part, error) {
	if s.Clusters == nil {
		s.Clusters = []ScopeCluster{}
	}
	if err := validateScopeClustersSweep(s); err != nil {
		return Part{}, err
	}
	data, err := json.Marshal(map[string]ScopeClustersSweep{scopeClustersSweepKey: s})
	if err != nil {
		return Part{}, err
	}
	if len(data) > ScopeClustersSweepMaxBytes {
		return Part{}, fmt.Errorf("scope clusters sweep: encoded past %d bytes", ScopeClustersSweepMaxBytes)
	}
	return Part{Kind: "data", Data: data}, nil
}

// ScopeClustersSweepOf finds the scopeClustersSweep part among parts. A part
// that breaks the bounds, or a second one, is an error, and the reader shows
// no sweep: the run falls back to the scopeClusters page.
func ScopeClustersSweepOf(parts []Part) (ScopeClustersSweep, bool, error) {
	var found *ScopeClustersSweep
	for _, p := range parts {
		raw, ok := wrappedData(p, scopeClustersSweepKey)
		if !ok {
			continue
		}
		if found != nil {
			return ScopeClustersSweep{}, true, errors.New("scope clusters sweep: more than one scopeClustersSweep part")
		}
		if len(raw) > ScopeClustersSweepMaxBytes {
			return ScopeClustersSweep{}, true, fmt.Errorf("scope clusters sweep: encoded past %d bytes", ScopeClustersSweepMaxBytes)
		}
		var s ScopeClustersSweep
		if err := json.Unmarshal(raw, &s); err != nil {
			return ScopeClustersSweep{}, true, fmt.Errorf("scope clusters sweep: %w", err)
		}
		if s.Clusters == nil {
			return ScopeClustersSweep{}, true, errors.New("scope clusters sweep: the part carries no clusters list")
		}
		if err := validateScopeClustersSweep(s); err != nil {
			return ScopeClustersSweep{}, true, err
		}
		found = &s
	}
	if found == nil {
		return ScopeClustersSweep{}, false, nil
	}
	return *found, true, nil
}
