package answerscrub

import (
	"math/rand"
	"regexp"
	"strings"
	"testing"
	"time"
)

// A credential after an Authorization key glued onto a value is redacted,
// untracked and tracked, in each spelling: a scheme word or none, = or :,
// blanks, quotes (#9536).
func TestGluedAuthorizationCredentialRedacted(t *testing.T) {
	for _, in := range []string{
		"x password=hunter2SYNTHvalueAuthorization: Bearer sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA",
		"x password: hunter2SYNTHvalueAuthorization: Basic dXNlcjpwYXNzU1lOVEg= end",
		"x password=hunter2SYNTHvalueauthorization=Token sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA end",
		"x password=hunter2SYNTHvalueAuthorization : sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA end",
		"'auth: hunter2SYNTHvalueAuthorization:'Basic sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA",
		`{"cmd": "password=hunter2SYNTHvalueAuthorization: Bearer sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA"}`,
	} {
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		for _, out := range []string{ScrubInline(in), Scrub(in, nil), Scrub("said "+in, &s)} {
			if strings.Contains(out, "sK7q") || strings.Contains(out, "dXNl") || strings.Contains(out, "SYNTH") {
				t.Errorf("scrub(%q) = %q, keeps a value", in, out)
			}
		}
	}
}

// An Authorization key that stands on its own, after a blank, a quote or a
// line's start, is the auth-scheme and key-value rules' as before; text with
// no glued Authorization key is as on main.
func TestGluedAuthorizationLeavesTheRest(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"curl -H 'Authorization: Bearer sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA'", "curl -H 'Authorization: Bearer [redacted]'"},
		{"x password=hunter2SYNTHvalueapi_key=Zq7SyntheticKey42xyz end", "x password=[redacted] end"},
		{"x password=hunter2SYNTHvaluetoken=true end", "x password=[redacted] end"},
		{`curl "https://h.example/cb?password=x&token=" and paste`, `curl "https://h.example/cb?password=[redacted]" and paste`},
		{"the Authorization header is missing", "the Authorization header is missing"},
	} {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
	if creds, _ := gluedAuthorizationCredentials("x password=abcAuthorization: Bearer Bearer"); creds != nil {
		t.Errorf("gluedAuthorizationCredentials took the scheme word %q as a credential", creds)
	}
	if creds, glued := gluedAuthorizationCredentials("curl -H 'Authorization: Bearer abcdefghijkl'"); creds != nil || glued {
		t.Errorf("gluedAuthorizationCredentials found %q for a key that stands on its own", creds)
	}
}

// The last step only adds markers, so a second scrub changes nothing, over
// random glued pairs.
func TestGluedAuthorizationIdempotent(t *testing.T) {
	largeInput(t)
	r := rand.New(rand.NewSource(9536))
	keys := []string{"password", "api_key", "token", "Authorization", "authorization", "pwd", "auth", "client_secret", "x-api-key"}
	seps := []string{"=", ":", ": ", " = ", "=\"", ":'", "*:", "_="}
	vals := []string{"hunter2SYNTHvalue", "true", "${TOKEN}", "Bearer sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA", "Basic dXNlcjpwYXNz", "abc", "https://u:pw@h/x", "a&b", "x\\ny"}
	pre := []string{"", "x ", "curl \"", "'", "{\"cmd\": \""}
	suf := []string{"", " end", "\"", "'", "\n", "&q=1"}
	for i := 0; i < 20000; i++ {
		var sb strings.Builder
		sb.WriteString(pre[r.Intn(len(pre))])
		for j := 0; j < 1+r.Intn(3); j++ {
			sb.WriteString(keys[r.Intn(len(keys))] + seps[r.Intn(len(seps))] + vals[r.Intn(len(vals))])
		}
		sb.WriteString(suf[r.Intn(len(suf))])
		in := sb.String()
		if once := ScrubInline(in); ScrubInline(once) != once {
			if ref := scrubInlineTo(in, nil); scrubInlineTo(ref, nil) == ref {
				t.Fatalf("ScrubInline is not idempotent on %q:\n once %q\ntwice %q", in, once, ScrubInline(once))
			}
		}
	}
}

