package answerscrub

import (
	"strings"
	"testing"
)

// lineLeadingByLineSearch is the definition of a line-leading key: the text
// from the start of the key's line to the key is blanks, or blanks and one
// "-". It finds the line start with a search.
func lineLeadingByLineSearch(s string, matchStart int) bool {
	lineStart := 0
	if nl := strings.LastIndexByte(s[:matchStart], '\n'); nl >= 0 {
		lineStart = nl + 1
	}
	prefix := strings.TrimLeft(s[lineStart:matchStart], " \t")
	return prefix == "" || prefix == "-"
}

// TestIsLineLeadingKVKeyIsTheDefinition holds isLineLeadingKVKey equal to
// the definition for each text of up to seven bytes over a blank, a tab, a
// "-", a line break, a carriage return and a letter, at each place in it.
func TestIsLineLeadingKVKeyIsTheDefinition(t *testing.T) {
	const alphabet = " \t-\n\ra"
	const maxLen = 7
	texts, places := 0, 0
	buf := make([]byte, 0, maxLen)
	var walk func()
	walk = func() {
		s := string(buf)
		texts++
		for at := 0; at <= len(s); at++ {
			places++
			if got, want := isLineLeadingKVKey(s, at), lineLeadingByLineSearch(s, at); got != want {
				t.Fatalf("isLineLeadingKVKey(%q, %d) = %v, the definition gives %v", s, at, got, want)
			}
		}
		if len(buf) == maxLen {
			return
		}
		for i := 0; i < len(alphabet); i++ {
			buf = append(buf, alphabet[i])
			walk()
			buf = buf[:len(buf)-1]
		}
	}
	walk()
	// 6^0 + 6^1 + ... + 6^7 texts, and n+1 places in each text of n bytes.
	if texts != 335923 || places != 2620201 {
		t.Fatalf("the walk tried %d texts at %d places, want 335923 at 2620201", texts, places)
	}
}

// TestIsLineLeadingKVKey names the forms of a line start.
func TestIsLineLeadingKVKey(t *testing.T) {
	rows := []struct {
		before string
		want   bool
	}{
		{"", true},
		{"  ", true},
		{"\t", true},
		{"-", true},
		{"  -", true},
		{"line one\n", true},
		{"line one\n \t-", true},
		{"line one\r\n", true},
		{"- ", false},
		{"--", false},
		{"- -", false},
		{"x ", false},
		{"x -", false},
		{"line one\nx", false},
		{"line one\r", false},
		// Only a blank and a tab are skipped: no other white space.
		{"\v", false},
		{"\f", false},
		{"\xc2\xa0", false},
	}
	for _, row := range rows {
		s := row.before + "token=value"
		if got := isLineLeadingKVKey(s, len(row.before)); got != row.want {
			t.Errorf("isLineLeadingKVKey(%q, %d) = %v, want %v", s, len(row.before), got, row.want)
		}
	}
}
