package answerscrub

import (
	"math/rand/v2"
	"regexp"
	"sort"
	"strings"
	"testing"
	"time"
)

// collectedFrom is a Seen that read text as one tool result's stdout.
func collectedFrom(t *testing.T, text string) *Seen {
	t.Helper()
	var s Seen
	s.CollectToolResult(stdoutResult(t, text))
	return &s
}

// A tracked value followed by its wrapped rest is replaced whole, as the
// wrap pass replaces the same text when nothing is tracked; the value joined
// on one line is still replaced.
func TestSeenRedactTakesATrackedValuesWrappedRest(t *testing.T) {
	const result = "v: xoxb-SYNTH1-FAKE22-\nVALUE3-\nNOT4A-\nZZ99"
	s := collectedFrom(t, result)
	if !s.Has("xoxb-SYNTH1-FAKE22-") {
		t.Fatalf("the head was not tracked; seen holds %q", s.Values())
	}
	in := "the tool said v: xoxb-SYNTH1-FAKE22-\nVALUE3-\nNOT4A-\nZZ99"
	const want = "the tool said v: [redacted]"
	if got := Scrub(in, &Seen{}); got != want {
		t.Fatalf("untracked: Scrub(%q)\n got %q\nwant %q", in, got, want)
	}
	if got := Scrub(in, s); got != want {
		t.Fatalf("tracked: Scrub(%q)\n got %q\nwant %q", in, got, want)
	}
	if got := Scrub("joined: xoxb-SYNTH1-FAKE22-VALUE3-NOT4A-ZZ99 done", s); got != "joined: [redacted] done" {
		t.Fatalf("the joined value on one line was not redacted: %q", got)
	}
}

// The rest's shapes the wrap pass reads, read the same after a tracked head.
func TestSeenRedactTakesEveryRestShapeTheWrapPassTakes(t *testing.T) {
	for _, tc := range []struct{ name, in, want string }{
		{"two lines", "Use xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN\nchannel = alerts", "Use [redacted]\nchannel = alerts"},
		{"three lines", "slack-bot-token = xoxb-SYNTHETIC-WRAP-\n00-NOT-\nA-TOKEN\nchannel = alerts", "slack-bot-token = [redacted]\nchannel = alerts"},
		{"five lines, indented", "notifier:\n  slack-bot-token: xoxb-SYNTHETIC-\n    WRAP-\n    00-\n    NOT-\n    A-TOKEN\n  channel: alerts", "notifier:\n  slack-bot-token: [redacted]\n  channel: alerts"},
		{"CRLF", "Use xoxb-SYNTHETIC-WRAP-\r\n00-NOT-\r\nA-TOKEN\r\nfor the bot.", "Use [redacted]\r\nfor the bot."},
		{"at the end of the text", "Use xoxb-SYNTHETIC-WRAP-\n00-NOT-\nA-TOKEN", "Use [redacted]"},
		{"closed by a bracket", "(xoxb-SYNTHETIC-WRAP-\n00-NOT-\nA-TOKEN)\nok", "([redacted])\nok"},
		{"closed by a brace", "{token xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN}", "{token [redacted]}"},
		{"joined at underscores and dots", "token: ghp_SYNTHETIC_WRAP_\n00_NOT_\nA.TOKEN.\n0000\nnext: x", "token: [redacted]\nnext: x"},
		{"a head tracked without its trailing dot", "use ya29.SYNTHETIC0123456789abcdef.\nNOTATOKEN0123456789abcdef", "use [redacted]"},
		{"blanks after a rest", "xoxb-SYNTHETIC-WRAP-\n00-NOT-\t\nA-TOKEN \nok", "[redacted] \nok"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := collectedFrom(t, tc.in)
			if got := Scrub(tc.in, &Seen{}); got != tc.want {
				t.Fatalf("untracked: Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
			}
			if got := Scrub("the tool said "+tc.in, s); got != "the tool said "+tc.want {
				t.Fatalf("tracked: Scrub(%q)\n got %q\nwant %q", tc.in, got, "the tool said "+tc.want)
			}
		})
	}
}