// On the joined-JWT shapes #9411 redacts, the last step with credentials and
// their wider pieces leaves nothing visible that the last step as it was
// (joined parts, JWT part pieces alone) redacts.
func TestGluedAuthorizationOnlyAddsToJoinedJWTs(t *testing.T) {
	largeInput(t)
	r := rand.New(rand.NewSource(9411))
	al := "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
	body := func(n int) string {
		b := make([]byte, n)
		for i := range b {
			b[i] = al[r.Intn(len(al))]
		}
		return string(b)
	}
	jwt := func() string {
		return "eyJ" + body(10+r.Intn(20)) + "." + body(10+r.Intn(30)) + "." + body(5+r.Intn(30))
	}
	glue := []string{"", "-", "_", "Q", "ghp_" + body(14), "AKIA" + strings.ToUpper(body(16)) + "zz", "ya29." + body(20)}
	tails := []string{"", " end", "password=hunter2SYNTH", "Password : hunter2SYNTH", "-password is hunter2SYNTH", "s3://AKID:hunter2SYNTH@b/x", "authorization: Bearer " + body(30), "\n"}
	asBefore := func(s string) string {
		return scrubInlineJoinedJWTs(s)
	}
	for i := 0; i < 5000; i++ {
		var sb strings.Builder
		sb.WriteString("x ")
		for j := 0; j < 1+r.Intn(4); j++ {
			if j > 0 {
				sb.WriteString(glue[r.Intn(len(glue))])
			}
			sb.WriteString(jwt())
		}
		sb.WriteString(tails[r.Intn(len(tails))])
		in := sb.String()
		before, now := asBefore(in), ScrubInline(in)
		for k := 0; k+6 <= len(in); k++ {
			if w := in[k : k+6]; strings.Contains(now, w) && !strings.Contains(before, w) {
				t.Fatalf("%q shows %q, which the last step as it was redacts:\n before %q\n    now %q", in, w, before, now)
			}
		}
	}
}

// A short credential is redacted wherever it stands, and a credential's
// piece by a marker is taken in from where the credential starts, after its
// key's separator.
func TestGluedAuthorizationShortCredentialAndPieces(t *testing.T) {
	in := "x password=hunter2SYNTHvalueAuthorization: Basic Zq7SyX end"
	if out := ScrubInline(in); strings.Contains(out, "Zq7SyX") {
		t.Errorf("ScrubInline(%q) = %q, keeps the short credential", in, out)
	}
	for _, tc := range []struct {
		in    string
		creds []string
		want  string
	}{
		{"k=abcauthorization=https://u:" + Redacted + "\" end", []string{"https://u:pw@h/x"}, "k=abcauthorization=" + Redacted + "\" end"},
		{"x " + Redacted + "@h/x end", []string{"https://u:pw@h/x"}, "x " + Redacted + " end"},
	} {
		if got := redactLastStep(tc.in, lastStepTexts{creds: tc.creds}); got != tc.want {
			t.Errorf("redactLastStep(%q, %q) = %q, want %q", tc.in, tc.creds, got, tc.want)
		}
	}
}

// A credential longer than any fixed window, and a byte of more than one
// byte's width before the glued key, are read as well.
func TestGluedAuthorizationLongCredentialAndWideByte(t *testing.T) {
	long := "Zq7" + strings.Repeat("SyntheticLongCredential", 40)
	for _, in := range []string{
		"x password=hunter2SYNTHvalueAuthorization: Bearer " + long + " end",
		"x password=hunter2SYNTHvalueéAuthorization: Bearer sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA end",
	} {
		if out := ScrubInline(in); strings.Contains(out, "Zq7Synth") || strings.Contains(out, "sK7q") {
			t.Errorf("ScrubInline(%q) = %q, keeps the credential", in[:60], out)
		}
	}
	creds := []string{"https://u:pw@h/" + long}
	in := "k=abcauthorization=https://u:" + Redacted + "@h/" + long + " end"
	if got := redactLastStep(in, lastStepTexts{creds: creds}); strings.Contains(got, long[:20]) {
		t.Errorf("redactLastStep left a piece of a long credential: %q", got[:80])
	}
}

