package answerscrub

import (
	"strings"
	"testing"
)

// Synthetic tokens of each shape inlineTokenValuePattern takes, each body
// ending in a letter so a key glued onto it reads as part of the body
// (#9310).
var (
	gluedJWT = "eyJ" + strings.Repeat("A", 20) + "." + strings.Repeat("B", 20) + "." + strings.Repeat("C", 20)
	gluedGHP = "ghp_" + strings.Repeat("a", 36)
)

var gluedTokenShapes = []struct{ name, token, key string }{
	{"ghp", gluedGHP, "password"},
	{"gho", "gho_SYNTHFAKE0123456789x", "password"},
	{"ghu", "ghu_SYNTHFAKE0123456789x", "token"},
	{"ghs", "ghs_SYNTHFAKE0123456789x", "secret"},
	{"ghr", "ghr_SYNTHFAKE0123456789x", "api_key"},
	{"github_pat", "github_pat_SYNTHFAKE0123456789abcd", "password"},
	{"ya29", "ya29.SYNTHFAKE0123456789abcd", "password"},
	{"1//", "1//SYNTHFAKE0123456789abcdef", "password"},
	{"AIza", "AIzaSYNTHFAKE0123456789abcdef", "password"},
	{"xoxb", "xoxb-SYNTHFAKE0123x", "password"},
	{"AKIA", "AKIASYNTHFAKE0123456X", "PASSWORD"},
	{"ASIA", "ASIASYNTHFAKE0123456X", "SECRET"},
	{"glpat", "glpat-SYNTHFAKE0123x", "password"},
	{"sk", "sk-SYNTHFAKE0123456789x", "password"},
	{"r8", "r8_SYNTHFAKE0123456789abc", "password"},
	{"npm", "npm_SYNTHFAKE0123456789abc", "password"},
	{"pypi", "pypi-SYNTHFAKE0123456789abc", "password"},
	{"jwt", gluedJWT, "password"},
}

// gluedKeyRows are the inputs of every row below, for the idempotence
// check.
func gluedKeyRows() []string {
	rows := []string{
		gluedJWT + "password=hunter2SYNTH",
		gluedJWT + "password: hunter2SYNTH",
		gluedJWT + "api_key=hunter2SYNTH",
		gluedGHP + "password=hunter2SYNTH",
		"eyJ" + strings.Repeat("A", 8) + "." + strings.Repeat("B", 8) + "." + "password=v",
		gluedJWT + `password="hunter2SYNTH"`,
		gluedJWT + `password='hunter2SYNTH'`,
		"password=" + gluedGHP + "password=hunter2SYNTH",
		"api_key=" + gluedJWT + "password: v",
		"AIza" + strings.Repeat("Q", 20) + "key==",
		gluedJWT + "token=",
		gluedJWT + "token= next",
		gluedJWT + "password next",
	}
	for _, sh := range gluedTokenShapes {
		rows = append(rows, sh.token+sh.key+"=hunter2SYNTH")
	}
	return rows
}

func TestGluedKeyIssue9310(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{gluedJWT + "password=hunter2SYNTH", "[redacted]password=[redacted]"},
		{gluedJWT + "password: hunter2SYNTH", "[redacted]password: [redacted]"},
		{gluedJWT + "api_key=hunter2SYNTH", "[redacted]api_key=[redacted]"},
		{gluedGHP + "password=hunter2SYNTH", "[redacted]password=[redacted]"},
		{gluedJWT + " password=hunter2SYNTH", "[redacted] password=[redacted]"},
	} {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

func TestGluedKeyEveryTokenShape(t *testing.T) {
	for _, sh := range gluedTokenShapes {
		t.Run(sh.name, func(t *testing.T) {
			if inlineTokenValuePattern.FindString(sh.token) != sh.token {
				t.Fatalf("%q is not a whole token by its shape", sh.token)
			}
			in := sh.token + sh.key + "=hunter2SYNTH"
			want := Redacted + sh.key + "=" + Redacted
			if got := ScrubInline(in); got != want {
				t.Errorf("ScrubInline(%q) = %q, want %q", in, got, want)
			}
		})
	}
}

// A short JWT whose third part is only the 8-byte key is not a token by
// its shape; the value after the key is redacted, as on main.
func TestGluedKeyShortJWTThirdPart(t *testing.T) {
	in := "eyJ" + strings.Repeat("A", 8) + "." + strings.Repeat("B", 8) + "." + "password=v"
	if got := ScrubInline(in); strings.HasSuffix(got, "=v") || strings.Contains(got, "password=v") {
		t.Errorf("ScrubInline(%q) = %q, the value is kept", in, got)
	}
}

func TestGluedKeyQuotedValue(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{gluedJWT + `password="hunter2SYNTH"`, `[redacted]password="[redacted]"`},
		{gluedJWT + `password='hunter2SYNTH'`, `[redacted]password='[redacted]'`},
	} {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

// A value that is itself a token with a key glued on: the key-value rule
// skips the leading marker as an earlier rule's and reads the glued pair
// after it, so no part of either secret is kept.
func TestGluedKeyInsideAValue(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"password=" + gluedGHP + "password=hunter2SYNTH", "password=[redacted]password=[redacted]"},
		{"api_key=" + gluedJWT + "password: v", "api_key=[redacted]password: [redacted]"},
	} {
		got := ScrubInline(tc.in)
		if got != tc.want {
			t.Errorf("ScrubInline(%q) = %q, want %q", tc.in, got, tc.want)
		}
		for _, secret := range []string{gluedGHP, gluedJWT, "hunter2SYNTH", "AAAAAAAA", "CCCCCCCC", "aaaaaaaa"} {
			if strings.Contains(got, secret) {
				t.Errorf("ScrubInline(%q) = %q keeps %q", tc.in, got, secret)
			}
		}
	}
}

