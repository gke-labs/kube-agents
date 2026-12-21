package answerscrub

import (
	"math/rand/v2"
	"strconv"
	"strings"
	"testing"
	"time"
)

// fixedPointCorpus builds n synthetic texts from generic pieces: key-value
// pairs, JSON strings, header lines, prose, markers with a run glued onto
// a "]", and words that end at a "]". Every value is synthetic; no text
// is drawn from a real record. The seed fixes the corpus.
func fixedPointCorpus(seed uint64, n int) []string {
	r := rand.New(rand.NewPCG(seed, seed^0x9847))
	const lower = "abcdefghijklmnopqrstuvwxyz"
	const alnumSet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
	word := func(set string, lo, hi int) string {
		b := make([]byte, lo+r.IntN(hi-lo+1))
		for i := range b {
			b[i] = set[r.IntN(len(set))]
		}
		return string(b)
	}
	tok := func() string { return word(alnumSet, 10, 28) }
	pick := func(xs ...string) string { return xs[r.IntN(len(xs))] }
	key := func() string {
		return pick("token", "api_key", "password", "secret", "session", "auth", "client_secret", "access_token", "name", "path", "mode", "id")
	}
	marker := func() string { return pick(Redacted, "[REDACTED]") }
	punct := func() string { return pick("", ".", ",", ":", ";", "-", "_", "/", "]", ")", "\"", "'", "`", " ") }
	pieces := []func() string{
		func() string { return key() + "=" + tok() },
		func() string { return key() + "=" + punct() + marker() + tok() },
		func() string { return key() + ": " + marker() + "]" + tok() },
		func() string { return `{"` + key() + `":"` + punct() + marker() + "]" + tok() + `"}` },
		func() string { return `{"` + key() + `":"` + punct() + tok() + `"}` },
		func() string {
			return "Authorization: " + pick("Bearer ", "Basic ", "") + punct() + marker() + "]" + tok()
		},
		func() string { return "Authorization: Bearer " + tok() },
		func() string { return word(lower, 3, 9) + "]" + marker() + "]" + tok() },
		func() string { return marker() + "]" + tok() + "]" + tok() },
		func() string { return marker() + "]" + tok() + " " + word(lower, 3, 9) + "]" + tok() },
		func() string {
			return "the " + word(lower, 3, 9) + " " + pick("was", "is", "came") + " " + word(lower, 3, 9)
		},
		func() string { return "--" + key() + "=" + tok() },
		func() string { return tok() + "]" + tok() },
		func() string { return punct() + marker() + punct() + tok() + punct() },
		// The two separator forms the separator step reads, alone and next to
		// a marker with a run glued onto its "]".
		func() string { return "`" + key() + "`: " + tok() },
		func() string { return key() + pick(" -> ", " => ", " → ") + tok() },
		func() string { return "`" + key() + "`: " + marker() + "]" + tok() },
		func() string { return key() + pick(" -> ", " => ") + punct() + marker() + "]" + tok() },
		// A pair in a separator form glued straight onto a run after a marker,
		// which only a later round reads.
		func() string { return key() + ": " + marker() + "]" + tok() + "`" + key() + "`: " + tok() },
	}
	seps := []string{" ", " ", "\n", ", ", "&", "\t", ""}
	out := make([]string, 0, n)
	for range n {
		var b strings.Builder
		for k := 1 + r.IntN(4); k > 0; k-- {
			b.WriteString(pieces[r.IntN(len(pieces))]())
			b.WriteString(seps[r.IntN(len(seps))])
		}
		out = append(out, b.String())
	}
	return out
}

// gatewayScrub is the gateway's pass over a child's result (#9807): the
// whole chain after a last scrub.
func gatewayScrub(s string) string {
	return ScrubMarkerBracketRuns(ScrubKeySeparatorForms(ScrubInline(s)))
}

// executorScrub is what an executor publishes, with no seen values: the
// same chain after Scrub.
func executorScrub(s string) string {
	return ScrubMarkerBracketRuns(ScrubKeySeparatorForms(Scrub(s, nil)))
}

// bracketStepRounds counts the rounds ScrubMarkerBracketRuns takes to settle
// out, up to limit.
func bracketStepRounds(out string, limit int) int {
	out = scrubMarkerBracketRunsOnce(out)
	for n := 1; n <= limit; n++ {
		next := scrubMarkerBracketRunsOnce(ScrubKeySeparatorForms(ScrubInline(out)))
		if next == out {
			return n
		}
		out = next
	}
	return limit + 1
}

