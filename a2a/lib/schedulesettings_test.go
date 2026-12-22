package lib

import (
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

func i32(v int32) *int32 { return &v }

func stallWatchAt(sw StallWatchSettings) ScheduleSettings {
	return ScheduleSettings{V: ScheduleSettingsVersion, Settings: ScheduleSettingsSections{StallWatch: &sw}}
}

// A part round-trips, an empty section survives as {} (an install that sets
// nothing gets the defaults, not a missing section), and the wrapping is the
// agreed {"scheduleSettings": {"v":1,"settings":{...}}}.
func TestScheduleSettingsRoundTripsAndKeepsAnEmptySection(t *testing.T) {
	for name, s := range map[string]ScheduleSettings{
		"set":   stallWatchAt(StallWatchSettings{ExcludeNamespaces: []string{"kube-public", "payments"}, Kinds: []string{"deployments", "*.cnrm.cloud.google.com"}, MinStallAgeMinutes: i32(30)}),
		"all":   stallWatchAt(StallWatchSettings{Kinds: []string{"all"}}),
		"empty": stallWatchAt(StallWatchSettings{}),
	} {
		t.Run(name, func(t *testing.T) {
			p, err := ScheduleSettingsPart(s)
			if err != nil {
				t.Fatal(err)
			}
			var wrap map[string]map[string]json.RawMessage
			if err := json.Unmarshal(p.Data, &wrap); err != nil || wrap["scheduleSettings"] == nil || string(wrap["scheduleSettings"]["v"]) != "1" {
				t.Fatalf("not wrapped as scheduleSettings with v 1: %s", p.Data)
			}
			got, dropped, ok, err := ScheduleSettingsOf([]Part{{Kind: "text", Text: "hi"}, p})
			if err != nil || !ok || dropped != nil {
				t.Fatalf("read back: ok=%v dropped=%v err=%v", ok, dropped, err)
			}
			if got.Settings.StallWatch == nil {
				t.Fatal("the stallWatch section was lost")
			}
			a, _ := json.Marshal(got)
			b, _ := json.Marshal(s)
			if string(a) != string(b) {
				t.Fatalf("got %s, want %s", a, b)
			}
		})
	}
	if raw, _ := json.Marshal(stallWatchAt(StallWatchSettings{})); !strings.Contains(string(raw), `"stallWatch":{}`) {
		t.Fatalf("an empty section must encode as {}: %s", raw)
	}
}

// No part reads as absent; the caller then sets nothing, and the script fails
// visibly on the missing section.
func TestScheduleSettingsOfWithNoPart(t *testing.T) {
	if _, _, ok, err := ScheduleSettingsOf([]Part{{Kind: "text", Text: "go"}}); ok || err != nil {
		t.Fatalf("no part: ok=%v err=%v", ok, err)
	}
}

// Every bound the CRD sets is held on both ends, and a message never quotes a
// value.
func TestScheduleSettingsHoldsTheCRDsBounds(t *testing.T) {
	many := func(n int, f func(int) string) []string {
		out := make([]string, n)
		for i := range out {
			out[i] = f(i)
		}
		return out
	}
	maxNS := many(StallWatchExcludeNamespacesMax, func(i int) string { return fmt.Sprintf("n%062d", i) })
	maxKinds := many(StallWatchKindsMax, func(i int) string { return fmt.Sprintf("k%d.%s", i, strings.Repeat("a", 200)) })
	if err := ValidateScheduleSettings(stallWatchAt(StallWatchSettings{ExcludeNamespaces: maxNS, Kinds: maxKinds, MinStallAgeMinutes: i32(1440)})); err != nil {
		t.Fatalf("the CRD's limits at their maximum must fit the part: %v", err)
	}
	for name, s := range map[string]ScheduleSettings{
		"another version":      {V: 2, Settings: ScheduleSettingsSections{StallWatch: &StallWatchSettings{}}},
		"no version":           {Settings: ScheduleSettingsSections{StallWatch: &StallWatchSettings{}}},
		"too many namespaces":  stallWatchAt(StallWatchSettings{ExcludeNamespaces: append(maxNS, "one-more")}),
		"a namespace too long": stallWatchAt(StallWatchSettings{ExcludeNamespaces: []string{strings.Repeat("a", 64)}}),
		"not a DNS label":      stallWatchAt(StallWatchSettings{ExcludeNamespaces: []string{"Kube_System"}}),
		"a namespace twice":    stallWatchAt(StallWatchSettings{ExcludeNamespaces: []string{"a", "a"}}),
		"too many kinds":       stallWatchAt(StallWatchSettings{Kinds: append(maxKinds, "pods")}),
		"a kind too long":      stallWatchAt(StallWatchSettings{Kinds: []string{strings.Repeat("a", 254)}}),
		"not a resource name":  stallWatchAt(StallWatchSettings{Kinds: []string{"Deployments"}}),
		"all with another":     stallWatchAt(StallWatchSettings{Kinds: []string{"all", "pods"}}),
		"secrets":              stallWatchAt(StallWatchSettings{Kinds: []string{"secrets"}}),
		"a grouped configmap":  stallWatchAt(StallWatchSettings{Kinds: []string{"configmaps.v1"}}),
		"a kind twice":         stallWatchAt(StallWatchSettings{Kinds: []string{"pods", "pods"}}),
		"a negative age":       stallWatchAt(StallWatchSettings{MinStallAgeMinutes: i32(-1)}),
		"an age over a day":    stallWatchAt(StallWatchSettings{MinStallAgeMinutes: i32(1441)}),
	} {
		t.Run(name, func(t *testing.T) {
			err := ValidateScheduleSettings(s)
			if err == nil {
				t.Fatal("accepted")
			}
			if _, perr := ScheduleSettingsPart(s); perr == nil {
				t.Fatal("ScheduleSettingsPart made a part past the bounds")
			}
			for _, v := range append(s.Settings.StallWatch.ExcludeNamespaces, s.Settings.StallWatch.Kinds...) {
				if len(v) > 2 && v != "all" && strings.Contains(err.Error(), v) {
					t.Fatalf("the message quotes a value: %v", err)
				}
			}
			// A part someone built past the bounds is refused on read too:
			// whole for the version, the section alone for its bounds.
			inner, _ := json.Marshal(s)
			data, _ := json.Marshal(map[string]json.RawMessage{"scheduleSettings": inner})
			got, dropped, ok, rerr := ScheduleSettingsOf([]Part{{Kind: "data", Data: data}})
			if s.V != ScheduleSettingsVersion {
				if !ok || rerr == nil {
					t.Fatalf("read accepted another version: ok=%v err=%v", ok, rerr)
				}
				return
			}
			if !ok || rerr != nil || got.Settings.StallWatch != nil || len(dropped) != 1 || dropped[0] != "stallWatch" {
				t.Fatalf("read kept the section: ok=%v dropped=%v err=%v", ok, dropped, rerr)
			}
		})
	}
}

// Over the byte bound the part is refused, never cut: a cut list would read as
// "exclude fewer". On read, an oversized part, an unknown field, a second
// part or a body that isn't settings is an error.
func TestScheduleSettingsRefusesRatherThanTruncates(t *testing.T) {
	huge := json.RawMessage(`{"v":1,"settings":{"stallWatch":{"excludeNamespaces":["` + strings.Repeat("a", ScheduleSettingsMaxBytes) + `"]}}}`)
	data, _ := json.Marshal(map[string]json.RawMessage{"scheduleSettings": huge})
	if _, _, ok, err := ScheduleSettingsOf([]Part{{Kind: "data", Data: data}}); !ok || err == nil || !strings.Contains(err.Error(), "past") {
		t.Fatalf("an oversized part: ok=%v err=%v", ok, err)
	}
	good, _ := ScheduleSettingsPart(stallWatchAt(StallWatchSettings{}))
	if _, _, _, err := ScheduleSettingsOf([]Part{good, good}); err == nil {
		t.Fatal("two parts were accepted")
	}
	// Whole-part faults: the outer object, the version, the settings object.
	for name, body := range map[string]string{
		"not an object":                 `"settings"`,
		"settings not an object":        `{"v":1,"settings":"all"}`,
		"an unknown outer field":        `{"v":1,"settings":{},"extra":true}`,
		"an outer key twice":            `{"v":1,"v":1,"settings":{}}`,
		"an outer key twice by case":    `{"v":1,"settings":{},"Settings":{}}`,
		"a section twice":               `{"v":1,"settings":{"stallWatch":{},"stallWatch":{"kinds":["all"]}}}`,
		"a section twice by case":       `{"v":1,"settings":{"stallWatch":{},"StallWatch":{}}}`,
		"another version":               `{"v":2,"settings":{"stallWatch":{}}}`,
		"no version":                    `{"settings":{"stallWatch":{}}}`,
		"another version, eod only":     `{"v":2,"settings":{"eodEventWatcherDailyReport":{}}}`,
		"another version, unknown only": `{"v":0,"settings":{"leewayWatch":{}}}`,
	} {
		t.Run(name, func(t *testing.T) {
			data, _ := json.Marshal(map[string]json.RawMessage{"scheduleSettings": json.RawMessage(body)})
			if _, _, ok, err := ScheduleSettingsOf([]Part{{Kind: "data", Data: data}}); !ok || err == nil {
				t.Fatalf("ok=%v err=%v", ok, err)
			}
		})
	}
	// A fault inside a known section drops that section alone.
	for name, body := range map[string]string{
		"an unknown field":    `{"v":1,"settings":{"stallWatch":{"excludeEverything":true}}}`,
		"a wrong type":        `{"v":1,"settings":{"stallWatch":{"kinds":"deployments"}}}`,
		"a key twice":         `{"v":1,"settings":{"stallWatch":{"kinds":["pods"],"kinds":["deployments"]}}}`,
		"a key twice by case": `{"v":1,"settings":{"stallWatch":{"kinds":["pods"],"Kinds":["deployments"]}}}`,
	} {
		t.Run(name, func(t *testing.T) {
			data, _ := json.Marshal(map[string]json.RawMessage{"scheduleSettings": json.RawMessage(body)})
			got, dropped, ok, err := ScheduleSettingsOf([]Part{{Kind: "data", Data: data}})
			if !ok || err != nil || got.Settings.StallWatch != nil || len(dropped) != 1 || dropped[0] != "stallWatch" {
				t.Fatalf("ok=%v dropped=%v err=%v", ok, dropped, err)
			}
		})
	}
}

// partOf wraps a scheduleSettings body as the data part a reader sees.
func partOf(body string) Part {
	data, _ := json.Marshal(map[string]json.RawMessage{"scheduleSettings": json.RawMessage(body)})
	return Part{Kind: "data", Data: data}
}

// readBody reads body as a part and returns what the reader kept, encoded,
// and the sections it dropped.
func readBody(t *testing.T, body string) (string, []string) {
	t.Helper()
	got, dropped, ok, err := ScheduleSettingsOf([]Part{partOf(body)})
	if !ok || err != nil {
		t.Fatalf("the part didn't read: ok=%v err=%v", ok, err)
	}
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw), dropped
}

