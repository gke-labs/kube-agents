package chattext

import (
	"encoding/json"
	"os"
	"strings"
	"testing"
	"unicode"
)

// labelHostCase is one entry of testdata/label-host-cases.json, the vector
// the web console page's linkLabelMisnamesHost is held to as well
// (a2a/cmd/web-console, TestPageLabelHostCheckMatchesTheGoRule).
type labelHostCase struct {
	Name     string `json:"name"`
	Label    string `json:"label"`
	Dest     string `json:"dest"`
	Misnames bool   `json:"misnames"`
}

func loadLabelHostCases(t *testing.T) []labelHostCase {
	t.Helper()
	b, err := os.ReadFile("testdata/label-host-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []labelHostCase
	if err := json.Unmarshal(b, &cases); err != nil {
		t.Fatal(err)
	}
	return cases
}

// TestALabelIsReadAsItRenders: a label that names another host through a
// character that draws nothing -- a format character, or any other
// Default_Ignorable_Code_Point such as a variation selector or the combining
// grapheme joiner (#9316) -- misnames its destination, as the same label
// without the character does.
func TestALabelIsReadAsItRenders(t *testing.T) {
	cases := loadLabelHostCases(t)
	if len(cases) < 10 {
		t.Fatalf("the vector has %d cases", len(cases))
	}
	for _, c := range cases {
		// The page reads labels HTML-escaped; the vector keeps clear of what
		// escaping would change, so both readers see the same text.
		if strings.ContainsAny(c.Label+c.Dest, "&<>\"'") {
			t.Fatalf("%s: the shared vector can't hold &, <, >, or quotes", c.Name)
		}
		if got := LinkLabelMisnamesHost(c.Label, c.Dest); got != c.Misnames {
			t.Errorf("%s: LinkLabelMisnamesHost(%q, %q) = %v, want %v", c.Name, c.Label, c.Dest, got, c.Misnames)
		}
	}
}

// TestOnlyWhatDrawsNothingIsIgnorable: whitespace, visible characters and
// the Hangul fillers (drawn as a blank) stay in the label; the format
// characters, variation selectors and other default-ignorables come out.
func TestOnlyWhatDrawsNothingIsIgnorable(t *testing.T) {
	for _, r := range []rune{' ', '\t', '\u00a0', '\u3000', 'a', '/', ':', '\u115f', '\u1160', '\u3164', '\uffa0'} {
		if LabelIgnorable(r) {
			t.Errorf("%U is treated as drawing nothing", r)
		}
	}
	for _, r := range []rune{'\u200b', '\u00ad', '\u034f', '\ufe0f', '\u180b', '\u17b4', '\U000e0041', '\U000e0100'} {
		if !LabelIgnorable(r) {
			t.Errorf("%U is not treated as drawing nothing", r)
		}
	}
}

// labelIgnorableRanges is LabelIgnorable's set as inclusive code-point
// ranges, ascending.
func labelIgnorableRanges() [][2]int {
	var ranges [][2]int
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if !LabelIgnorable(r) {
			continue
		}
		if n := len(ranges); n > 0 && ranges[n-1][1] == int(r)-1 {
			ranges[n-1][1] = int(r)
		} else {
			ranges = append(ranges, [2]int{int(r), int(r)})
		}
	}
	return ranges
}

// TestTheIgnorableRangesFileIsCurrent: testdata/label-ignorable-ranges.json
// is LabelIgnorable's set, which the platform agent's Python message builder
// (agents/platform/scripts/chat_message.py, LABEL_IGNORABLE_RANGES) embeds and
// its test checks against this file, so a Go Unicode upgrade that moves the
// set fails here first. Regenerate with UPDATE_LABEL_RANGES=1.
func TestTheIgnorableRangesFileIsCurrent(t *testing.T) {
	want, err := json.MarshalIndent(labelIgnorableRanges(), "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	want = append(want, '\n')
	const path = "testdata/label-ignorable-ranges.json"
	if os.Getenv("UPDATE_LABEL_RANGES") == "1" {
		if err := os.WriteFile(path, want, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(want) {
		t.Errorf("%s is out of date; regenerate with UPDATE_LABEL_RANGES=1 go test ./lib/chattext/ and update chat_message.py's LABEL_IGNORABLE_RANGES", path)
	}
}
