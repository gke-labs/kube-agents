package lib

import (
	"bytes"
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
// worker writes the sections that read, re-encoded, to a file named by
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

// ScheduleSettingsSections is the per-helper sections, each optional. A
// reader takes them one at a time (scheduleSettingsSectionReaders): a section
// it doesn't know is ignored, so a newer producer's section never costs an
// older reader the ones it knows, and a known section that doesn't read or
// breaks its bounds is dropped alone, by name, with the others kept.
type ScheduleSettingsSections struct {
	StallWatch                 *StallWatchSettings                 `json:"stallWatch,omitempty"`
	EODEventWatcherDailyReport *EODEventWatcherDailyReportSettings `json:"eodEventWatcherDailyReport,omitempty"`
}

// StallWatchSettings mirrors the PlatformAgent CRD's StallWatchSpec field for
// field and limit for limit (k8s-operator/api/v1alpha1/common_types.go). The
// CRD is the contract; the bounds here hold a part to it on both ends.
type StallWatchSettings struct {
	ExcludeNamespaces  []string `json:"excludeNamespaces,omitempty"`
	Kinds              []string `json:"kinds,omitempty"`
	MinStallAgeMinutes *int32   `json:"minStallAgeMinutes,omitempty"`
}

// EODEventWatcherDailyReportSettings is the weekday recap helper's section
// (#10605). ExcludeNamespaces is a pointer so its three cases stay apart end
// to end: nil (the key absent) leaves the script's defaults, a pointer to an
// empty list ([]) excludes nothing, and a list excludes those. An explicit
// null is refused on read and on write, never taken for absent.
type EODEventWatcherDailyReportSettings struct {
	ExcludeNamespaces *[]string `json:"excludeNamespaces,omitempty"`
}

const (
	// EnvScheduleSettingsFile names the file holding a script run's
	// ScheduleSettings, set only when the run's task carries the part.
	EnvScheduleSettingsFile = "KA_SCHEDULE_SETTINGS_FILE"

	ScheduleSettingsVersion = 1
	// ScheduleSettingsMaxBytes bounds the encoded object. Each built-in row
	// renders only its own helper's section, so a real part carries one: the
	// largest is the stallWatch section at the CRD's limits, about 11.6 KiB.
	// Both sections at their limits side by side, a part no row produces,
	// still fit at 16090 bytes (TestBothSectionsAtTheirMaximumFitThePart), a
	// guard rather than a case: a wider bound needs this checked first. A producer over the bound
	// omits the part and logs its size; it never truncates, since a cut list
	// would read as "exclude fewer".
	ScheduleSettingsMaxBytes = 16 * 1024

	StallWatchExcludeNamespacesMax = 100
	StallWatchNamespaceMaxLen      = 63
	StallWatchKindsMax             = 20
	StallWatchKindMaxLen           = 253
	StallWatchMinStallAgeMax       = 1440
	stallWatchAllKinds             = "all"

	// The recap section's bounds. They must equal the operator CRD's for the
	// field once it exists, never be tighter, or a row the API server
	// accepted would lose its section here.
	EODEventWatcherExcludeNamespacesMax = 64
	EODEventWatcherNamespaceMaxLen      = 63

	// The section names, each its field's json name in
	// ScheduleSettingsSections.
	scheduleSettingsSectionStallWatch = "stallWatch"
	scheduleSettingsSectionEOD        = "eodEventWatcherDailyReport"
	eodExcludeNamespacesKey           = "excludeNamespaces"

	scheduleSettingsKey = "scheduleSettings"
)

var (
	// dns1123LabelRE is k8s validation.IsDNS1123Label's pattern; the length
	// is checked beside it.
	dns1123LabelRE   = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)
	stallWatchKindRE = regexp.MustCompile(`^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*|\*(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)+)$`)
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
		if len(ns) > StallWatchNamespaceMaxLen || !dns1123LabelRE.MatchString(ns) {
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

func validateEODEventWatcherDailyReportSettings(s *EODEventWatcherDailyReportSettings) error {
	if s.ExcludeNamespaces == nil {
		return nil
	}
	// A pointer to a nil list encodes as null, which every reader refuses.
	if *s.ExcludeNamespaces == nil {
		return errors.New("eodEventWatcherDailyReport: excludeNamespaces is null")
	}
	list := *s.ExcludeNamespaces
	if len(list) > EODEventWatcherExcludeNamespacesMax {
		return fmt.Errorf("eodEventWatcherDailyReport: %d excluded namespaces, at most %d", len(list), EODEventWatcherExcludeNamespacesMax)
	}
	// A set, as the operator's field is (listType=set): a namespace listed
	// twice is refused, so this reader is neither looser nor tighter than
	// the API server.
	seen := map[string]bool{}
	for _, ns := range list {
		if len(ns) > EODEventWatcherNamespaceMaxLen || !dns1123LabelRE.MatchString(ns) {
			return errors.New("eodEventWatcherDailyReport: an excluded namespace is not a DNS label")
		}
		if seen[ns] {
			return errors.New("eodEventWatcherDailyReport: an excluded namespace is listed twice")
		}
		seen[ns] = true
	}
	return nil
}

// scheduleSettingsSection reads one known section's raw value into its field
// of into, strictly and within its bounds, or fails naming no value.
type scheduleSettingsSection struct {
	name string
	read func(raw json.RawMessage, into *ScheduleSettingsSections) error
}

// scheduleSettingsSectionReaders is every section this build knows, one per
// field of ScheduleSettingsSections, in the order their drops are reported.
var scheduleSettingsSectionReaders = []scheduleSettingsSection{
	{name: scheduleSettingsSectionStallWatch, read: func(raw json.RawMessage, into *ScheduleSettingsSections) error {
		s, err := readScheduleSettingsSection(raw, validateStallWatchSettings)
		into.StallWatch = s
		return err
	}},
	{name: scheduleSettingsSectionEOD, read: func(raw json.RawMessage, into *ScheduleSettingsSections) error {
		// The strict decode reads an explicit null as absent, which would
		// hand the script its defaults: refused before it.
		if keyIsNull(raw, eodExcludeNamespacesKey) {
			return errors.New("eodEventWatcherDailyReport: excludeNamespaces is null")
		}
		s, err := readScheduleSettingsSection(raw, validateEODEventWatcherDailyReportSettings)
		into.EODEventWatcherDailyReport = s
		return err
	}},
}

// readScheduleSettingsSection decodes one section strictly (no unknown field,
// no key twice) and validates it: nil and an error when it doesn't read. A
// null section reads as absent.
func readScheduleSettingsSection[T any](raw json.RawMessage, validate func(*T) error) (*T, error) {
	if noRepeatedKeys(raw) != nil {
		return nil, errors.New("a key is given twice")
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var s *T
	if err := dec.Decode(&s); err != nil {
		return nil, errors.New("the section doesn't read")
	}
	if s == nil {
		return nil, nil
	}
	if err := validate(s); err != nil {
		return nil, err
	}
	return s, nil
}

// keyIsNull says raw is an object giving key, as encoding/json matches it to
// a field (case folded), an explicit null.
func keyIsNull(raw json.RawMessage, key string) bool {
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil {
		return false
	}
	for k, v := range fields {
		if foldKey(k) == foldKey(key) && bytes.Equal(bytes.TrimSpace(v), []byte("null")) {
			return true
		}
	}
	return false
}

// objectKeysOnce says raw is one JSON object whose own keys, case folded,
// each appear once; it doesn't look inside the values.
func objectKeysOnce(raw json.RawMessage) error {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return errors.New("not an object")
	}
	seen := map[string]bool{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return errors.New("not an object")
		}
		key, ok := tok.(string)
		if !ok {
			return errors.New("not an object")
		}
		if seen[foldKey(key)] {
			return errors.New("a key is given twice")
		}
		seen[foldKey(key)] = true
		var skip json.RawMessage
		if err := dec.Decode(&skip); err != nil {
			return errors.New("not an object")
		}
	}
	if _, err := dec.Token(); err != nil {
		return errors.New("not an object")
	}
	return nil
}

// ScheduleSettingsSectionsOf reads a settings object section by section: a
// section it doesn't know is ignored and kept out of the result; a known one
// that doesn't read or breaks its bounds is dropped alone and named in
// dropped; the rest are kept. Only an object that isn't one, or gives a
// section twice, is an error. Absent or null reads as no sections.
func ScheduleSettingsSectionsOf(raw json.RawMessage) (ScheduleSettingsSections, []string, error) {
	return readScheduleSettingsSections(raw, scheduleSettingsSectionReaders)
}

func readScheduleSettingsSections(raw json.RawMessage, readers []scheduleSettingsSection) (ScheduleSettingsSections, []string, error) {
	var out ScheduleSettingsSections
	if t := bytes.TrimSpace(raw); len(t) == 0 || bytes.Equal(t, []byte("null")) {
		return out, nil, nil
	}
	if err := objectKeysOnce(raw); err != nil {
		return out, nil, fmt.Errorf("schedule settings: the settings: %w", err)
	}
	var sections map[string]json.RawMessage
	if err := json.Unmarshal(raw, &sections); err != nil {
		return out, nil, errors.New("schedule settings: the settings are not an object")
	}
	var dropped []string
	for _, r := range readers {
		sec, ok := sections[r.name]
		if !ok {
			continue
		}
		if r.read(sec, &out) != nil {
			dropped = append(dropped, r.name)
		}
	}
	return out, dropped, nil
}

// ValidateScheduleSettings holds s to the part's version and bounds, whole:
// it is the producer's check, and a producer omits a part that fails it. Its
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
	if eod := s.Settings.EODEventWatcherDailyReport; eod != nil {
		if err := validateEODEventWatcherDailyReportSettings(eod); err != nil {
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

// scheduleSettingsEnvelope is the part's outer object, its sections left raw
// for the per-section read.
type scheduleSettingsEnvelope struct {
	V        int             `json:"v"`
	Settings json.RawMessage `json:"settings"`
}

// ScheduleSettingsOf finds the scheduleSettings part among parts. The version,
// the byte bound, the outer object and a second part are checked whole: a part
// that fails one is an error, the reader treats it as absent, and the script
// fails visibly. The sections are read one at a time
// (ScheduleSettingsSectionsOf): dropped names each known section that didn't
// read, which the result leaves out, and a section this build doesn't know is
// ignored.
func ScheduleSettingsOf(parts []Part) (ScheduleSettings, []string, bool, error) {
	var found *ScheduleSettings
	var dropped []string
	for _, p := range parts {
		raw, ok := wrappedData(p, scheduleSettingsKey)
		if !ok {
			continue
		}
		if found != nil {
			return ScheduleSettings{}, nil, true, errors.New("schedule settings: more than one scheduleSettings part")
		}
		if len(raw) > ScheduleSettingsMaxBytes {
			return ScheduleSettings{}, nil, true, fmt.Errorf("schedule settings: encoded past %d bytes", ScheduleSettingsMaxBytes)
		}
		// Strict as the delegate request's reader at the outer object: no
		// unknown field and no key twice (case folded, as encoding/json
		// matches fields). Each section is held to the same inside its own
		// read. raw is one value cut from the part's object, so nothing can
		// follow it.
		if objectKeysOnce(raw) != nil {
			return ScheduleSettings{}, nil, true, errors.New("schedule settings: a key is given twice or the part isn't an object")
		}
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.DisallowUnknownFields()
		var env scheduleSettingsEnvelope
		if err := dec.Decode(&env); err != nil {
			return ScheduleSettings{}, nil, true, errors.New("schedule settings: the part doesn't read as settings")
		}
		if env.V != ScheduleSettingsVersion {
			return ScheduleSettings{}, nil, true, fmt.Errorf("schedule settings: version %d, want %d", env.V, ScheduleSettingsVersion)
		}
		sections, drops, err := ScheduleSettingsSectionsOf(env.Settings)
		if err != nil {
			return ScheduleSettings{}, nil, true, err
		}
		found, dropped = &ScheduleSettings{V: env.V, Settings: sections}, drops
	}
	if found == nil {
		return ScheduleSettings{}, nil, false, nil
	}
	return *found, dropped, true, nil
}