func labels(n, width int) []string {
	out := make([]string, n)
	for i := range out {
		out[i] = fmt.Sprintf("n%0*d", width-1, i)
	}
	return out
}

func quoted(list []string) string {
	raw, _ := json.Marshal(list)
	return string(raw)
}

// The recap section's excludeNamespaces is a pointer to a list, so its three
// cases survive a read and a write apart: the key absent (the script's
// defaults), [] (exclude nothing) and a list. A plain list with omitempty
// would write [] as absent.
func TestTheRecapSectionKeepsAbsentEmptyAndSetApart(t *testing.T) {
	t.Parallel()
	if f, ok := reflect.TypeOf(EODEventWatcherDailyReportSettings{}).FieldByName("ExcludeNamespaces"); !ok ||
		f.Type.Kind() != reflect.Pointer || f.Type.Elem().Kind() != reflect.Slice {
		t.Fatal("excludeNamespaces must be a pointer to a list, or [] and absent read alike")
	}
	seen := map[string]bool{}
	for name, section := range map[string]string{
		"absent": `{}`,
		"empty":  `{"excludeNamespaces":[]}`,
		"set":    `{"excludeNamespaces":["kube-system","payments"]}`,
	} {
		t.Run(name, func(t *testing.T) {
			body := `{"v":1,"settings":{"eodEventWatcherDailyReport":` + section + `}}`
			got, dropped := readBody(t, body)
			if got != body || dropped != nil {
				t.Fatalf("read back %s (dropped %v), want %s", got, dropped, body)
			}
			// And through the producer: the part it makes holds the same.
			s, _, _, _ := ScheduleSettingsOf([]Part{partOf(body)})
			p, err := ScheduleSettingsPart(s)
			if err != nil {
				t.Fatal(err)
			}
			if want := `{"scheduleSettings":` + body + `}`; string(p.Data) != want {
				t.Fatalf("the part holds %s, want %s", p.Data, want)
			}
		})
		seen[section] = true
	}
	if len(seen) != 3 {
		t.Fatal("the three cases must differ")
	}
}

