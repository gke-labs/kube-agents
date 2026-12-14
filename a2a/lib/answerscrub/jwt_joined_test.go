package answerscrub

import (
	"strings"
	"testing"
	"time"
)

var (
	joinedJWT   = "eyJ" + strings.Repeat("R", 20) + "." + strings.Repeat("P", 20) + "." + strings.Repeat("S", 20)
	joinedShort = "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".CC-"
	joinedHead  = "eyJ" + strings.Repeat("H", 12) + "." + strings.Repeat("M", 12) + "."
	joinedSig   = "eyJ" + strings.Repeat("R", 20) + "." + strings.Repeat("P", 20) + "." + strings.Repeat("S", 8)
)

// scrubBoth returns the untracked output and the tracked output (the text
// collected as a tool result first), the "said " prefix taken off.
func scrubBoth(t *testing.T, in string) (string, string) {
	t.Helper()
	var s Seen
	s.CollectToolResult(stdoutResult(t, in))
	return Scrub(in, nil), strings.TrimPrefix(Scrub("said "+in, &s), "said ")
}

// No part of a JWT joined onto a token match stays in the output,
// untracked or tracked.
func TestJWTJoinedPartsRedacted(t *testing.T) {
	third := "-eyJ" + strings.Repeat("X", 12) + "." + strings.Repeat("Y", 12) + "." + strings.Repeat("Z", 12)
	for _, in := range []string{
		"x " + joinedShort + joinedJWT + " end",
		"x " + joinedShort + joinedShort + joinedJWT + " end",
		"x " + joinedShort + "eyJ" + strings.Repeat("R", 12) + "." + strings.Repeat("P", 12) + third + " end",
		"x eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".CC_" + joinedJWT + " end",
		"x ghp_abcdefghijklmnopqrst" + joinedJWT + " end",
		"x npm_abcdefghijklmnopqrstuvwx" + joinedJWT + " end",
	} {
		un, tr := scrubBoth(t, in)
		for _, out := range []string{un, tr} {
			for _, part := range []string{strings.Repeat("P", 12), strings.Repeat("S", 12), strings.Repeat("Y", 12), strings.Repeat("Z", 12)} {
				if strings.Contains(out, part) {
					t.Errorf("Scrub(%q) = %q, keeps %q", in, out, part)
				}
			}
		}
	}
}

// What follows a joined run, and what the later rules read in it, is read
// as on main: the value after a glued key, in any spelling the key-value,
// prose and URL rules read, is redacted, and so is a token inside a part.
func TestJWTJoinedKeepsWhatLaterRulesRedact(t *testing.T) {
	j1 := "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".Q"
	j2h := "eyJ" + strings.Repeat("C", 12) + "."
	for _, in := range []string{
		"x " + joinedShort + joinedHead + "password=hunter2SYNTHvalue end",
		"x " + joinedShort + joinedHead + "Password : hunter2SYNTHvalue end",
		`"` + joinedShort + joinedHead + `password": "hunter2SYNTHvalue"`,
		`"` + joinedShort + joinedHead + `password\": \"hunter2SYNTHvalue\"`,
		"x " + joinedShort + joinedHead + "Password (decoded): hunter2SYNTHvalue end",
		"x " + joinedShort + joinedHead + "Password -> hunter2SYNTHvalue end",
		"x " + joinedShort + joinedSig + "-password is hunter2SYNTHvalue end",
		"x " + joinedShort + joinedSig + "s3://AKIDSYNTH:hunter2SYNTHvalue@bucket/x end",
		"x " + joinedShort + joinedSig + "https://u:hunter2SYNTHvalue@db/x end",
		"x " + joinedShort + joinedSig + "ya29.hunter2SYNTHvalueabcd end",
		"x " + j1 + j2h + "GGGGGGGGGG_password.SIGab=hunter2SYNTHvalue end",
		"x " + j1 + j2h + "MIDDLEclient_secret.SIGabcde: hunter2SYNTHvalue end",
		"x " + j1 + j2h + "DDDDAKIAQQQQQQQQQQQQQQzz.SIGabcde=hunter2SYNTHvalue end",
		"kind: Secret\nstringData:\n  " + j1 + j2h + "DDDDDDDDDDDD.SIGsynth99: hunter2SYNTHvalue\n",
	} {
		un, tr := scrubBoth(t, in)
		for _, out := range []string{un, tr} {
			if strings.Contains(out, "hunter2SYNTHvalue") || strings.Contains(out, "MMMMMMMMMMMM") {
				t.Errorf("Scrub(%q) = %q, keeps the value or a JWT part", in, out)
			}
		}
	}
}

