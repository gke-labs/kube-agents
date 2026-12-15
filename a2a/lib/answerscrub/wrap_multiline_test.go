package answerscrub

import (
	"strings"
	"testing"
	"time"
)

// A value wrapped across three or more lines is redacted whole (#8321): the
// rule continues past the second line while each line is one run, alone on
// its line, ending in a joiner, and the last line is a run that ends at its
// line's end or a closing bracket, as the two-line rule's rest does.
func TestScrubRedactsATokenWrappedAcrossManyLines(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			name: "three lines",
			in:   "slack-bot-token = xoxb-SYNTHETIC-WRAP-\n00-NOT-\nA-TOKEN\nchannel = alerts",
			want: "slack-bot-token = [redacted]\nchannel = alerts",
		},
		{
			name: "five lines, indented continuations",
			in:   "notifier:\n  slack-bot-token: xoxb-SYNTHETIC-\n    WRAP-\n    00-\n    NOT-\n    A-TOKEN\n  channel: alerts",
			want: "notifier:\n  slack-bot-token: [redacted]\n  channel: alerts",
		},
		{
			name: "three lines, CRLF",
			in:   "Use xoxb-SYNTHETIC-WRAP-\r\n00-NOT-\r\nA-TOKEN\r\nfor the bot.",
			want: "Use [redacted]\r\nfor the bot.",
		},
		{
			name: "joined at underscores and dots",
			in:   "token: ghp_SYNTHETIC_WRAP_\n00_NOT_\nA.TOKEN.\n0000\nnext: x",
			want: "token: [redacted]\nnext: x",
		},
		{
			name: "the last line closed by a bracket",
			in:   "(xoxb-SYNTHETIC-WRAP-\n00-NOT-\nA-TOKEN)\nok",
			want: "([redacted])\nok",
		},
		{
			// After each continuation; blanks after the head are pinned in
			// TestScrubTakesBlanksAfterTheHeadAsItsLinesEnd.
			name: "spaces before a continuation's line end",
			in:   "xoxb-SYNTHETIC-WRAP-\n00-NOT-\t\nA-TOKEN \nok",
			want: "[redacted] \nok",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := Scrub(tc.in, nil)
			if got != tc.want {
				t.Fatalf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
			for _, frag := range []string{"00-NOT", "A-TOKEN", "WRAP", "A.TOKEN", "0000"} {
				if strings.Contains(tc.in, frag) && strings.Contains(got, frag) {
					t.Errorf("Scrub(%q) leaves %q: %q", tc.in, frag, got)
				}
			}
		})
	}
}