// A line that is not a wrapped rest by the wrap pass's rule stops the rest,
// and is kept as the untracked path keeps it.
func TestSeenRedactStopsTheRestWhereTheWrapPassStops(t *testing.T) {
	for _, tc := range []struct{ name, in, want string }{
		{"a key line", "token: AIzaSyD-SYNTHETIC0123456789abcdefghij_\npassword: x", "token: [redacted]\npassword: [redacted]"},
		{"a key line after a rest", "xoxb-SYNTHETIC-WRAP-\n00-NOT-\nchannel: alerts", "[redacted]\nchannel: alerts"},
		{"a sentence", "Token: AIzaSyD-SYNTHETIC0123456789abcdefghi-\nRestart the pod afterwards.", "Token: [redacted]\nRestart the pod afterwards."},
		{"a sentence after a rest", "xoxb-SYNTHETIC-WRAP-\n00-NOT-\nRestart the bot.", "[redacted]\nRestart the bot."},
		{"a quoted value", "the value \"xoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN\" is set", "the value \"[redacted]\n00-NOT-A-TOKEN\" is set"},
		{"a run after a bracket", "token: AIzaSyD-SYNTHETIC0123456789abcdefghij_\npassword]: hunter2-synthetic", "token: [redacted]\npassword]: hunter2-synthetic"},
		{"a blank line", "xoxb-SYNTHETIC-WRAP-\n00-NOT-\n\nwell-\nknown", "[redacted]\n\nwell-\nknown"},
		{"a rest ending in no joiner", "xoxb-SYNTHETIC-WRAP-\n00NOTATOKEN\nwell-\nknown", "[redacted]\nwell-\nknown"},
		{"blanks after the head", "xoxb-SYNTHETIC-WRAP- \n00NOTATOKEN\nok", "[redacted] \n00NOTATOKEN\nok"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := collectedFrom(t, tc.in)
			untracked := Scrub(tc.in, &Seen{})
			if untracked != tc.want {
				t.Fatalf("untracked: Scrub(%q)\n got %q\nwant %q", tc.in, untracked, tc.want)
			}
			if got := Scrub(tc.in, s); got != untracked {
				t.Fatalf("tracked: Scrub(%q)\n got %q\nwant %q (the untracked path's)", tc.in, got, untracked)
			}
		})
	}
}