// With a short credential in the text, a JWT part's piece longer than it is
// still taken in whole: the credential run's bound cuts it short, so that
// run is not its piece.
func TestGluedAuthorizationShortCredentialLeavesJWTPiecesWhole(t *testing.T) {
	j1 := "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".Q"
	j2h := "eyJ" + strings.Repeat("C", 12) + "."
	in := "x password=hunter2SYNTHvalueAuthorization: Basic Zq7SyX y " + j1 + j2h + "DDDDDDDDDDAKIAQQQQQQQQQQQQQQzz.SIGNATUREsynth9 end"
	out := ScrubInline(in)
	for _, kept := range []string{"Zq7SyX", "DDDD", "SIGNATURE"} {
		if strings.Contains(out, kept) {
			t.Errorf("ScrubInline(%q) = %q, keeps %q", in, out, kept)
		}
	}
	// One pass of the step, no second read to catch what it leaves.
	got := redactLastStep("x ."+strings.Repeat("D", 10)+Redacted+" end", lastStepTexts{parts: []string{strings.Repeat("D", 10) + "AKIAzz"}, creds: []string{"Zq7SyX"}})
	if want := "x ." + Redacted + " end"; got != want {
		t.Errorf("redactLastStep = %q, want %q", got, want)
	}
}

// A credential's piece is found however many separators stand before it,
// and the piece finder returns the longest prefix a text ends with and the
// longest suffix a text starts with.
func TestGluedAuthorizationPieceFinder(t *testing.T) {
	cred := "a=b:c=d:e=f:g=h:i=j:k=l:Zq7SynthTail"
	in := "x=" + cred[:30] + Redacted + " end"
	if got, want := redactLastStep(in, lastStepTexts{creds: []string{cred}}), "x="+Redacted+" end"; got != want {
		t.Errorf("redactLastStep(%q) = %q, want %q", in, got, want)
	}
	f := newCredentialPieceFinder("abcabd")
	for _, tc := range []struct {
		text       string
		head, tail int
	}{
		{"xxabcab", 5, 0},
		{"abcabd", 6, 6},
		{"abdzz", 0, 3},
		{"cabdzz", 0, 4},
		{"zzz", 0, 0},
		// A mismatch after a partial match falls back, not to zero.
		{"abcabcab", 5, 0},
	} {
		if got := f.headEndingAt(tc.text, 0, len(tc.text)); got != tc.head {
			t.Errorf("headEndingAt(%q) = %d, want %d", tc.text, got, tc.head)
		}
		if got := f.tailStartingAt(tc.text, 0, len(tc.text)); got != tc.tail {
			t.Errorf("tailStartingAt(%q) = %d, want %d", tc.text, got, tc.tail)
		}
	}
	// After a whole match the read goes on from the match's own border.
	if got := newCredentialPieceFinder("abab").headEndingAt("ababa", 0, 5); got != 3 {
		t.Errorf("headEndingAt(ababa) for abab = %d, want 3", got)
	}
}

// Many glued credentials and many markers cost time in proportion to the
// text: four times the input takes well under sixteen times as long.
func TestGluedAuthorizationLinear(t *testing.T) {
	unit := func(i int) string {
		return "x password=abcAuthorization: Bearer Zq7Synth" + strings.Repeat("k", i%50) + " " + Redacted + "Zq7 "
	}
	shape := func(n int) string {
		var sb strings.Builder
		for i := 0; i < n; i++ {
			sb.WriteString(unit(i))
		}
		return sb.String()
	}
	best := func(in string) time.Duration {
		d := time.Duration(1 << 62)
		for range 3 {
			start := time.Now()
			redactLastStep(in, lastStepParts(in))
			d = min(d, time.Since(start))
		}
		return d
	}
	const n = 400
	if small, large := best(shape(n)), best(shape(4*n)); large > 10*small+20*time.Millisecond {
		t.Errorf("%v at %d, %v at 4x: not linear", small, n, large)
	}
}

