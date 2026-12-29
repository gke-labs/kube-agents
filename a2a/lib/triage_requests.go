package lib

import (
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

// TriageRequests is what a scheduled script run asks the gateway to triage
// (#10779): one row per object it found, written by the script as data, read
// by the worker from the file it names, and attached to the run's terminal
// result as one triageRequests data part. The gateway, not the script,
// decides whether a triage run starts: it re-applies every bound here and
// holds each row to the run's own children and the install's scope.
type TriageRequests struct {
	// V is the part's version; only TriageRequestsVersion is read.
	V int `json:"v"`
	// Requests are the rows, at most TriageRequestsMax.
	Requests []TriageRequest `json:"requests"`
	// DroppedRows counts the rows the worker dropped, whole, past a bound.
	DroppedRows int `json:"droppedRows,omitempty"`
}

// TriageRequest is one object a script run asks to have triaged. Every field
// is data: the gateway quotes it into a fixed template, and never reads it as
// an instruction.
type TriageRequest struct {
	// Cluster is the scope path of the cluster, exactly as the child that read
	// it recorded its scope (TaskRef.Scope): bound by string equality, never
	// parsed.
	Cluster string `json:"cluster"`
	// Namespace, Kind and Name name the object.
	Namespace string `json:"namespace"`
	Kind      string `json:"kind"`
	Name      string `json:"name"`
	// Reason is one of TriageReasons.
	Reason string `json:"reason"`
	// Since is when the condition was first seen, RFC3339 in UTC.
	Since string `json:"since"`
	// Episode groups rows the gateway folds into one triage run. It starts
	// with the row's own cluster and namespace, then a slash, then a token of
	// letters, digits, dots, dashes and underscores, at most
	// triageEpisodeTokenMax bytes; so the whole key is at most
	// triageEpisodeMaxBytes, which fits the longest cluster and namespace.
	Episode string `json:"episode"`
}

// The part's bounds. TriageRequestsMax rows and TriageRequestsMaxBytes of
// encoded part; a worker drops whole rows past either and counts them, never
// cutting one. The field bounds are Kubernetes' own for a namespace, a kind
// and an object name.
const (
	TriageRequestsVersion  = 1
	TriageRequestsMax      = 50
	TriageRequestsMaxBytes = 32 * 1024
	triageClusterMaxBytes  = 256
	triageNamespaceMax     = 63
	triageKindMax          = 63
	triageNameMax          = 253
	triageEpisodeTokenMax  = 253
	triageEpisodeMaxBytes  = triageClusterMaxBytes + 1 + triageNamespaceMax + 1 + triageEpisodeTokenMax
)

const triageRequestsKey = "triageRequests"

// The trigger a gateway submits a script run's triage under: the source its
// own publish grant names (a2a.trigger.triage.submit), and the kind of the
// stall watch's runs, so the trigger's name is TriageTriggerSource + "/" +
// TriageKindStallWatch. The operator renders the same pair into the event
// kinds the gateway admits.
const (
	TriageTriggerSource  = "triage"
	TriageKindStallWatch = "stall-watch"
)

// TriageReasons are the reason tokens a row may carry, each the heuristic the
// stall watch applied (stall_report.py's heuristic, the same wire values). The
// set is closed: a new heuristic adds a token here, and the reader ships first.
var TriageReasons = []string{
	"generation-lag",
	"stale-condition",
	"repeating-warnings",
	"dangling-reference",
}

var (
	triageKindRE = regexp.MustCompile(`^[A-Za-z0-9]+$`)
	// An object name: a DNS-1123 subdomain's characters. Kubernetes names
	// are at most this permissive.
	triageNameRE = regexp.MustCompile(`^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$`)
	// An episode key's part after its cluster and namespace: a token of
	// letters, digits, dots, dashes and underscores, never text.
	triageEpisodeSuffixRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]*$`)
)

// TriageRequestsPart is t as a data part, refused when t breaks the bounds.
func TriageRequestsPart(t TriageRequests) (Part, error) {
	if t.Requests == nil {
		t.Requests = []TriageRequest{}
	}
	if err := validateTriageRequests(t); err != nil {
		return Part{}, err
	}
	data, err := json.Marshal(map[string]TriageRequests{triageRequestsKey: t})
	if err != nil {
		return Part{}, err
	}
	if len(data) > TriageRequestsMaxBytes {
		return Part{}, fmt.Errorf("triage requests: encoded past %d bytes", TriageRequestsMaxBytes)
	}
	return Part{Kind: "data", Data: data}, nil
}

// TriageRequestsOf reads the triageRequests part from parts: false when there
// is none, and an error when there is more than one, or the one there is
// breaks a bound of the part as a whole (its version, its size, its row
// count, its dropped count). A row that breaks a row bound doesn't fail the
// part: TriageRequestRefusal says which rows a reader drops.
func TriageRequestsOf(parts []Part) (TriageRequests, bool, error) {
	var found *TriageRequests
	for _, p := range parts {
		raw, ok := wrappedData(p, triageRequestsKey)
		if !ok {
			continue
		}
		if len(p.Data) > TriageRequestsMaxBytes {
			return TriageRequests{}, true, fmt.Errorf("triage requests: encoded past %d bytes", TriageRequestsMaxBytes)
		}
		if found != nil {
			return TriageRequests{}, true, errors.New("triage requests: more than one triageRequests part")
		}
		var t TriageRequests
		if err := json.Unmarshal(raw, &t); err != nil {
			return TriageRequests{}, true, fmt.Errorf("triage requests: %w", err)
		}
		if t.Requests == nil {
			return TriageRequests{}, true, errors.New("triage requests: the part carries no requests list")
		}
		if err := validateTriageRequestsWhole(t); err != nil {
			return TriageRequests{}, true, err
		}
		found = &t
	}
	if found == nil {
		return TriageRequests{}, false, nil
	}
	return *found, true, nil
}

// validateTriageRequestsWhole holds the part as a whole to its bounds.
func validateTriageRequestsWhole(t TriageRequests) error {
	if t.V != TriageRequestsVersion {
		return fmt.Errorf("triage requests: version %d, want %d", t.V, TriageRequestsVersion)
	}
	if len(t.Requests) > TriageRequestsMax {
		return fmt.Errorf("triage requests: %d rows, at most %d", len(t.Requests), TriageRequestsMax)
	}
	if t.DroppedRows < 0 {
		return fmt.Errorf("triage requests: dropped rows %d is negative", t.DroppedRows)
	}
	return nil
}

// validateTriageRequests holds the part and every row to their bounds: what a
// writer must meet, where a reader drops a bad row alone.
func validateTriageRequests(t TriageRequests) error {
	if err := validateTriageRequestsWhole(t); err != nil {
		return err
	}
	for i, r := range t.Requests {
		if why := TriageRequestRefusal(r); why != "" {
			return fmt.Errorf("triage requests: row %d: %s", i, why)
		}
	}
	return nil
}

// TriageRequestRefusal says why r breaks a row bound, and "" when it holds:
// its cluster, namespace, kind and name are within their bounds, its reason
// is one of TriageReasons, its since is RFC3339 UTC, and its episode starts
// with its own cluster and namespace.
func TriageRequestRefusal(r TriageRequest) string {
	switch {
	case r.Cluster == "" || len(r.Cluster) > triageClusterMaxBytes || !utf8.ValidString(r.Cluster) || strings.ContainsAny(r.Cluster, " \t\r\n`"):
		return "cluster is not a scope path"
	case !validDNS1123Label(r.Namespace) || len(r.Namespace) > triageNamespaceMax:
		return "namespace is not a namespace"
	case len(r.Kind) > triageKindMax || !triageKindRE.MatchString(r.Kind):
		return "kind is not a kind"
	case len(r.Name) > triageNameMax || !triageNameRE.MatchString(r.Name):
		return "name is not an object name"
	case !triageReasonKnown(r.Reason):
		return "reason is not a known reason"
	case !triageSinceUTC(r.Since):
		return "since is not an RFC3339 UTC time"
	case !strings.HasPrefix(r.Episode, r.Cluster+"/"+r.Namespace+"/"):
		return "episode does not start with its cluster and namespace"
	case len(r.Episode)-len(r.Cluster)-len(r.Namespace)-2 > triageEpisodeTokenMax:
		return "episode key is longer than its bound"
	case !triageEpisodeSuffixRE.MatchString(strings.TrimPrefix(r.Episode, r.Cluster+"/"+r.Namespace+"/")):
		return "episode key is not a token after its cluster and namespace"
	}
	return ""
}

func triageReasonKnown(s string) bool {
	for _, r := range TriageReasons {
		if s == r {
			return true
		}
	}
	return false
}

func triageSinceUTC(s string) bool {
	t, err := time.Parse(time.RFC3339, s)
	return err == nil && strings.HasSuffix(s, "Z") && t.Location() == time.UTC
}