// An explicit null is not absent: the strict decode would read it as nil and
// hand the script its defaults, so the section is dropped (the stallWatch
// beside it kept), and the producer refuses a pointer to a nil list, which
// encodes as null.
func TestTheRecapSectionRefusesAnExplicitNull(t *testing.T) {
	t.Parallel()
	for name, section := range map[string]string{
		"null":         `{"excludeNamespaces":null}`,
		"null by case": `{"ExcludeNamespaces":null}`,
		"spaced null":  `{"excludeNamespaces": null }`,
	} {
		t.Run(name, func(t *testing.T) {
			got, dropped := readBody(t, `{"v":1,"settings":{"stallWatch":{},"eodEventWatcherDailyReport":`+section+`}}`)
			if got != `{"v":1,"settings":{"stallWatch":{}}}` || len(dropped) != 1 || dropped[0] != "eodEventWatcherDailyReport" {
				t.Fatalf("kept %s, dropped %v", got, dropped)
			}
		})
	}
	var s EODEventWatcherDailyReportSettings
	f := reflect.ValueOf(&s).Elem().FieldByName("ExcludeNamespaces")
	if f.Kind() != reflect.Pointer {
		t.Fatal("excludeNamespaces is not a pointer")
	}
	f.Set(reflect.New(f.Type().Elem())) // a pointer to a nil list
	if err := ValidateScheduleSettings(ScheduleSettings{V: ScheduleSettingsVersion, Settings: ScheduleSettingsSections{EODEventWatcherDailyReport: &s}}); err == nil {
		t.Fatal("the producer accepted a list that encodes as null")
	}
}