// TestTheBracketStepSettles: over a fixed-seed corpus, the gateway's pass
// changes nothing in what an executor publishes, and is a fixed point of
// itself, so a record sealed over the executor's output survives the
// gateway (#9847). No text of this corpus needs more than half the round
// bound; a text that needs more than the whole bound is
// TestATextPastTheRoundBoundIsLeftUnsettled's.
func TestTheBracketStepSettles(t *testing.T) {
	corpus := fixedPointCorpus(9847, 6000)
	changed, settledLate, most := 0, 0, 0
	for i, x := range corpus {
		e := executorScrub(x)
		if e != x {
			changed++
		}
		if g := gatewayScrub(e); g != e {
			t.Errorf("text %d: the gateway's pass changed the executor's output:\n executor %q\n  gateway %q", i, e, g)
		}
		once := gatewayScrub(x)
		if twice := gatewayScrub(once); twice != once {
			t.Errorf("text %d: the gateway's pass is not a fixed point:\n  once %q\n twice %q", i, once, twice)
		}
		for _, in := range []string{ScrubKeySeparatorForms(Scrub(x, nil)), ScrubKeySeparatorForms(ScrubInline(x))} {
			n := bracketStepRounds(in, markerBracketRounds)
			if n > 1 {
				settledLate++
			}
			most = max(most, n)
		}
	}
	t.Logf("%d of %d texts changed; %d scrubs needed a second round; at most %d rounds", changed, len(corpus), settledLate, most)
	if floor := len(corpus) / 2; changed < floor {
		t.Fatalf("%d of %d texts changed, want at least %d: the corpus no longer reaches the scrub", changed, len(corpus), floor)
	}
	if floor := len(corpus) / 100; settledLate < floor {
		t.Fatalf("%d scrubs needed a second round, want at least %d: the corpus no longer reaches the case the rounds exist for", settledLate, floor)
	}
	if most > markerBracketRounds/2 {
		t.Fatalf("a text took %d rounds to settle; the bound is %d", most, markerBracketRounds)
	}
}

// Texts the corpus above found that one round left unsettled. Every value
// is synthetic.
func TestTheBracketStepSettlesEachCase(t *testing.T) {
	for _, c := range []struct{ name, in string }{
		{"case 1", "token=[redacted]]bi2a3WpkoC]FIDb0g0WTu]Q7kd93jdk2"},
		{"case 2", `{"token":"][redacted]]Gvepd09LpM"}`},
		{"case 3", "JVvzBBEAiq4BsyPHJIA]6ICbH53pVbGP54HGO&Authorization: Bearer SiMvGhdlMM0&Authorization: Bearer UAfAY7lNiYQdU7Xu0eVDcF, "},
		{"case 4", "Authorization:  [redacted]]a4CcnIERkJkt1Yv4F\tuBGEh92PqkIQd1CiQd1EYkJRo96q]2tgTdU0GclKm6VRwDhNXVnIIP qZeSW1Jj8kyjYeL8YGm9]Eoby5w8ILgg, "},
		// The run the bracket step takes hides a pair in one of the separator
		// forms, which only the separator step reads.
		{"case 5", "session: [redacted]]k3Tq9ZwLm2Xp`auth`: Rv8nW2cYq5Ld7HsJ0aPe"},
		{"case 6", "Authorization: Basic `[redacted]]Pq4Lx9Vt2KmZ8bNc`secret`: Hc6Yt1Wq9Ze3Lm5Rk"},
		// A long chain of runs after one marker settles in one round.
		{"case 7", "token=[redacted]" + strings.Repeat("]Ab12Cd34Ef", 12)},
	} {
		t.Run(c.name, func(t *testing.T) {
			e := executorScrub(c.in)
			if g := gatewayScrub(e); g != e {
				t.Errorf("the gateway's pass changed the executor's output:\n executor %q\n  gateway %q", e, g)
			}
			if strings.Contains(e, "Q7kd93jdk2") || strings.Contains(e, "UAfAY7lNiYQdU7Xu0eVDcF") || strings.Contains(e, "Gvepd09LpM") ||
				strings.Contains(e, "Rv8nW2cYq5Ld7HsJ0aPe") || strings.Contains(e, "Hc6Yt1Wq9Ze3Lm5Rk") {
				t.Errorf("a token survived: %q", e)
			}
		})
	}
}

