package chattext

import (
	"encoding/json"
	"os"
	"strings"
	"testing"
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