// The recap section's bounds: at most 64 entries, each a DNS-1123 label of at
// most 63 characters. A section past one is dropped on read, the stallWatch
// beside it kept, and refused by the producer; no message quotes a value.
func TestTheRecapSectionHoldsItsBounds(t *testing.T) {
	t.Parallel()
	for name, list := range map[string][]string{
		"64 entries":     labels(EODEventWatcherExcludeNamespacesMax, 8),
		"a 63-char name": {strings.Repeat("a", EODEventWatcherNamespaceMaxLen)},
		"dashes inside":  {"a-b-c", "0a", "9"},
	} {
		t.Run(name, func(t *testing.T) {
			body := `{"v":1,"settings":{"eodEventWatcherDailyReport":{"excludeNamespaces":` + quoted(list) + `}}}`
			if got, dropped := readBody(t, body); got != body || dropped != nil {
				t.Fatalf("kept %s, dropped %v", got, dropped)
			}
		})
	}
	for name, list := range map[string][]string{
		"65 entries":     labels(EODEventWatcherExcludeNamespacesMax+1, 8),
		"a 64-char name": {strings.Repeat("a", EODEventWatcherNamespaceMaxLen+1)},
		"upper case":     {"Kube-System"},
		"an underscore":  {"kube_system"},
		"a dot":          {"kube.system"},
		"a leading dash": {"-kube"},
		"a closing dash": {"kube-"},
		"empty":          {""},
		"listed twice":   {"kube-system", "payments", "kube-system"},
	} {
		t.Run(name, func(t *testing.T) {
			body := `{"v":1,"settings":{"stallWatch":{"kinds":["all"]},"eodEventWatcherDailyReport":{"excludeNamespaces":` + quoted(list) + `}}}`
			got, dropped := readBody(t, body)
			if got != `{"v":1,"settings":{"stallWatch":{"kinds":["all"]}}}` || len(dropped) != 1 || dropped[0] != "eodEventWatcherDailyReport" {
				t.Fatalf("kept %s, dropped %v", got, dropped)
			}
			var s ScheduleSettings
			if err := json.Unmarshal([]byte(body), &s); err != nil {
				t.Fatal(err)
			}
			err := ValidateScheduleSettings(s)
			if err == nil {
				t.Fatal("the producer accepted it")
			}
			for _, v := range list {
				if len(v) > 2 && strings.Contains(err.Error(), v) {
					t.Fatalf("the message quotes a value: %v", err)
				}
			}
		})
	}
}