// A token whose body ends in a key-like word, followed by base64 padding or
// a "=" with no value straight after it, is redacted whole: a "=" counts as
// a glued key's separator only with a value byte after it, so none of the
// body is read as a key and kept.
func TestGluedKeyPaddingIsNotASeparator(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"AIza" + strings.Repeat("Q", 20) + "key==", "[redacted]=="},
		{"AIza" + strings.Repeat("Q", 20) + "token==", "[redacted]=="},
		{gluedJWT + "token=", "[redacted]="},
		{gluedJWT + "token= next", "[redacted]= next"},
		{gluedJWT + "token=\nnext", "[redacted]=\nnext"},
	} {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

func TestGluedKeyNoSeparatorRedactsWhole(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{gluedJWT + "password next", "[redacted] next"},
		{gluedGHP + "password", "[redacted]"},
		{gluedGHP + "token.", "[redacted]."},
	} {
		if got := ScrubInline(tc.in); got != tc.want {
			t.Errorf("ScrubInline(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

// The tracked path: a tool result holding a token with a key glued on adds
// the token alone to the seen-values set, never the token with the key, and
// a later answer repeating the text keeps the value redacted.
func TestGluedKeyTrackedThroughSeen(t *testing.T) {
	for _, tc := range []struct{ token, key string }{
		{gluedJWT, "password"},
		{gluedGHP, "password"},
		{gluedJWT, "api_key"},
	} {
		text := tc.token + tc.key + "=hunter2SYNTH"
		var s Seen
		s.CollectToolResult(stdoutResult(t, "config dump: "+text+"\n"))
		if s.Has(tc.token + tc.key) {
			t.Errorf("the seen set holds the token with its glued key %q", tc.token+tc.key)
		}
		if !s.Has(tc.token) {
			t.Errorf("the seen set does not hold the token %q", tc.token)
		}
		for _, v := range s.Values() {
			if strings.Contains(v, tc.key) {
				t.Errorf("the seen set holds %q, which carries the key", v)
			}
		}
		want := "the dump says " + Redacted + tc.key + "=" + Redacted
		if got := Scrub("the dump says "+text, &s); got != want {
			t.Errorf("Scrub(%q) = %q, want %q", text, got, want)
		}
	}
}

func TestGluedKeyIdempotent(t *testing.T) {
	for _, in := range gluedKeyRows() {
		once := ScrubInline(in)
		if twice := ScrubInline(once); twice != once {
			t.Errorf("ScrubInline is not stable on %q: %q then %q", in, once, twice)
		}
		var s Seen
		s.CollectToolResult(stdoutResult(t, in))
		once = Scrub(in, &s)
		if twice := Scrub(once, &s); twice != once {
			t.Errorf("Scrub is not stable on %q: %q then %q", in, once, twice)
		}
	}
}

// The marker-tail rule runs after the key-value rule; it leaves the kept
// key and the marker after it as they are.
func TestGluedKeyMarkerTailStable(t *testing.T) {
	in := "token dump: " + gluedJWT + "password=hunter2SYNTH and more"
	want := "token dump: [redacted]password=[redacted] and more"
	got := ScrubInline(in)
	if got != want {
		t.Fatalf("ScrubInline(%q) = %q, want %q", in, got, want)
	}
	if tail := scrubMarkerTails(got); tail != got {
		t.Errorf("scrubMarkerTails(%q) = %q, want it unchanged", got, tail)
	}
}

// A compound key glued on, which runs past the end of a token whose
// alphabet stops short of "_" (npm_, AKIA, xox), is read whole to its
// separator: the token is masked up to the key's first letter.
func TestGluedCompoundKeyRunsPastTheTokensEnd(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"x npm_ObUe7AVGY1cmyzxc0ObqEkND9WYaukaccess_key =VsynthAAAA1", "x [redacted]access_key =[redacted]"},
		{"export xoxb-G6unxklFK9YGJhV7jVwDuvGoyZoOI2private_key:VsynthBBBB2", "export [redacted]private_key:[redacted]"},
		{"AKIAABCDEFGHIJKLMNOPsecret_key=VsynthCCCC3", "[redacted]secret_key=[redacted]"},
		{"x npm_ObUe7AVGY1cmyzxc0ObqEkND9WYauk_note here", "x [redacted]_note here"},
	} {
		if got := Scrub(tc.in, nil); got != tc.want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// Only a strong key (one the key-value rule masks the value under, whatever
// the value is) splits the token: under any other accepted key the value may
// stay, so the token is masked whole, as before, and none of its bytes show.
func TestGluedKeyOnlyAStrongKeySplitsTheToken(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"ghp_SYNTHFAKE0123456789TokenQ7x9ZZZZZZZZZZZZZZZZZZZZ=v1SYNTH", "[redacted]=v1SYNTH"},
		{"ghp_SYNTHFAKE0123456789_secret_RESTOFBODY123456=v1SYNTH", "[redacted]=v1SYNTH"},
		{"ghp_" + strings.Repeat("a", 36) + "pwd: rotate later", "[redacted]: rotate later"},
	} {
		if got := Scrub(tc.in, nil); got != tc.want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}

// A key glued on after a joiner the token's alphabet stops at ("_", "-")
// leaves the token whole: the key is the shortest strong key, not one that
// takes the token's last byte ("E_token"), so no token byte shows and the
// whole token reaches the sink.
func TestGluedKeyAfterAJoinerKeepsTheTokenWhole(t *testing.T) {
	for _, tc := range []struct{ token, rest, want string }{
		{"AKIAIOSFODNN7EXAMPLE", "_token=hunter2SYNTH", "_token=" + Redacted},
		{"xoxb-123456789012-abcdefghij", "_password=hunter2SYNTH", "_password=" + Redacted},
		{"npm_abcdefghijklmnopqrstuvwxyzclient", "_secret=hunter2SYNTH", "_secret=" + Redacted},
		{"AKIAIOSFODNN7EXAMPLE", "_secret_key=hunter2SYNTH", "_secret_key=" + Redacted},
	} {
		in := tc.token + tc.rest
		if got, want := Scrub(in, nil), Redacted+tc.want; got != want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", in, got, want)
		}
		var got []string
		scrubPrefixedTokens(in, func(v string) { got = append(got, v) })
		if len(got) != 1 || got[0] != tc.token {
			t.Errorf("scrubPrefixedTokens(%q) handed the sink %q, want [%q]", in, got, tc.token)
		}
	}
}

// A filename-style key (".key", ".pem", ".crt") is a strong key that starts
// with ".": it is the shortest key ending at the separator, so the token
// stays whole rather than the cut landing on the token's last letter.
func TestGluedFilenameKeyKeepsTheTokenWhole(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"AKIAIOSFODNN7EXAMPLE.crt=v1SYNTHvalue", "[redacted].crt=[redacted]"},
		{"ghp_Qx7Lm2Np9Rt4Vw6Yz8Bc1Dx0123456789012345.key=v1SYNTHvalue", "[redacted].key=[redacted]"},
		{"AKIAQX7LM2NP9RT4VW6YZ80123456789.pem: v1SYNTHvalue", "[redacted].pem: [redacted]"},
		{"ghp_Qx7Lm2Np9Rt4Vw6Yz8Bc1Dx012345tls.key=v1SYNTHvalue", "[redacted].key=[redacted]"},
	} {
		if got := Scrub(tc.in, nil); got != tc.want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", tc.in, got, tc.want)
		}
	}
}