// The value stops at the first line that is not one run alone: a line
// holding more than the run, or a run whose line holds a key, is the
// answer's own next line, as for the two-line rule.
func TestScrubStopsAManyLineWrapAtALineThatIsNotOneRun(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			name: "a sentence on the third line",
			in:   "xoxb-SYNTHETIC-WRAP-\n00-NOT-\nRestart the bot.",
			want: "[redacted]\nRestart the bot.",
		},
		{
			name: "a key on the third line",
			in:   "xoxb-SYNTHETIC-WRAP-\n00-NOT-\nchannel: alerts",
			want: "[redacted]\nchannel: alerts",
		},
		{
			name: "a blank line ends it",
			in:   "xoxb-SYNTHETIC-WRAP-\n00-NOT-\n\nwell-\nknown",
			want: "[redacted]\n\nwell-\nknown",
		},
		{
			// The second line ends in no joiner, so the value is complete:
			// the third line is not read.
			name: "a rest ending in no joiner is the last line",
			in:   "xoxb-SYNTHETIC-WRAP-\n00NOTATOKEN\nwell-\nknown",
			want: "[redacted]\nwell-\nknown",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := Scrub(tc.in, nil); got != tc.want {
				t.Fatalf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

// Hyphen-ended prose stacked one word per line after a whole token, or
// after a wrapped value that has already ended, is not a continuation: only
// a value whose head and each later line end in a joiner keeps reading.
func TestScrubKeepsStackedHyphenatedProseAfterAToken(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			name: "after a whole token",
			in:   "token: xoxb-SYNTHETIC-WHOLE-00-NOT-A-TOKEN\nwell-\nknown-\nissue",
			want: "token: [redacted]\nwell-\nknown-\nissue",
		},
		{
			name: "after a key line",
			in:   "channel: alerts\nself-\ncontained-\nsetup",
			want: "channel: alerts\nself-\ncontained-\nsetup",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := Scrub(tc.in, nil); got != tc.want {
				t.Fatalf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

// What the rule may swallow, pinned so a change to it is a decision: after
// a wrapped value, lines that are each one word ending in a joiner, alone on
// their line, are read as more of the value, and so is the lone word after
// them (wrappedTokenNextLine's comment).
func TestScrubSwallowsLoneJoinerWordsAfterAWrappedValue(t *testing.T) {
	for _, tc := range []struct{ name, in, want string }{
		{"after a wrapped value", "xoxb-SYNTHETIC-WRAP-\n00-NOT-\nwell-\nknown\nThe rest of the answer.", "[redacted]\nThe rest of the answer."},
		// A whole token that ends in a joiner is read as a wrap's head.
		{"after a whole token ending in a joiner", "token: xoxb-SYNTHETICWHOLE00NOTATOKEN-\nwell-\nknown-\nissue\nnext", "token: [redacted]\nnext"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := Scrub(tc.in, nil); got != tc.want {
				t.Fatalf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
}

// A line in the chain that is a whole token by its own shape is tracked on
// its own as well as inside the joined value: the first continuation line as
// well as a later one, and the second line of a two-line wrap.
func TestCollectToolResultTracksATokenLineInsideAChain(t *testing.T) {
	for _, tc := range []struct{ name, in, token string }{
		{"a later line", "xoxb-SYNTHETIC-WRAP-\n00-NOT-\nghp_SYNTHETIC0000000000000000\n", "ghp_SYNTHETIC0000000000000000"},
		{"the first continuation line", "xoxb-SYNTHETIC-WRAP-\nghp_SYNTHETIC0000000000000000_\n00-NOT\n", "ghp_SYNTHETIC0000000000000000_"},
		{"the second line of two", "xoxb-SYNTHETIC-WRAP-\nghp_SYNTHETIC0000000000000000\n", "ghp_SYNTHETIC0000000000000000"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var w Seen
			w.CollectToolResult(terminalResult(t, tc.in))
			if !w.Has(tc.token) {
				t.Fatalf("the token on a line of the chain was not tracked on its own; seen holds %q", w.Values())
			}
		})
	}
}

// The seen set gets the whole value joined without its breaks, so a later
// copy of it on one line is redacted too.
func TestCollectToolResultTracksAValueWrappedAcrossManyLines(t *testing.T) {
	var w Seen
	w.CollectToolResult(terminalResult(t, "slack-bot-token: xoxb-SYNTHETIC-WRAP-\n  00-NOT-\n  A-TOKEN\n"))
	if !w.Has("xoxb-SYNTHETIC-WRAP-00-NOT-A-TOKEN") {
		t.Fatalf("the value wrapped across three lines was not tracked joined; seen holds %q", w.Values())
	}
	if got := Scrub("echo xoxb-SYNTHETIC-WRAP-00-NOT-A-TOKEN done", &w); strings.Contains(got, "A-TOKEN") {
		t.Fatalf("a later one-line copy of the joined value was not redacted: %q", got)
	}
}

// Linear time on a capped adversarial answer, read on scrubWrappedTokens
// alone so the other rules' cost cannot hide the growth: a wrapped head
// followed by many lone joiner lines (one long value), and many heads whose
// chain is broken by a line that is not one run (each read and dropped).
// From n to sizeRatio*n lines the cost must grow near linearly; a per-line
// scan of the text's tail, or a value joined by copying, grows by about
// sizeRatio squared. Read the way TestALongLineOfSchemeWordsScrubsInLinearTime
// reads it (#8606): CPU time, not wall time, so time spent waiting for a core
// on a shared runner doesn't count; the short input read on both sides of
// the long one; and a growth just over the bound read again, since
// contention only ever adds time.
func TestScrubAManyLineWrapInLinearTime(t *testing.T) {
	largeInput(t)
	const (
		shortLines  = 16000
		sizeRatio   = 4
		maxGrowth   = 8
		retryGrowth = 12
		maxRounds   = 3
		minReading  = 200 * time.Millisecond
	)
	inputs := map[string]func(n int) string{
		"one value over many lines": func(n int) string {
			var b strings.Builder
			b.WriteString("xoxb-SYNTHETIC-WRAP-\n")
			for i := 0; i < n; i++ {
				b.WriteString("a-\n")
			}
			b.WriteString("end\n")
			return b.String()
		},
		"many heads, each chain broken": func(n int) string {
			var b strings.Builder
			for i := 0; i < n; i++ {
				b.WriteString("xoxb-SYNTHETIC-WRAP-\nb-\nb- x\n")
			}
			return b.String()
		},
	}
	// The CPU time of one scrubWrappedTokens(in), averaged over runs that add
	// up to minReading.
	cost := func(t *testing.T, in string) time.Duration {
		start := processCPUTime(t)
		for runs := 1; ; runs++ {
			scrubWrappedTokens(in, nil)
			if spent := processCPUTime(t) - start; spent >= minReading {
				return spent / time.Duration(runs)
			}
		}
	}
	for name, build := range inputs {
		t.Run(name, func(t *testing.T) {
			short, long := build(shortLines), build(shortLines*sizeRatio)
			scrubWrappedTokens(short, nil)
			var shortCost, longCost time.Duration
			growth := 0.0
			for round := 1; round <= maxRounds; round++ {
				shortBefore := cost(t, short)
				longRead := cost(t, long)
				shortRead := min(shortBefore, cost(t, short))
				if round == 1 {
					shortCost, longCost = shortRead, longRead
				}
				shortCost, longCost = min(shortCost, shortRead), min(longCost, longRead)
				growth = float64(longCost) / float64(shortCost)
				t.Logf("round %d: %s for %d lines, %s for %d; lowest %s and %s, growth %.1fx", round, shortRead, shortLines, longRead, shortLines*sizeRatio, shortCost, longCost, growth)
				if growth <= maxGrowth || growth > retryGrowth {
					break
				}
			}
			if growth > maxGrowth {
				t.Errorf("%d to %d lines cost %.1fx the CPU time (%s, then %s, each the lowest reading): linear is %dx, quadratic %dx, the bound %dx", shortLines, shortLines*sizeRatio, growth, shortCost, longCost, sizeRatio, sizeRatio*sizeRatio, maxGrowth)
			}
		})
	}
}

// Spaces or tabs between a wrapped value's head and its first break are the
// line's end, as they are after each continuation (#9003): the value is
// redacted whole. They don't make a wrap of what isn't one: a next line
// holding more than one run is the answer's own.
func TestScrubTakesBlanksAfterTheHeadAsItsLinesEnd(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{"a space", "token: xoxb-SYNTHETIC-WRAP- \n00-NOT-\nA-TOKEN\nnext: x", "token: [redacted]\nnext: x"},
		{"a tab", "token: xoxb-SYNTHETIC-WRAP-\t\n00-NOT-A-TOKEN\nnext: x", "token: [redacted]\nnext: x"},
		{"spaces and a tab, CRLF", "Use xoxb-SYNTHETIC-WRAP- \t \r\n00-NOT-A-TOKEN\r\nfor the bot.", "Use [redacted]\r\nfor the bot."},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := Scrub(tc.in, nil); got != tc.want {
				t.Fatalf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
		})
	}
	for _, in := range []string{
		"token: xoxb-SYNTHETIC-WRAP- \nnext line of the answer",
		"token: xoxb-SYNTHETIC-WRAP-TAIL0 \nNEXT0",
	} {
		next := in[strings.IndexByte(in, '\n'):]
		if got := Scrub(in, nil); !strings.HasSuffix(got, next) {
			t.Fatalf("Scrub(%q) = %q, want the next line kept", in, got)
		}
	}
}
