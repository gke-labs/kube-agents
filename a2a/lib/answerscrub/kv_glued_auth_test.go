package answerscrub

import (
	"math/rand"
	"strings"
	"testing"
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
	if creds := gluedAuthorizationCredentials("curl -H 'Authorization: Bearer abcdefghijkl'"); creds != nil {
		t.Errorf("gluedAuthorizationCredentials found %q for a key that stands on its own", creds)
	}
}

// The last step only adds markers, so a second scrub changes nothing, over
// random glued pairs.
func TestGluedAuthorizationIdempotent(t *testing.T) {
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