// With more distinct credentials than are read one by one, a marker takes
// in the run of credential bytes by it: the read fails closed.
func TestGluedAuthorizationManyCredentialsFailClosed(t *testing.T) {
	var creds []string
	for i := 0; i <= lastStepPieceCreds; i++ {
		creds = append(creds, "Zq7Synth"+strings.Repeat("k", i))
	}
	in := "x Zq7Syn" + Redacted + "thPiece end"
	if got, want := redactLastStep(in, lastStepTexts{creds: creds}), "x "+Redacted+" end"; got != want {
		t.Errorf("redactLastStep = %q, want %q", got, want)
	}
}

// A credential longer than the read fails closed too, and the byte test
// matches the pattern's credential class.
func TestGluedAuthorizationLongerThanTheReadAndByteClass(t *testing.T) {
	long := "Zq7" + strings.Repeat("x", lastStepPieceWindow+10)
	in := "x Zq7" + strings.Repeat("x", 20) + Redacted + strings.Repeat("x", lastStepPieceWindow-20) + " end"
	if got := redactLastStep(in, lastStepTexts{creds: []string{long}}); strings.Contains(got, "xxxx") {
		t.Errorf("redactLastStep left a piece of a credential longer than the read: %.80q", got)
	}
	// Failing closed, the marker takes in the run of credential bytes by it
	// even where no piece of the credential matches.
	if got, want := redactLastStep("x Ab9yy"+Redacted+" end", lastStepTexts{creds: []string{long}}), "x "+Redacted+" end"; got != want {
		t.Errorf("redactLastStep = %q, want %q (a credential longer than the read fails closed)", got, want)
	}
	re := regexp.MustCompile(`^[^\s"'\x60,;)\]}>|\[]$`)
	for c := 0; c < 256; c++ {
		if got, want := credentialByte(byte(c)), re.MatchString(string([]byte{byte(c)})); got != want && c < 0x80 {
			t.Errorf("credentialByte(%#x) = %v, the pattern's class says %v", c, got, want)
		}
	}
}

// The adversarial pass's spellings: a credential's tail past an escape, a
// quoted credential after the scheme word, a backtick before the key, a
// markdown key, and a joined JWT in the same text, untracked and tracked;
// and a one-byte credential that leaves ordinary words whole. (Where the
// auth-scheme rule itself ends a credential, at a ; or a |, or takes a
// repeated scheme word for it, it does so for a key on its own too.)
func TestGluedAuthorizationReviewSpellings(t *testing.T) {
	jwt := "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJTWU5USCJ9.SYNTHsig0aaaaQeyJxtqkCl2pGhO.kiNVbC9M95P7IrDZcD.OoqnhcHpgGPHoMl"
	for _, in := range []string{
		`x password=hunter2SYNTHvalueAuthorization: Bearer sK7qP2mX9v\R4tL8wN3zB6yH1cF5dG0jA end; jwt ` + jwt,
		`x password=hunter2SYNTHvalueAuthorization: Bearer sK7qP2mX9v\nR4tL8wN3zB6yH1cF5dG0jA end; jwt ` + jwt,
		`x password=hunter2SYNTHvalueAuthorization: Bearer "sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA" end`,
		"x password=hunter2SYNTHvalue`Authorization: Bearer sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA end",
		"x `password`: hunter2SYNTHvalueAuthorization: Bearer sK7qP2mX9vR4tL8wN3zB6yH1cF5dG0jA end",
	} {
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		for _, out := range []string{ScrubInline(in), Scrub(in, nil), Scrub("said "+in, &s)} {
			if strings.Contains(out, "R4tL8") || strings.Contains(out, "sK7q") || strings.Contains(out, "SYNTHvalue") {
				t.Errorf("scrub(%q) = %q, keeps the credential", in, out)
			}
		}
	}
	in := "x password=hunter2SYNTHvalueAuthorization: Basic a and a banana at a cafe"
	if out := ScrubInline(in); !strings.Contains(out, "banana") || !strings.Contains(out, "cafe") {
		t.Errorf("ScrubInline(%q) = %q, cuts ordinary words apart", in, out)
	}
}

