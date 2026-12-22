package lib

import (
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
)

// ScheduleSettings is a helper's install settings, carried from its built-in
// AgentSchedule row to the run's script and every script child of the run
// (#10787). The gateway attaches it as a data part,
// {"scheduleSettings": <this>}, always copied from the run's root row; the
// worker writes this object verbatim to a file named by
// EnvScheduleSettingsFile. Settings holds one section per helper, so the next
// helper adds a sibling without a version bump.
//
// A reader takes V == ScheduleSettingsVersion only. A missing file or section,
// or another version, means an older gateway, worker or operator: the reader
// fails the run visibly, never reading it as "nothing excluded", since the
// operator always renders a helper's section (empty when the install sets
// nothing).
type ScheduleSettings struct {
	V        int                      `json:"v"`
	Settings ScheduleSettingsSections `json:"settings"`
}

// ScheduleSettingsSections is the per-helper sections, each optional.
type ScheduleSettingsSections struct {
	StallWatch *StallWatchSettings `json:"stallWatch,omitempty"`
}

// StallWatchSettings mirrors the PlatformAgent CRD's StallWatchSpec field for
// field and limit for limit (k8s-operator/api/v1alpha1/common_types.go). The
// CRD is the contract; the bounds here hold a part to it on both ends.
type StallWatchSettings struct {
	ExcludeNamespaces  []string `json:"excludeNamespaces,omitempty"`
	Kinds              []string `json:"kinds,omitempty"`
	MinStallAgeMinutes *int32   `json:"minStallAgeMinutes,omitempty"`
}

const (
	// EnvScheduleSettingsFile names the file holding a script run's
	// ScheduleSettings, set only when the run's task carries the part.
	EnvScheduleSettingsFile = "KA_SCHEDULE_SETTINGS_FILE"

	ScheduleSettingsVersion = 1
	// ScheduleSettingsMaxBytes bounds the encoded object. The stallWatch
	// section at the CRD's limits is about 11 KiB. A producer over the bound
	// omits the part and logs its size; it never truncates, since a cut list
	// would read as "exclude fewer".
	ScheduleSettingsMaxBytes = 16 * 1024

	StallWatchExcludeNamespacesMax = 100
	StallWatchNamespaceMaxLen      = 63
	StallWatchKindsMax             = 20
	StallWatchKindMaxLen           = 253
	StallWatchMinStallAgeMax       = 1440
	stallWatchAllKinds             = "all"

	scheduleSettingsKey = "scheduleSettings"
)

var (
	stallWatchNamespaceRE = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)
	stallWatchKindRE      = regexp.MustCompile(`^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*|\*(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)+)$`)
	// stallWatchRefusedKinds are the CRD's refused resource names (its second
	// CEL rule on kinds): never scanned.
	stallWatchRefusedKinds = map[string]bool{
		"secrets": true, "secret": true, "configmaps": true, "configmap": true, "cm": true,
		"events": true, "event": true, "ev": true, "endpoints": true, "endpoint": true, "ep": true,
		"endpointslices": true, "endpointslice": true, "controllerrevisions": true, "controllerrevision": true,
		"leases": true, "lease": true,
	}
)