// A part split by a token the rules redact inside it leaves no piece by the
// marker.
func TestJWTJoinedPieceOfASplitPartRedacted(t *testing.T) {
	j1 := "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".Q"
	j2h := "eyJ" + strings.Repeat("C", 12) + "."
	for _, in := range []string{
		// A token inside the middle part leaves a head piece before its marker.
		"x " + j1 + j2h + "DDDDAKIAQQQQQQQQQQQQQQlowertailsynth.SIGNATUREsynth9 end",
		// A token at the middle part's start leaves a tail piece after it.
		"x " + j1 + j2h + "AKIAQQQQQQQQQQQQQQlowertailsynth.SIGNATUREsynth9 end",
		// A token inside the last part leaves a tail piece no rule takes.
		"x " + j1 + j2h + "MMMMMMMMMMMM.SIGNATUREAKIAQQQQQQQQQQQQQQ-zz end",
	} {
		un, tr := scrubBoth(t, in)
		for _, out := range []string{un, tr} {
			if strings.Contains(out, "DDDD") || strings.Contains(out, "lowertail") || strings.Contains(out, "SIGNATURE") || strings.Contains(out, "-zz") {
				t.Errorf("Scrub(%q) = %q, keeps a piece of a part", in, out)
			}
		}
	}
}

// A JWT that stands alone, or two separated by a blank, is left to the rules
// as on main; a word after a JWT stays.
func TestJWTJoinedLeavesTheRest(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"x " + joinedJWT + " end", "x " + Redacted + " end"},
		{"x " + joinedJWT + " and " + joinedJWT + " end", "x " + Redacted + " and " + Redacted + " end"},
		{"saved eyJ" + strings.Repeat("h", 12) + ".eyJ" + strings.Repeat("p", 12) + "." + strings.Repeat("s", 12) + ".backup here", ""},
	} {
		got := Scrub(tc.in, nil)
		if tc.want != "" && got != tc.want {
			t.Errorf("Scrub(%q) = %q, want %q", tc.in, got, tc.want)
		}
		if !strings.Contains(got, "backup") && strings.Contains(tc.in, "backup") {
			t.Errorf("Scrub(%q) = %q, the word after the JWT is gone", tc.in, got)
		}
	}
	if parts := jwtJoinedParts("x " + joinedJWT + " end"); parts != nil {
		t.Errorf("jwtJoinedParts found %q in a lone JWT", parts)
	}
}

// A run's tracked values are main's; a later answer repeating a joined JWT
// alone is redacted whole.
func TestJWTJoinedTrackedRepeat(t *testing.T) {
	var s Seen
	s.CollectToolResult(stdoutResult(t, "x "+joinedShort+joinedJWT+" end"))
	for _, answer := range []string{"the second one was " + joinedJWT + " ok", "jwt=" + joinedJWT} {
		if out := Scrub(answer, &s); strings.Contains(out, strings.Repeat("P", 20)) || strings.Contains(out, strings.Repeat("S", 20)) {
			t.Errorf("a later answer repeating the joined JWT keeps a part: %q", out)
		}
	}
}

func TestJWTJoinedIdempotent(t *testing.T) {
	for _, in := range []string{
		"x " + joinedShort + joinedJWT + " end",
		"x " + joinedShort + joinedHead + "password=hunter2SYNTH end",
		"x ghp_abcdefghijklmnopqrst" + joinedJWT + " end",
		// The last part takes a scheme word; with it gone, a value after it
		// is read as a marker's.
		"x eyJA-AAzQxxxQ.x_9_-z__xAbxxx._A_-eyJAA_-Q_b_bb-.z-A-zQQAQQz.zQz--Bearer eyJ_x-9bbQ-_.-Qb_bxzzAzbzz.zAAQ\"eyJz9Q9Qxbzxb.z_xAQA99xb-x.9 end",
	} {
		once := Scrub(in, nil)
		if twice := Scrub(once, nil); twice != once {
			t.Errorf("Scrub is not idempotent on %q:\n once %q\ntwice %q", in, once, twice)
		}
	}
}