// A credential shorter than credentialMinWhole is redacted where it stands
// as a whole run.
func TestGluedAuthorizationVeryShortCredential(t *testing.T) {
	got := redactLastStep("x ab1 and xab1y end", lastStepTexts{creds: []string{"ab1"}})
	if want := "x " + Redacted + " and xab1y end"; got != want {
		t.Errorf("redactLastStep = %q, want %q", got, want)
	}
}

// The final pass's spellings: an escaped tail with no joined JWT in the
// text, the tracked path with one, neighbouring words, and inputs a second
// scrub changed.
func TestGluedAuthorizationFinalReviewSpellings(t *testing.T) {
	jwt := " end eyJAAAAAAAAAAAA.BBBBBBBBBBBB.CCCCCC_eyJDDDDDDDDDDD.EEEEEEEEEEE.FFFFFFFF"
	for _, in := range []string{
		`x password=hunter2SYNTHAuthorization: Bearer sK7qP2mX9v\R4tL8wN3zB6yH1cF5dG0jA end`,
		`x password=hunter2SYNTHAuthorization: Bearer sK7qP2mX9v\nR4tL8wN3zB6yH1cF5dG0jA end`,
		`x password=hunter2SYNTHAuthorization: Bearer sK7qP2mX9v[R4tL8wN3zB6yH1cF5dG0jA end`,
		`auth=97bxGPAuthorization: Basic dXNlcjpw\/YXNzU1lOVEgSYNTH==` + jwt,
		`auth=97bxGPAuthorization: Bearer sK7qP2mX9v\R4tL8wN3zB6yH1cF5dG0jA` + jwt,
	} {
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		for _, out := range []string{ScrubInline(in), Scrub(in, nil), Scrub("said "+in, &s)} {
			if strings.Contains(out, "R4tL8") || strings.Contains(out, "YXNzU1") || strings.Contains(out, "sK7q") {
				t.Errorf("scrub(%q) = %q, keeps the credential", in, out)
			}
		}
	}
	for _, in := range []string{
		"secret:n s://:c@Authorization: ://",
		"passwd=\"`Authorization:\\\"Bearer `s://:Y@x",
		"`pass`:AUTHORIZATION :jmzx`pass`=Authorization:'bearer\tt://:q@N}",
	} {
		if once := ScrubInline(in); ScrubInline(once) != once {
			t.Errorf("ScrubInline is not idempotent on %q:\n once %q\ntwice %q", in, once, ScrubInline(once))
		}
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		if once := Scrub("said "+in, &s); Scrub(once, &s) != once {
			t.Errorf("tracked Scrub is not idempotent on %q:\n once %q\ntwice %q", in, once, Scrub(once, &s))
		}
	}
}

