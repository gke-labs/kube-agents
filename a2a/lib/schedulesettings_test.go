package lib

import (
	"encoding/json"
	"fmt"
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
			got, ok, err := ScheduleSettingsOf([]Part{{Kind: "text", Text: "hi"}, p})
			if err != nil || !ok {
				t.Fatalf("read back: ok=%v err=%v", ok, err)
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
	if _, ok, err := ScheduleSettingsOf([]Part{{Kind: "text", Text: "go"}}); ok || err != nil {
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
			// A part someone built past the bounds is refused on read too.
			inner, _ := json.Marshal(s)
			data, _ := json.Marshal(map[string]json.RawMessage{"scheduleSettings": inner})
			if _, ok, rerr := ScheduleSettingsOf([]Part{{Kind: "data", Data: data}}); !ok || rerr == nil {
				t.Fatalf("read accepted it: ok=%v err=%v", ok, rerr)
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
	if _, ok, err := ScheduleSettingsOf([]Part{{Kind: "data", Data: data}}); !ok || err == nil || !strings.Contains(err.Error(), "past") {
		t.Fatalf("an oversized part: ok=%v err=%v", ok, err)
	}
	good, _ := ScheduleSettingsPart(stallWatchAt(StallWatchSettings{}))
	if _, _, err := ScheduleSettingsOf([]Part{good, good}); err == nil {
		t.Fatal("two parts were accepted")
	}
	for name, body := range map[string]string{
		"an unknown field":    `{"v":1,"settings":{"stallWatch":{"excludeEverything":true}}}`,
		"a wrong type":        `{"v":1,"settings":{"stallWatch":{"kinds":"deployments"}}}`,
		"not an object":       `"settings"`,
		"an unknown section":  `{"v":1,"settings":{"leewayWatch":{}}}`,
		"a key twice":         `{"v":1,"settings":{"stallWatch":{"kinds":["pods"],"kinds":["deployments"]}}}`,
		"a key twice by case": `{"v":1,"settings":{"stallWatch":{"kinds":["pods"],"Kinds":["deployments"]}}}`,
	} {
		t.Run(name, func(t *testing.T) {
			data, _ := json.Marshal(map[string]json.RawMessage{"scheduleSettings": json.RawMessage(body)})
			if _, ok, err := ScheduleSettingsOf([]Part{{Kind: "data", Data: data}}); !ok || err == nil {
				t.Fatalf("ok=%v err=%v", ok, err)
			}
		})
	}
}
