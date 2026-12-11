package answerscrub

import (
	"strings"
	"testing"
	"time"
)

var (
	overlapJWT   = "eyJ" + strings.Repeat("R", 20) + "." + strings.Repeat("P", 20) + "." + strings.Repeat("S", 20)
	overlapShort = "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".CC-"
	overlapThird = "-eyJ" + strings.Repeat("X", 12) + "." + strings.Repeat("Y", 12) + "." + strings.Repeat("Z", 12)
	overlapHead  = "eyJ" + strings.Repeat("R", 12) + "." + strings.Repeat("P", 12)
)

// A JWT that starts inside an earlier JWT match's last part and runs on
// past it is redacted through to its end, untracked and tracked.
func TestJWTOverlapRedactedThrough(t *testing.T) {
	for _, in := range []string{
		"x " + overlapShort + overlapJWT + " end",
		"x " + overlapShort + overlapShort + overlapJWT + " end",
		"x " + overlapShort + overlapHead + overlapThird + " end",
		"x eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".CC_" + overlapJWT + " end",
		"x eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".CCQ" + overlapJWT + " end",
	} {
		if got, want := Scrub(in, nil), "x "+Redacted+" end"; got != want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", in, got, want)
		}
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		if got, want := Scrub("said "+in, &s), "said x "+Redacted+" end"; got != want {
			t.Errorf("tracked Scrub(%q)\n got %q\nwant %q", in, got, want)
		}
		if !s.Has(overlapJWT) && strings.Contains(in, overlapJWT) {
			t.Errorf("the seen set does not hold the joined JWT from %q", in)
		}
	}
}

// The joined JWT goes to sink on its own, so a later answer that repeats
// it alone stays redacted.
func TestJWTOverlapJoinedJWTGoesToSink(t *testing.T) {
	var got []string
	scrubJWTOverlaps("x "+overlapShort+overlapJWT+" end", func(v string) { got = append(got, v) })
	found := false
	for _, v := range got {
		found = found || v == overlapJWT
	}
	if !found {
		t.Errorf("sink got %q, want it to hold %q", got, overlapJWT)
	}
}

// A JWT start that ends inside the match, or one that is no JWT, leaves the
// match to token-prefix: the output is main's.
func TestJWTOverlapNoJoinedJWTLeavesTheMatch(t *testing.T) {
	for _, in := range []string{
		"x " + overlapShort + "eyJtail end",
		"x eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".CCeyJ" + strings.Repeat("D", 12) + " end",
		"x " + overlapJWT + " end",
		"x " + overlapJWT + " and " + overlapJWT + " end",
	} {
		if got := scrubJWTOverlaps(in, nil); got != in {
			t.Errorf("scrubJWTOverlaps(%q) = %q, want it unchanged", in, got)
		}
	}
}

func TestJWTOverlapIdempotent(t *testing.T) {
	for _, in := range []string{
		"x " + overlapShort + overlapJWT + " end",
		"x " + overlapShort + overlapHead + overlapThird + "password=hunter2SYNTH end",
	} {
		once := Scrub(in, nil)
		if twice := Scrub(once, nil); twice != once {
			t.Errorf("Scrub is not idempotent on %q:\n once %q\ntwice %q", in, once, twice)
		}
	}
}

// Chained and repeated starts cost time in proportion to the text.
func TestJWTOverlapLinear(t *testing.T) {
	short := "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".eyJ"
	for _, in := range []string{
		strings.Repeat(overlapShort, 50_000) + "end",
		strings.Repeat("x "+overlapShort+overlapJWT+" ", 20_000) + strings.Repeat("y", 200_000),
		strings.Repeat("x "+overlapShort+overlapJWT+"ya29", 20_000),
		strings.Repeat(short, 50_000) + "end",
		"eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + "." + strings.Repeat("eyJ", 300_000),
		"eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + "." + strings.Repeat("eyJ"+strings.Repeat("C", 12)+".", 50_000),
	} {
		start := time.Now()
		scrubJWTOverlaps(in, nil)
		if d := time.Since(start); d > 5*time.Second {
			t.Errorf("scrubJWTOverlaps took %v on %d bytes", d, len(in))
		}
	}
}

// A JWT starting in the match's own middle part does not extend it: a
// JWT's middle part starts with "eyJ" too, and a "." and a word after the
// JWT ("….backup") would read as one more part if starts there counted, so
// the word stays. (Inside a joined JWT, starts in its middle part do count:
// the run is already one value there.)
func TestJWTOverlapMiddlePartStartDoesNotExtend(t *testing.T) {
	jwt := "eyJ" + strings.Repeat("h", 12) + ".eyJ" + strings.Repeat("p", 12) + "." + strings.Repeat("s", 12)
	in := "saved " + jwt + ".backup here"
	if got, want := Scrub(in, nil), "saved "+Redacted+".backup here"; got != want {
		t.Errorf("Scrub(%q)\n got %q\nwant %q", in, got, want)
	}
}

// otherTokenPattern is the token pattern without its JWT alternative.
func TestJWTOverlapOtherTokenPatternHasNoJWT(t *testing.T) {
	if p := otherTokenPattern.String(); strings.Contains(p, "eyJ") || len(p) >= len(inlineTokenValuePattern.String()) {
		t.Errorf("otherTokenPattern still holds the JWT alternative: %s", p)
	}
}

// A joined JWT run is cut back where a later rule reads: a credential key
// or a URL scheme glued on before its separator, or another token that
// starts inside it and runs past it. The value or token is then redacted,
// untracked and tracked, as on main.
func TestJWTOverlapStopsWhereALaterRuleReads(t *testing.T) {
	head := "eyJ" + strings.Repeat("H", 12) + "." + strings.Repeat("P", 12) + "."
	sig := "eyJ" + strings.Repeat("R", 20) + "." + strings.Repeat("P", 20) + "." + strings.Repeat("S", 8)
	for _, tc := range []struct{ in, gone string }{
		{"x " + overlapShort + head + "password=hunter2SYNTHvalue end", "hunter2SYNTHvalue"},
		{"x " + overlapShort + head + "https://user:hunter2SYNTHvalue@db.example/x end", "hunter2SYNTHvalue"},
		{"x " + overlapShort + head + "token: hunter2SYNTHvalue end", "hunter2SYNTHvalue"},
		{"x " + overlapShort + sig + "ya29.abcdefghijklmnopqrst end", "abcdefghijklmnopqrst"},
		{"x " + overlapShort + sig + "1//0abcdefghijklmnopqrstuv end", "abcdefghijklmnopqrstuv"},
	} {
		un := Scrub(tc.in, nil)
		var s Seen
		s.CollectToolResult(stdoutResult(t, tc.in))
		tr := Scrub("said "+tc.in, &s)
		// A later answer repeating the joined JWT and what follows it alone:
		// the tracked JWT stops where the run stopped.
		alone := Scrub("again "+strings.TrimPrefix(tc.in, "x "+overlapShort), &s)
		for _, out := range []string{un, tr, alone} {
			if strings.Contains(out, tc.gone) || strings.Contains(out, strings.Repeat("P", 12)) {
				t.Errorf("Scrub(%q) = %q, keeps %q or a JWT part", tc.in, out, tc.gone)
			}
		}
	}
}