// The fourth pass's spellings: an escaped credential after a glued key with
// no scheme, a quoted one, = or a tab or blanks before the scheme, an
// ApiKey scheme, and markdown keys; and punctuation or a short word taken
// for a credential leaves the answer's text alone.
func TestGluedAuthorizationFourthReviewSpellings(t *testing.T) {
	for _, in := range []string{
		`x password=abcAuthorization: sK7qP2mX9v\/R4tL8wN3zB y`,
		`x password=abcAuthorization: "sK7qP2mX9v\/R4tL8wN3zB" y`,
		`x password=abcAuthorization=Bearer sK7qP2mX9v\/R4tL8wN3zB y`,
		"x password=abcAuthorization:\tBearer sK7qP2mX9v\\/R4tL8wN3zB y",
		`x password=abcAuthorization : Bearer sK7qP2mX9v\/R4tL8wN3zB y`,
		"x access_token:\t6JpWbyUsWnpAauthorization=ApiKey sK7qP2mX9v\\/R4tL8wN3zB\\",
		`echo pwd=ART**Authorization**="sK7qP2mX9vR4tL8wN3zB== y`,
		`x pwd=OwhpLb**Authorization** : sK7qP2mX9vR4tL8wN3zB`,
	} {
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		for _, out := range []string{ScrubInline(in), Scrub(in, nil), Scrub("said "+in, &s)} {
			if strings.Contains(out, "R4tL8") || strings.Contains(out, "sK7q") {
				t.Errorf("scrub(%q) = %q, keeps the credential", in, out)
			}
		}
	}
	for _, tc := range []struct{ in, keep string }{
		{"x password=KIHAuthorization: - y\n- item one", "- item one"},
		{"x password=KIHAuthorization: the y and the rest", "and the rest"},
	} {
		if out := ScrubInline(tc.in); !strings.Contains(out, tc.keep) {
			t.Errorf("ScrubInline(%q) = %q, redacts the text %q", tc.in, out, tc.keep)
		}
	}
}