// seenWrapCorpus is the wrap pass's own test inputs (wrap_test.go,
// wrap_multiline_test.go, wrap_scheme_test.go's token-shaped ones) and
// generated wraps: heads by joiner, line counts, indents, line breaks and
// what follows the value.
func seenWrapCorpus() []string {
	corpus := []string{
		"slack-bot-token = xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN\nchannel = alerts",
		"notifier:\n  slack-bot-token: xoxb-SYNTHETIC-WRAP-\n    00-NOT-A-TOKEN\n  channel: alerts",
		"data:\n  slack-bot-token: xoxb-SYNTHETIC-WRAP-\n    00-NOT-A-TOKEN\n  channel: alerts",
		"Use xoxb-SYNTHETIC-WRAP-\r\n00-NOT-A-TOKEN\r\nfor the bot.",
		"bot: xoxb-SYNTHETIC-WHOLE-00-NOT-A-TOKEN\nxoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN",
		"xoxb-SYNTHETIC-ONE-\n00-NOT-A-TOKEN\nxoxb-SYNTHETIC-TWO-\n00-NOT-A-TOKEN",
		"the bot [xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN] is set",
		"(token xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN)",
		"<token xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN>",
		"slack-bot-token = xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN \t\nchannel = #alerts",
		"use xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN ",
		"use ya29.SYNTHETIC0123456789abcdef.\nNOTATOKEN0123456789abcdef",
		"bearer ya29.SYNTHETIC0123456789abcdef.\nNOTATOKEN0123456789abcdef",
		"Authorization: Bearer xoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN",
		"token github_pat_11SYNTHETIC0123_\nabcdefghijklmnopQRSTUV",
		"token: xoxb-SYNTHETIC-WRAP-\n- restart the notifier",
		"token: xoxb-SYNTHETIC-WRAP-\n\nRestart the notifier.",
		"token: AIzaSyD-SYNTHETIC0123456789abcdefghij_\npassword: hunter2-synthetic",
		"GOOGLE_API_KEY=AIzaSyD-SYNTHETIC0123456789abcdefghij_\nDB_PASSWORD=hunter2-synthetic",
		"Token: AIzaSyD-SYNTHETIC0123456789abcdefghi-\nRestart the pod afterwards.",
		"key AIzaSyD-SYNTHETIC0123456789abcdefghij_\nhttps://console.example.test/keys",
		"AIzaSyD-SYNTHETIC0123456789abcdefghij_\nkubectl get pods",
		"Token: AIzaSyD-SYNTHETIC0123456789abcdefghi-\nnode-1 is affected.",
		"Your token is ya29.a0SyntheticAccessToken0123.\nAfterwards, restart.",
		"Use ya29.a0SyntheticAccessToken0123.\n2. Restart the pod.",
		"token: xoxb-SYNTHETIC-WRAP-",
		"token: AIzaSyD-SYNTHETIC0123456789abcdefghij_\npassword]: hunter2-synthetic",
		"the value \"xoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN\" is set",
		"use `xoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN` here",
		"Use sk-SYNTHETIC0123456789abcdef-\npassword\nis hunter2-synthetic",
		"Use sk-SYNTHETIC0123456789abcdef-\ndb.password\nis hunter2-synthetic",
		"Use xoxb-SYNTHETIC-WRAPPED-\n00NOTATOKEN\npassword is hunter2-synthetic",
		"slack-bot-token = xoxb-SYNTHETIC-WRAP-\n00-NOT-\nA-TOKEN\nchannel = alerts",
		"notifier:\n  slack-bot-token: xoxb-SYNTHETIC-\n    WRAP-\n    00-\n    NOT-\n    A-TOKEN\n  channel: alerts",
		"Use xoxb-SYNTHETIC-WRAP-\r\n00-NOT-\r\nA-TOKEN\r\nfor the bot.",
		"token: ghp_SYNTHETIC_WRAP_\n00_NOT_\nA.TOKEN.\n0000\nnext: x",
		"(xoxb-SYNTHETIC-WRAP-\n00-NOT-\nA-TOKEN)\nok",
		"xoxb-SYNTHETIC-WRAP-\n00-NOT-\t\nA-TOKEN \nok",
		"xoxb-SYNTHETIC-WRAP-\n00-NOT-\nRestart the bot.",
		"xoxb-SYNTHETIC-WRAP-\n00-NOT-\nchannel: alerts",
		"xoxb-SYNTHETIC-WRAP-\n00-NOT-\n\nwell-\nknown",
		"xoxb-SYNTHETIC-WRAP-\n00NOTATOKEN\nwell-\nknown",
		"token: xoxb-SYNTHETIC-WHOLE-00-NOT-A-TOKEN\nwell-\nknown-\nissue",
		"xoxb-SYNTHETIC-WRAP-\n00-NOT-\nwell-\nknown\nThe rest of the answer.",
		"token: xoxb-SYNTHETICWHOLE00NOTATOKEN-\nwell-\nknown-\nissue\nnext",
		"xoxb-SYNTHETIC-WRAP-\n00-NOT-\nghp_SYNTHETIC0000000000000000\n",
		"xoxb-SYNTHETIC-WRAP-\nghp_SYNTHETIC0000000000000000_\n00-NOT\n",
		"Authorization: Bearer synthetic-wrap-\nNOT-A-\nTOKEN0000\nnext",
	}
	heads := []string{"xoxb-SYNTH1-FAKE22-", "ghp_SYNTHETIC0FAKE_", "ya29.SYNTHETICNOTA.", "AIzaSyD-SYNTHETIC0123456789abcdefghij_"}
	leads := []string{"v: ", "token = ", "", "  key: ", "(", "use "}
	ends := []string{"", "\n", "\nchannel: alerts", "\nRestart the bot.", ")\nok", " \nok", "\n\nnext-\nline", "\npassword: hunter2-synthetic"}
	for _, head := range heads {
		for _, lead := range leads {
			for _, nl := range []string{"\n", "\r\n"} {
				for _, indent := range []string{"", "  ", "\t"} {
					for lines := 1; lines <= 5; lines++ {
						for _, end := range ends {
							var b strings.Builder
							b.WriteString(lead + head)
							for i := 1; i <= lines; i++ {
								b.WriteString(nl + indent)
								if i < lines {
									b.WriteString("NOT" + strings.Repeat("A", i) + "-")
								} else {
									b.WriteString("FAKE9Z")
								}
							}
							b.WriteString(strings.ReplaceAll(end, "\n", nl))
							corpus = append(corpus, b.String())
						}
					}
				}
			}
		}
	}
	return corpus
}

var seenWrapRunPattern = regexp.MustCompile(`[A-Za-z0-9][A-Za-z0-9_.-]*`)