func validateStallWatchSettings(s *StallWatchSettings) error {
	if len(s.ExcludeNamespaces) > StallWatchExcludeNamespacesMax {
		return fmt.Errorf("stallWatch: %d excluded namespaces, at most %d", len(s.ExcludeNamespaces), StallWatchExcludeNamespacesMax)
	}
	seen := map[string]bool{}
	for _, ns := range s.ExcludeNamespaces {
		if len(ns) > StallWatchNamespaceMaxLen || !stallWatchNamespaceRE.MatchString(ns) {
			return errors.New("stallWatch: an excluded namespace is not a DNS label")
		}
		if seen[ns] {
			return errors.New("stallWatch: an excluded namespace is listed twice")
		}
		seen[ns] = true
	}
	if len(s.Kinds) > StallWatchKindsMax {
		return fmt.Errorf("stallWatch: %d kinds, at most %d", len(s.Kinds), StallWatchKindsMax)
	}
	seen = map[string]bool{}
	for _, k := range s.Kinds {
		if len(k) > StallWatchKindMaxLen || !stallWatchKindRE.MatchString(k) {
			return errors.New("stallWatch: a kind is not a resource name or group wildcard")
		}
		if k == stallWatchAllKinds && len(s.Kinds) != 1 {
			return errors.New("stallWatch: all must be the only kind")
		}
		if stallWatchRefusedKinds[strings.SplitN(k, ".", 2)[0]] {
			return errors.New("stallWatch: a kind the watch never scans is listed")
		}
		if seen[k] {
			return errors.New("stallWatch: a kind is listed twice")
		}
		seen[k] = true
	}
	if m := s.MinStallAgeMinutes; m != nil && (*m < 0 || *m > StallWatchMinStallAgeMax) {
		return fmt.Errorf("stallWatch: minStallAgeMinutes outside 0 to %d", StallWatchMinStallAgeMax)
	}
	return nil
}

// ValidateScheduleSettings holds s to the part's version and bounds. Its
// messages name the problem only, never a value.
func ValidateScheduleSettings(s ScheduleSettings) error {
	if s.V != ScheduleSettingsVersion {
		return fmt.Errorf("schedule settings: version %d, want %d", s.V, ScheduleSettingsVersion)
	}
	if sw := s.Settings.StallWatch; sw != nil {
		if err := validateStallWatchSettings(sw); err != nil {
			return err
		}
	}
	if raw, err := json.Marshal(s); err != nil || len(raw) > ScheduleSettingsMaxBytes {
		return fmt.Errorf("schedule settings: encoded past %d bytes", ScheduleSettingsMaxBytes)
	}
	return nil
}

// ScheduleSettingsPart is s as a data part, refused when s breaks the
// version or the bounds; a producer then omits the part.
func ScheduleSettingsPart(s ScheduleSettings) (Part, error) {
	if err := ValidateScheduleSettings(s); err != nil {
		return Part{}, err
	}
	data, err := json.Marshal(map[string]ScheduleSettings{scheduleSettingsKey: s})
	if err != nil {
		return Part{}, err
	}
	return Part{Kind: "data", Data: data}, nil
}

// ScheduleSettingsOf finds the scheduleSettings part among parts. A part that
// breaks the version or the bounds, or a second one, is an error: the reader
// then treats it as absent, and the script fails visibly.
func ScheduleSettingsOf(parts []Part) (ScheduleSettings, bool, error) {
	var found *ScheduleSettings
	for _, p := range parts {
		raw, ok := wrappedData(p, scheduleSettingsKey)
		if !ok {
			continue
		}
		if found != nil {
			return ScheduleSettings{}, true, errors.New("schedule settings: more than one scheduleSettings part")
		}
		if len(raw) > ScheduleSettingsMaxBytes {
			return ScheduleSettings{}, true, fmt.Errorf("schedule settings: encoded past %d bytes", ScheduleSettingsMaxBytes)
		}
		// Strict as the delegate request's reader: no unknown field and no key
		// twice (case folded, as encoding/json matches fields). raw is one
		// value cut from the part's object, so nothing can follow it.
		if noRepeatedKeys(raw) != nil {
			return ScheduleSettings{}, true, errors.New("schedule settings: a key is given twice")
		}
		dec := json.NewDecoder(strings.NewReader(string(raw)))
		dec.DisallowUnknownFields()
		var s ScheduleSettings
		if err := dec.Decode(&s); err != nil {
			return ScheduleSettings{}, true, errors.New("schedule settings: the part doesn't read as settings")
		}

		if err := ValidateScheduleSettings(s); err != nil {
			return ScheduleSettings{}, true, err
		}
		found = &s
	}
	if found == nil {
		return ScheduleSettings{}, false, nil
	}
	return *found, true, nil
}