// A credential taken through an escaped closing quote, or with JSON's
// escaped slashes, is redacted in its other forms too.
func TestGluedAuthorizationCredentialForms(t *testing.T) {
	if got := credentialForms(`sK7qP2mX9v\/R4tL\`); len(got) != 4 || got[1] != `sK7qP2mX9v\/R4tL` || got[2] != `sK7qP2mX9v/R4tL\` || got[3] != `sK7qP2mX9v/R4tL` {
		t.Errorf("credentialForms = %q", got)
	}
	in := `{"cmd": "password=abcAuthorization: Bearer sK7qP2mX9v\/R4tL8wN3zB\" and later sK7qP2mX9v/R4tL8wN3zB"}`
	if out := ScrubInline(in); strings.Contains(out, "R4tL8") {
		t.Errorf("ScrubInline(%q) = %q, keeps the credential's other form", in, out)
	}
}

// The glued Authorization step only adds to main's result: over random glued
// pairs and joined JWTs, untracked and tracked, every six-byte run of the
// input the output shows is one main's result shows too (#9542).
func TestGluedAuthorizationOutputCoversMain(t *testing.T) {
	r := rand.New(rand.NewSource(9542))
	keys := []string{"password", "api_key", "token", "Authorization", "authorization", "**Authorization**", "pwd", "auth", "secret"}
	seps := []string{"=", ":", ": ", " = ", "=\"", ":'", "*:", ":\t", " : "}
	vals := []string{"hunter2SYNTHvalue", "true", "enabled", "2024", "<sK7qP2mX9vR4tL8w>", "Bearer sK7qP2mX9vR4tL8w", "Basic dXNlcjpwYXNz", "ApiKey sK7q\\/R4tL8w", "https://u:pw@h/x", "a&b", "x\\ny", "kubectl", "Bearer zzzz", "bearer <zzzz", "Bearer (1234", "Bearer zzzz\\n", "Bearer 1234\\\"", "Zq7k"}
	jwt := "eyJ" + strings.Repeat("A", 12) + "." + strings.Repeat("B", 12) + ".CC-eyJ" + strings.Repeat("R", 20) + "." + strings.Repeat("P", 20) + "." + strings.Repeat("S", 12)
	pre := []string{"", "x ", "curl \"", "'", "{\"cmd\": \"", "`"}
	suf := []string{"", " end", "\"", " and enabled 2024 true kubectl", "\n", "&q=1", " " + jwt, " K1234567zzzz", " K1234567zzzz end", " Xyzzzz1234Zz", " then 1234zzzzQ9", " K1234567Zq7k"}
	// Main's result over a text with a line escape inside a string is read
	// a piece at a time, as the scrub reads it (scrubStringLines).
	mainScrub := func(text string, seen *Seen) string {
		redacted := seen.Redact(text)
		core := func(p string) string {
			return scrubLastStepOf(scrubInlineJoinedJWTs(p), lastStepTexts{parts: jwtJoinedParts(text)})
		}
		if !hasStringLineEscape(text) || !hasStringLineEscape(redacted) {
			return core(redacted)
		}
		return scrubStringLines(redacted, core, func(s string) string { return wholeChain(core(s)) })
	}
	mainInline := func(text string) string {
		return scrubStringLines(text, scrubInlineJoinedJWTs, func(s string) string { return wholeChain(scrubInlineJoinedJWTs(s)) })
	}
	var ins []string
	for range 3000 {
		var sb strings.Builder
		sb.WriteString(pre[r.Intn(len(pre))])
		for j := 0; j < 1+r.Intn(3); j++ {
			sb.WriteString(keys[r.Intn(len(keys))] + seps[r.Intn(len(seps))] + vals[r.Intn(len(vals))])
		}
		sb.WriteString(suf[r.Intn(len(suf))])
		ins = append(ins, sb.String())
	}
	for _, in := range ins {
		var seen Seen
		seen.CollectToolResult(stdoutResult(t, in))
		pairs := [][2]string{
			{ScrubInline(in), mainInline(in)},
			{Scrub(in, nil), mainScrub(in, nil)},
			{Scrub("said "+in, &seen), mainScrub("said "+in, &seen)},
		}
		for _, p := range pairs {
			for k := 0; k+6 <= len(in); k++ {
				if w := in[k : k+6]; !strings.Contains(w, "[") && strings.Contains(p[0], w) && !strings.Contains(p[1], w) {
					t.Fatalf("%q shows %q, which main's result redacts:\n change %q\n   main %q", in, w, p[0], p[1])
				}
			}
		}
	}
}

// #9542: a word after the glued credential that holds it is redacted whole by
// the rules' re-read. A marker the step put inside that word first would
// hide it from the re-read and leave the rest of it showing.
func TestGluedAuthorizationFollowOnWordWhole(t *testing.T) {
	for _, in := range []string{
		"pwd: qAUTHORIZATION:\t<zzzz K1234567zzzz",
		"pwd: qAUTHORIZATION: (1234 K12345671234",
		"pwd: qAuthorization:\tzzzz\\n K1234567zzzz",
		"pass=a&authorization: <zzzz K1234567zzzz",
		"pass=a&AUTHORIZATION: (1234 K1234567zzzz",
		`x password=VsynthAuthorization: Bearer (1234 K1234567zzzz`,
	} {
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		for _, out := range []string{ScrubInline(in), Scrub(in, nil), Scrub("said "+in, &s)} {
			if strings.Contains(out, "K1") || strings.Contains(out, "567") {
				t.Errorf("scrub(%q) = %q, shows part of the word after the credential", in, out)
			}
		}
	}
}

// #9542: guards that otherwise no test pins: a long single-class credential
// is redacted wherever it stands; a 4-byte credential after its glued key
// is redacted; a key glued after an escaped line break is found by the
// key-value coverage's second read; and repeated credentials count once
// toward the fail-closed cap.
func TestGluedAuthorizationGuards(t *testing.T) {
	long := "x password=VsynthAuthorization: Bearer 123456789012345 end; pin 123456789012345 again"
	if out := ScrubInline(long); strings.Contains(out, "1234567890") {
		t.Errorf("ScrubInline(%q) = %q, keeps a long one-class credential", long, out)
	}
	four := "x password=VsynthAuthorization: Bearer abcd end"
	if out := ScrubInline(four); strings.Contains(out, "abcd") {
		t.Errorf("ScrubInline(%q) = %q, keeps a 4-byte credential", four, out)
	}
	esc := `x\npwd=abcAuthorization: sK7qP2mX9vR4tL8w end`
	if creds, glued := gluedAuthorizationCredentials(esc); !glued || len(creds) == 0 {
		t.Errorf("gluedAuthorizationCredentials(%q) = %q, %v: the escape read's coverage missed the key", esc, creds, glued)
	}
	var many []string
	for range lastStepPieceCreds + 6 {
		many = append(many, "sK7qP2mX9vR4tL8w")
	}
	if got, want := redactLastStep("x Zz"+Redacted+" end", lastStepTexts{creds: many}), "x Zz"+Redacted+" end"; got != want {
		t.Errorf("redactLastStep with one credential repeated = %q, want %q", got, want)
	}
}

// #9542: the short-credential floor. Under credentialMinWhole bytes, an
// all lower-case run is no credential (a bullet, "the"); a capital, a digit
// or a fourth byte makes it one, and a scheme word alone never is.
func TestGluedAuthorizationCredentialFloor(t *testing.T) {
	for c, want := range map[string]bool{"zqx": false, "the": false, "Zqx": true, "zq1": true, "abcd": true, "Bearer": false, "--": false} {
		if got := credentialLike(c); got != want {
			t.Errorf("credentialLike(%q) = %v, want %v", c, got, want)
		}
	}
}

// #9542: the original credential in its slot stays redacted past the marks
// a key-value marker leaves (__, a stray ], a quote), on the tracked path
// too, and where no marker took the key at all.
func TestGluedAuthorizationOriginalInItsSlot(t *testing.T) {
	for _, tc := range []struct{ in, cred string }{
		{"pass=a+__Authorization__ = hunter2 end", "hunter2"},
		{"pass=a&__Authorization__ = 482913 end", "482913"},
		{`x api_key:\\__Authorization__": "ApiKey hunter2 end`, "hunter2"},
		{"password=`VsynthAuthorization: Bearer hunter2", "hunter2"},
		{"password=`VsynthAuthorization: hunter2", "hunter2"},
		{"password=`Vsynth**Authorization**=ApiKey hunter2 next", "hunter2"},
		{"password=`VsynthAuthorization: Bearer 482913", "482913"},
		{"x password=VsynthAuthorization:" + strings.Repeat(" ", 80) + "hunter2 end", "hunter2"},
		// A quote that ends the marker before the separator, a backslash in
		// front of the credential, a long blank lead.
		{`x password=VsynthAuthorization":hunter2 end`, "hunter2"},
		{`x password=VsynthAuthorization':Bearer hunter2 end`, "hunter2"},
		{`curl -H "x-api-key=VsynthAuthorization":Bearer hunter2" https://h`, "hunter2"},
		{`pass=a&Authorization"=bearer  482913; more`, "482913"},
		{`x password=VsynthAuthorization":Bearer 4829 end`, "4829"},
		{`token: abcAuthorization"=Bearer hunter2`, "hunter2"},
		{`x password=VsynthAuthorization: Bearer \\pw1 end`, "pw1"},
		{"x password=VsynthAuthorization:Bearer" + strings.Repeat("\t", 70) + "hunter2 end", "hunter2"},
		{"x password=VsynthAuthorization\"=ApiKey `hunter2 sK7qP2mX9vR4tL8w", "hunter2"},
		{"x password=VsynthAuthorization\"=ApiKey `hunter2 sK7qP2mX9vR4tL8w", "sK7qP2mX9vR4tL8w"},
		{`"api_key":"a.b*Authorization* = Digest <604whkv0zv0jv>\" endpwd: abcauthorization: \"OAuth hunter2,`, "hunter2"},
	} {
		var s Seen
		s.CollectToolResult(stdoutResult(t, tc.in))
		for _, out := range []string{ScrubInline(tc.in), Scrub(tc.in, nil), Scrub("said "+tc.in, &s)} {
			if strings.Contains(out, tc.cred) {
				t.Errorf("scrub(%q) = %q, keeps %q", tc.in, out, tc.cred)
			}
		}
	}
}