// Differential: with the text collected as a tool result, an answer quoting
// it keeps no run of it that the answer loses when nothing is tracked. The
// tracked path may redact more, never less.
//
// The whole corpus runs in a plain build; under -race every 7th case does,
// as the package's other corpus tests do.
func TestSeenRedactNeverKeepsMoreThanTheUntrackedPath(t *testing.T) {
	corpus := seenWrapCorpus()
	stride := 1
	if raceEnabled {
		stride = 7
	}
	ran, failed := 0, 0
	for i := 0; i < len(corpus); i += stride {
		text := corpus[i]
		ran++
		s := collectedFrom(t, text)
		answer := "the tool said: " + text
		tracked, untracked := Scrub(answer, s), Scrub(answer, &Seen{})
		for _, run := range seenWrapRunPattern.FindAllString(text, -1) {
			if !strings.Contains(untracked, run) && strings.Contains(tracked, run) {
				failed++
				if failed <= 10 {
					t.Errorf("Scrub(%q) keeps %q with the text tracked, not without:\n tracked   %q\n untracked %q", answer, run, tracked, untracked)
				}
				break
			}
		}
	}
	if failed > 0 {
		t.Errorf("%d of %d cases keep more with the text tracked", failed, ran)
	}
	t.Logf("%d of %d cases run", ran, len(corpus))
}