// The bracket step stays linear on the shapes its rounds read: a chain of
// glued runs after one marker, many markers each with a chain, and
// punctuation a later round takes. Four times the text may take at most
// eight times as long (the best of three tries each).
func TestTheBracketStepSettlesInLinearTime(t *testing.T) {
	largeInput(t)
	repeat := func(lead, unit string, size int) string {
		var b strings.Builder
		b.WriteString(lead)
		for b.Len() < size {
			b.WriteString(unit)
		}
		return b.String()
	}
	shapes := map[string]func(int) string{
		"a chain of runs after one marker": func(n int) string { return repeat("token=[redacted]", "]a1b2c3d4e5f6", n) },
		"markers each with a chain":        func(n int) string { return repeat("", "token=[redacted]]a1b2c3d4e5]f6g7h8i9j0 ", n) },
		"punctuation before glued markers": func(n int) string { return repeat("", `{"token":"][redacted]]a1b2c3d4e5f6"} `, n) },
		"runs ending in a glued key":       func(n int) string { return repeat("", "a: [redacted]]a1B2c3D4e5F6token-> v ", n) },
		// Each glued key's value scan runs to the closing quote at the end:
		// a scan that read a stretch once doesn't read it again.
		"glued keys whose values run on to a quote": func(n int) string { return repeat("", "[redacted]]Ab12Cd34Eftoken->", n) + "\"" },
	}
	best := func(s string) time.Duration {
		d := time.Duration(1 << 62)
		for range 3 {
			start := time.Now()
			_ = ScrubMarkerBracketRuns(ScrubInline(s))
			d = min(d, time.Since(start))
		}
		return d
	}
	for name, text := range shapes {
		small, large := best(text(40*1024)), best(text(160*1024))
		t.Logf("%s: 40 KiB %v, 160 KiB %v", name, small, large)
		if large > 8*small+50*time.Millisecond {
			t.Errorf("%s: 160 KiB took %v, more than eight times 40 KiB's %v", name, large, small)
		}
	}
}

// A text can need more rounds than the bound allows: each round reads one
// more pair a run had hidden. The step stops at the bound, having masked no
// less than any round before it, and the result is one the chain still
// changes. A caller that needs a settled text checks for that and refuses
// it.
func TestATextPastTheRoundBoundIsLeftUnsettled(t *testing.T) {
	keys := []string{"token", "secret", "auth", "password", "api_key"}
	var b strings.Builder
	b.WriteString("password: [redacted]]Zq11aaBB7x")
	for i := range markerBracketRounds + 4 {
		b.WriteString("`" + keys[i%len(keys)] + "`: Zq" + strconv.Itoa(10+i) + "aB7x]Zq" + strconv.Itoa(10+i) + "cD7x")
	}
	e := executorScrub(b.String())
	if g := gatewayScrub(e); g == e {
		t.Fatalf("the text settled within the bound; it no longer exercises the bound:\n %q", e)
	}
	for i := range markerBracketRounds + 4 {
		if strings.Contains(e, "Zq"+strconv.Itoa(10+i)+"aB7x") && i < markerBracketRounds {
			t.Errorf("a value a round within the bound reads stayed visible: Zq%daB7x in %q", 10+i, e)
		}
	}
}

// On a text the chain has already settled, and on ScrubInline's output with
// no marker glued to a run, the exported step changes nothing: what the
// executors rely on when they call it after their last scrub.
func TestTheBracketStepLeavesASettledTextAlone(t *testing.T) {
	for _, x := range fixedPointCorpus(24, 2000) {
		settled := gatewayScrub(x)
		if got := ScrubMarkerBracketRuns(settled); got != settled {
			t.Fatalf("the step changed a settled text:\n in %q\nout %q", settled, got)
		}
	}
	for _, x := range []string{"the pod was ready", "token=quietpasture77", "a=b, c=d", `{"name":"prod"}`} {
		in := ScrubKeySeparatorForms(ScrubInline(x))
		if strings.Contains(in, Redacted+"]") {
			continue
		}
		if got := ScrubMarkerBracketRuns(in); got != in {
			t.Errorf("the step changed %q to %q", in, got)
		}
	}
}