// A section is read alone: one that doesn't read or breaks its bounds is
// dropped by name with the others kept, either way round, and a section this
// build doesn't know is ignored, neither an error nor written back.
func TestEachSectionIsReadAlone(t *testing.T) {
	t.Parallel()
	const goodSW = `"stallWatch":{"excludeNamespaces":["payments"],"minStallAgeMinutes":15}`
	const goodEOD = `"eodEventWatcherDailyReport":{"excludeNamespaces":["kube-system"]}`
	for _, tc := range []struct {
		name, settings, want string
		dropped              []string
	}{
		{name: "a bad recap section beside a good stallWatch", settings: goodSW + `,"eodEventWatcherDailyReport":{"excludeNamespaces":["Bad"]}`,
			want: `{` + goodSW + `}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "an unknown field in the recap section", settings: goodSW + `,"eodEventWatcherDailyReport":{"includeNamespaces":[]}`,
			want: `{` + goodSW + `}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "a recap section of the wrong type", settings: goodSW + `,"eodEventWatcherDailyReport":["kube-system"]`,
			want: `{` + goodSW + `}`, dropped: []string{"eodEventWatcherDailyReport"}},
		{name: "a bad stallWatch beside a good recap section", settings: `"stallWatch":{"kinds":["secrets"]},` + goodEOD,
			want: `{` + goodEOD + `}`, dropped: []string{"stallWatch"}},
		{name: "both bad", settings: `"stallWatch":{"kinds":"pods"},"eodEventWatcherDailyReport":{"excludeNamespaces":"x"}`,
			want: `{}`, dropped: []string{"stallWatch", "eodEventWatcherDailyReport"}},
		{name: "an unknown section", settings: `"leewayWatch":{"anything":[1,2]},` + goodSW + `,` + goodEOD,
			want: `{` + goodSW + `,` + goodEOD + `}`},
		{name: "an unknown section that wouldn't read", settings: `"leewayWatch":"x","stallWatchV2":{"kinds":1},` + goodSW,
			want: `{` + goodSW + `}`},
		{name: "a null section", settings: `"eodEventWatcherDailyReport":null,` + goodSW, want: `{` + goodSW + `}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, dropped := readBody(t, `{"v":1,"settings":{`+tc.settings+`}}`)
			if want := `{"v":1,"settings":` + tc.want + `}`; got != want {
				t.Fatalf("kept %s, want %s", got, want)
			}
			if fmt.Sprint(dropped) != fmt.Sprint(tc.dropped) || len(dropped) != len(tc.dropped) {
				t.Fatalf("dropped %v, want %v", dropped, tc.dropped)
			}
		})
	}
}

// Both sections at their bounds' worst case fit inside the part's byte bound,
// so the producer never omits a part the CRD allows.
func TestBothSectionsAtTheirMaximumFitThePart(t *testing.T) {
	t.Parallel()
	kinds := make([]string, StallWatchKindsMax)
	for i := range kinds {
		k := fmt.Sprintf("k%02d.", i)
		kinds[i] = k + strings.Repeat("a", StallWatchKindMaxLen-len(k))
	}
	eod := make([]string, EODEventWatcherExcludeNamespacesMax)
	for i := range eod {
		eod[i] = fmt.Sprintf("e%0*d", EODEventWatcherNamespaceMaxLen-1, i)
	}
	body := fmt.Sprintf(`{"v":1,"settings":{"stallWatch":{"excludeNamespaces":%s,"kinds":%s,"minStallAgeMinutes":%d},"eodEventWatcherDailyReport":{"excludeNamespaces":%s}}}`,
		quoted(labels(StallWatchExcludeNamespacesMax, StallWatchNamespaceMaxLen)), quoted(kinds), StallWatchMinStallAgeMax, quoted(eod))
	if len(body) > ScheduleSettingsMaxBytes {
		t.Fatalf("the worst case is %d bytes, past the part's %d", len(body), ScheduleSettingsMaxBytes)
	}
	t.Logf("worst case %d of %d bytes", len(body), ScheduleSettingsMaxBytes)
	got, dropped := readBody(t, body)
	if got != body || dropped != nil {
		t.Fatalf("the worst case didn't read whole: dropped %v", dropped)
	}
	s, _, _, _ := ScheduleSettingsOf([]Part{partOf(body)})
	if _, err := ScheduleSettingsPart(s); err != nil {
		t.Fatalf("the producer refused the worst case: %v", err)
	}
}

// A reader that knows only stallWatch, as one built before the recap section
// was, reads a part carrying both and keeps its own: the recap section, good
// or bad, is an unknown section to it, never an error and never a drop.
func TestAReaderThatKnowsOnlyStallWatchIgnoresTheRecapSection(t *testing.T) {
	// Swaps the package's section reader table.
	t.Setenv(swapsPackageStateEnv, "1")
	saved := scheduleSettingsSectionReaders
	t.Cleanup(func() { scheduleSettingsSectionReaders = saved })
	scheduleSettingsSectionReaders = nil
	for _, r := range saved {
		if r.name == "stallWatch" {
			scheduleSettingsSectionReaders = append(scheduleSettingsSectionReaders, r)
		}
	}
	for name, eod := range map[string]string{
		"good": `{"excludeNamespaces":["kube-system"]}`,
		"bad":  `{"excludeNamespaces":null,"later":true}`,
	} {
		t.Run(name, func(t *testing.T) {
			got, dropped := readBody(t, `{"v":1,"settings":{"stallWatch":{"kinds":["all"]},"eodEventWatcherDailyReport":`+eod+`}}`)
			if got != `{"v":1,"settings":{"stallWatch":{"kinds":["all"]}}}` || dropped != nil {
				t.Fatalf("kept %s, dropped %v", got, dropped)
			}
		})
	}
}

// Every section the struct carries has a reader under its json name, and
// every reader names a field: a section added to one and not the other would
// be ignored on read, or never written.
func TestEverySectionHasAReader(t *testing.T) {
	t.Parallel()
	fields := map[string]bool{}
	typ := reflect.TypeOf(ScheduleSettingsSections{})
	for i := range typ.NumField() {
		fields[strings.Split(typ.Field(i).Tag.Get("json"), ",")[0]] = true
	}
	readers := map[string]bool{}
	for _, r := range scheduleSettingsSectionReaders {
		readers[r.name] = true
	}
	if fmt.Sprint(fields) != fmt.Sprint(readers) {
		t.Fatalf("sections %v, readers %v", fields, readers)
	}
}

// Sections are looked up by their exact names. A section whose name differs
// only in case (StallWatch for stallWatch) is not that section: it is ignored
// as an unknown one, so the run's own script finds its section missing and
// fails visibly, rather than reading a spelling no producer writes.
func TestASectionNamedInAnotherCaseIsIgnored(t *testing.T) {
	t.Parallel()
	body := `{"v":1,"settings":{"StallWatch":{"kinds":["all"]},"eodEventWatcherDailyReport":{"excludeNamespaces":[]}}}`
	got, dropped := readBody(t, body)
	if got != `{"v":1,"settings":{"eodEventWatcherDailyReport":{"excludeNamespaces":[]}}}` || dropped != nil {
		t.Fatalf("kept %s, dropped %v", got, dropped)
	}
}