// Redact's marker, overlap and longest-first behaviour, unchanged by the
// rest rule: values that do not end in a joiner, adjacent and overlapping
// matches, a value inside a taken rest, NUL bytes in the text.
func TestSeenRedactKeepsItsMatchRules(t *testing.T) {
	var s Seen
	gen := s.newGen()
	for _, v := range []string{"SYNTHVALUE01", "SYNTHVALUE01-LONGER", "FAKEVAL-NOTA-", "NOT4A-INNER9"} {
		s.addPlain(v, true, gen)
	}
	for _, tc := range []struct{ in, want string }{
		{"a SYNTHVALUE01 b", "a [redacted] b"},
		{"a SYNTHVALUE01-LONGER b", "a [redacted] b"},
		{"SYNTHVALUE01SYNTHVALUE01", "[redacted][redacted]"},
		{"x SYNTHVALUE01\nREST0 y", "x [redacted]\nREST0 y"},
		{"x FAKEVAL-NOTA-\nREST0\ny", "x [redacted]\ny"},
		{"x FAKEVAL-NOTA- \nREST0\ny", "x [redacted] \nREST0\ny"},
		{"x FAKEVAL-NOTA-\nNOT4A-INNER9\ny", "x [redacted]\ny"},
		{"x FAKEVAL-NOTA-\nAB-\nNOT4A-INNER9 tail\ny", "x [redacted]\n[redacted] tail\ny"},
		{"\x00\x00 SYNTHVALUE01 \x00\x02 FAKEVAL-NOTA-\nR0\x00", "\x00\x00 [redacted] \x00\x02 [redacted]\nR0\x00"},
		{"\x00\x00 SYNTHVALUE01 \x00\x02 FAKEVAL-NOTA-\nR0", "\x00\x00 [redacted] \x00\x02 [redacted]"},
		{"[redacted] FAKEVAL-NOTA-", "[redacted] [redacted]"},
		{"x SYNTHVALUE01.\nREST0\ny", "x [redacted]\ny"},
		{"x SYNTHVALUE01-_.\nREST0\ny", "x [redacted]\ny"},
		{"x SYNTHVALUE01. done", "x [redacted]. done"},
		{"x SYNTHVALUE01.\nRestart it.", "x [redacted].\nRestart it."},
		{"nothing tracked here", "nothing tracked here"},
	} {
		if got := s.Redact(tc.in); got != tc.want {
			t.Errorf("Redact(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// Linear time: a tracked head followed by many rest lines (one long value),
// many matches inside one long run of joiners, and many tracked heads whose
// rest is broken by a line that is not one run.
// Read as TestScrubAManyLineWrapInLinearTime reads scrubWrappedTokens: CPU
// time, the lowest of several readings, a growth just over the bound read
// again.
func TestSeenRedactReadsRestsInLinearTime(t *testing.T) {
	const (
		shortLines  = 16000
		sizeRatio   = 4
		maxGrowth   = 8
		retryGrowth = 12
		maxRounds   = 3
		minReading  = 200 * time.Millisecond
	)
	var s Seen
	gen := s.newGen()
	s.addPlain("xoxb-SYNTHETIC-WRAP-", true, gen)
	s.addPlain("--------", true, gen)
	s.addPlain("SYNTHV0001", true, gen)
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
		// Each match inside the run is followed by the rest of the run,
		// then no rest.
		"one long run of joiners": func(n int) string {
			return strings.Repeat("--------", n) + " end\n"
		},
		// A NUL run as long as the text's matches, then many short ones.
		"a long NUL run and many short matches": func(n int) string {
			return strings.Repeat("\x00", 4*n) + strings.Repeat("SYNTHV0001 ", n)
		},
		"many heads, each rest broken": func(n int) string {
			var b strings.Builder
			for i := 0; i < n; i++ {
				b.WriteString("xoxb-SYNTHETIC-WRAP-\nb-\nb- x\n")
			}
			return b.String()
		},
	}
	cost := func(t *testing.T, in string) time.Duration {
		start := processCPUTime(t)
		for runs := 1; ; runs++ {
			s.Redact(in)
			if spent := processCPUTime(t) - start; spent >= minReading {
				return spent / time.Duration(runs)
			}
		}
	}
	for name, build := range inputs {
		t.Run(name, func(t *testing.T) {
			short, long := build(shortLines), build(shortLines*sizeRatio)
			if got := s.Redact(short); strings.Contains(got, "xoxb-") || strings.Contains(got, "--------") || strings.Contains(got, "SYNTHV0001") {
				t.Fatalf("the head was kept: %.80q", got)
			}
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
				t.Errorf("%d to %d lines cost %.1fx the CPU time (%s, then %s): linear is %dx, quadratic %dx, the bound %dx", shortLines, shortLines*sizeRatio, growth, shortCost, longCost, sizeRatio, sizeRatio*sizeRatio, maxGrowth)
			}
		})
	}
}

// The output of Redact is the text's own bytes and one marker per match: a
// long NUL run and thousands of short matches give an output as long as the
// input when each value is as long as the marker.
func TestSeenRedactOutputIsTheTextsSize(t *testing.T) {
	var s Seen
	s.addPlain("SYNTHV0001", true, s.newGen())
	if len("SYNTHV0001") != len(Redacted) {
		t.Fatal("the value must be the marker's length")
	}
	in := strings.Repeat("\x00", 64<<10) + strings.Repeat("SYNTHV0001 ", 4000)
	got := s.Redact(in)
	if len(got) != len(in) {
		t.Fatalf("output is %d bytes for %d of input", len(got), len(in))
	}
	if strings.Contains(got, "SYNTHV0001") || strings.Count(got, Redacted) != 4000 {
		t.Fatalf("want 4000 markers and no value; got %d markers", strings.Count(got, Redacted))
	}
}

// replaceEachMatch is Redact's matching alone, without the rest rule.
func replaceEachMatch(text string, vals []string) string {
	var sb strings.Builder
	last := 0
	newValueTrie(vals).eachMatch(text, func(start, end int) {
		sb.WriteString(text[last:start])
		sb.WriteString(Redacted)
		last = end
	})
	sb.WriteString(text[last:])
	return sb.String()
}

// The matcher replaces what strings.NewReplacer replaces with the values
// ordered longest first, which Redact used before the rest rule: random
// texts and value sets, seeded, with values that overlap, are prefixes of
// one another or repeat, NUL bytes, joiners, line breaks and multibyte
// UTF-8; some sets hold only single bytes (the replacer's byte path).
func TestValueTrieMatchesStringsReplacer(t *testing.T) {
	pieces := []string{"a", "b", "ab", "-", "_", ".", "\x00", "\n", "\u00e9", "\u6f22", "\xe6"}
	r := rand.New(rand.NewPCG(8, 9))
	word := func(maxPieces int) string {
		var b strings.Builder
		for n := 1 + r.IntN(maxPieces); n > 0; n-- {
			b.WriteString(pieces[r.IntN(len(pieces))])
		}
		return b.String()
	}
	runs := 20000
	if raceEnabled {
		runs /= 7
	}
	for i := 0; i < runs; i++ {
		var vals []string
		singleBytes := i%10 == 0
		for n := 1 + r.IntN(8); n > 0; n-- {
			v := word(5)
			if singleBytes {
				v = v[:1]
			} else if len(vals) > 0 && r.IntN(3) == 0 {
				// A prefix, or an extension, of a value already in the set.
				prev := vals[r.IntN(len(vals))]
				if r.IntN(2) == 0 {
					v = prev[:1+r.IntN(len(prev))]
				} else {
					v = prev + v
				}
			}
			vals = append(vals, v)
		}
		text := word(40)
		sorted := append([]string(nil), vals...)
		sort.SliceStable(sorted, func(i, j int) bool { return len(sorted[i]) > len(sorted[j]) })
		pairs := make([]string, 0, 2*len(sorted))
		for _, v := range sorted {
			pairs = append(pairs, v, Redacted)
		}
		want := strings.NewReplacer(pairs...).Replace(text)
		if got := replaceEachMatch(text, vals); got != want {
			t.Fatalf("values %q, text %q:\n got %q\nwant %q", vals, text, got, want)
		}
	}
}