// Chained and repeated starts cost time in proportion to the text: four
// times the input takes well under sixteen times as long. The bound is a
// ratio, not a wall clock, so a slow or -race run does not fail it.
func TestJWTJoinedLinear(t *testing.T) {
	largeInput(t)
	short := "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".eyJ"
	shapes := map[string]func(n int) string{
		"repeated short": func(n int) string { return strings.Repeat(joinedShort, n) + "end" },
		"chained":        func(n int) string { return strings.Repeat(short, n) + "end" },
		"many runs": func(n int) string {
			return strings.Repeat("x "+joinedShort+joinedJWT+" ", n) + strings.Repeat("y", 10*n)
		},
		"starts": func(n int) string {
			return "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + "." + strings.Repeat("eyJ", 6*n)
		},
		"failed parts": func(n int) string {
			return "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + "." + strings.Repeat("eyJ"+strings.Repeat("C", 12)+".", n)
		},
		"markers and pieces": func(n int) string {
			return strings.Repeat("x "+joinedShort+"eyJ"+strings.Repeat("C", 12)+".DDDDAKIAQQQQQQQQQQQQQQzz.SIGabcde ", n)
		},
	}
	// The rules themselves are main's; this times what the change adds: the
	// read of the joined parts and the last step, on text with markers in
	// it.
	best := func(in string) time.Duration {
		d := time.Duration(1 << 62)
		marked := strings.ReplaceAll(in, "AKIA", Redacted)
		for range 3 {
			start := time.Now()
			redactJWTJoinedParts(marked, jwtJoinedParts(in))
			d = min(d, time.Since(start))
		}
		return d
	}
	const n = 5_000
	for name, shape := range shapes {
		small, large := best(shape(n)), best(shape(4*n))
		if large > 10*small+20*time.Millisecond {
			t.Errorf("%s: %v at %d, %v at 4x: not linear", name, small, n, large)
		}
	}
}

// A token whose alphabet stops inside a JWT's first part leaves the read
// past the match's end; it stops there, on any input.
func TestJWTJoinedReadStaysInBounds(t *testing.T) {
	for _, in := range []string{
		"ghp_aaaaaaaaaaaaeyJa-b",
		"npm_aaaaaaaaaaaaaaaaaaaaeyJa_b",
		"x ghp_aaaaaaaaaaaaeyJa-bbbbbbbbbbbb.cccccccccccc.dddddd ghp_aaaaaaaaaaaaeyJa-b end",
		"AKIAAAAAAAAAAAAAeyJb_" + strings.Repeat("c", 30) + "." + strings.Repeat("d", 12) + "." + strings.Repeat("e", 8),
	} {
		_ = Scrub(in, nil)
		_ = jwtJoinedParts(in)
	}
}

// The pieces of a part by a marker go into it: a run that starts a part
// before a marker, and one that ends a part after it. A part that is also a
// piece of the marker's word leaves the marker whole, and a short part is
// not redacted inside an ordinary word.
func TestJWTJoinedPartPiecesAndMarkers(t *testing.T) {
	for _, tc := range []struct {
		in    string
		parts []string
		want  string
	}{
		{"x HEAD" + Redacted + " end", []string{"HEADPIECEtail"}, "x " + Redacted + " end"},
		{"x " + Redacted + "-zz end", []string{"SIGNAQQQQ-zz"}, "x " + Redacted + " end"},
		{"x " + Redacted + ".abc end", []string{"redacted", "abcdefghij"}, "x " + Redacted + ".abc end"},
		{"The information and configuration " + Redacted, []string{"ation"}, "The information and configuration " + Redacted},
	} {
		if got := redactJWTJoinedParts(tc.in, tc.parts); got != tc.want {
			t.Errorf("redactJWTJoinedParts(%q, %q) = %q, want %q", tc.in, tc.parts, got, tc.want)
		}
	}
}
