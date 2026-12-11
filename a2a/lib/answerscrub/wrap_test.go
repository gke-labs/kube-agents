package answerscrub

import (
	"strings"
	"testing"
)

// A credential-shaped value that an answer wraps onto the next line is
// redacted whole, as one marker (#8092). The value's head ends in a joiner
// character at the end of its line, which a token never ends in, so the run
// that starts the next line is the rest of it.
func TestScrubRedactsATokenWrappedPastALineBreak(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			name: "key = value, wrapped at a hyphen",
			in:   "slack-bot-token = xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN\nchannel = alerts",
			want: "slack-bot-token = [redacted]\nchannel = alerts",
		},
		{
			name: "YAML value, continuation indented",
			in:   "notifier:\n  slack-bot-token: xoxb-SYNTHETIC-WRAP-\n    00-NOT-A-TOKEN\n  channel: alerts",
			want: "notifier:\n  slack-bot-token: [redacted]\n  channel: alerts",
		},
		{
			// A data block with a secret-looking key has every value
			// redacted (yaml-secret-block); the wrapped value's rest goes too.
			name: "YAML data block",
			in:   "data:\n  slack-bot-token: xoxb-SYNTHETIC-WRAP-\n    00-NOT-A-TOKEN\n  channel: alerts",
			want: "data:\n  slack-bot-token: [redacted]\n  channel: [redacted]",
		},
		{
			name: "bare token at a line end, CRLF line break",
			in:   "Use xoxb-SYNTHETIC-WRAP-\r\n00-NOT-A-TOKEN\r\nfor the bot.",
			want: "Use [redacted]\r\nfor the bot.",
		},
		{
			// The first token is whole, so its line break is no wrap; the
			// search must still find the wrap that starts on the next line.
			name: "a whole token, then a wrapped one on the next line",
			in:   "bot: xoxb-SYNTHETIC-WHOLE-00-NOT-A-TOKEN\nxoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN",
			want: "bot: [redacted]\n[redacted]",
		},
		{
			name: "two wrapped tokens on consecutive lines",
			in:   "xoxb-SYNTHETIC-ONE-\n00-NOT-A-TOKEN\nxoxb-SYNTHETIC-TWO-\n00-NOT-A-TOKEN",
			want: "[redacted]\n[redacted]",
		},
		{
			name: "rest closed by a bracket",
			in:   "the bot [xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN] is set",
			want: "the bot [[redacted]] is set",
		},
		{
			name: "rest closed by a parenthesis",
			in:   "(token xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN)",
			want: "(token [redacted])",
		},
		{
			name: "rest closed by a brace",
			in:   "{token xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN}",
			want: "{token [redacted]}",
		},
		{
			name: "rest closed by an angle bracket",
			in:   "<token xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN>",
			want: "<token [redacted]>",
		},
		{
			name: "rest followed by trailing spaces or a tab before its line's end",
			in:   "slack-bot-token = xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN \t\nchannel = #alerts",
			want: "slack-bot-token = [redacted] \t\nchannel = #alerts",
		},
		{
			name: "rest followed by a trailing space at the end of the text",
			in:   "use xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN ",
			want: "use [redacted] ",
		},
		{
			name: "OAuth access token wrapped at a dot",
			in:   "use ya29.SYNTHETIC0123456789abcdef.\nNOTATOKEN0123456789abcdef",
			want: "use [redacted]",
		},
		{
			name: "wrapped token after an auth scheme word leaves no stray bracket",
			in:   "bearer ya29.SYNTHETIC0123456789abcdef.\nNOTATOKEN0123456789abcdef",
			want: "bearer [redacted]",
		},
		{
			name: "hyphen-wrapped token after an auth scheme word leaves no stray bracket",
			in:   "Authorization: Bearer xoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN",
			want: "Authorization: Bearer [redacted]",
		},
		{
			name: "fine-grained GitHub token wrapped at an underscore",
			in:   "token github_pat_11SYNTHETIC0123_\nabcdefghijklmnopQRSTUV",
			want: "token [redacted]",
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

// What follows a token that does not end in a joiner, or a line that does
// not start with the rest of a value, is the answer's own text and stays.
func TestScrubKeepsTheLineAfterAnUnwrappedToken(t *testing.T) {
	cases := []struct {
		name, in, want string
	}{
		{
			name: "token ends in a letter: the next line is prose",
			in:   "Use xoxb-SYNTHETIC-WRAP-00-NOT-A-TOKEN\nThen restart the notifier.",
			want: "Use [redacted]\nThen restart the notifier.",
		},
		{
			name: "next line is a list item",
			in:   "token: xoxb-SYNTHETIC-WRAP-\n- restart the notifier",
			want: "token: [redacted]\n- restart the notifier",
		},
		{
			name: "next line is blank",
			in:   "token: xoxb-SYNTHETIC-WRAP-\n\nRestart the notifier.",
			want: "token: [redacted]\n\nRestart the notifier.",
		},
		{
			// A whole token may end in a joiner (base64url values do). A
			// key on the next line is the answer's, and its value is
			// redacted by the key rules, not swallowed into the token.
			name: "token ending in an underscore, then a key line",
			in:   "token: AIzaSyD-SYNTHETIC0123456789abcdefghij_\npassword: hunter2-synthetic",
			want: "token: [redacted]\npassword: [redacted]",
		},
		{
			name: "token ending in an underscore, then an env assignment",
			in:   "GOOGLE_API_KEY=AIzaSyD-SYNTHETIC0123456789abcdefghij_\nDB_PASSWORD=hunter2-synthetic",
			want: "GOOGLE_API_KEY=[redacted]\nDB_PASSWORD=[redacted]",
		},
		{
			name: "token ending in a dot, then a JSON key line",
			in:   "{\"token\": \"ya29.a0SyntheticAccessToken0123.\",\n\"client_secret\": \"synthetic-client-secret\"}",
			want: "{\"token\": \"[redacted]\",\n\"client_secret\": \"[redacted]\"}",
		},
		{
			name: "token ending in a hyphen, then a sentence",
			in:   "Token: AIzaSyD-SYNTHETIC0123456789abcdefghi-\nRestart the pod afterwards.",
			want: "Token: [redacted]\nRestart the pod afterwards.",
		},
		{
			name: "token ending in an underscore, then a URL",
			in:   "key AIzaSyD-SYNTHETIC0123456789abcdefghij_\nhttps://console.example.test/keys",
			want: "key [redacted]\nhttps://console.example.test/keys",
		},
		{
			name: "token ending in an underscore, then a command",
			in:   "AIzaSyD-SYNTHETIC0123456789abcdefghij_\nkubectl get pods",
			want: "[redacted]\nkubectl get pods",
		},
		{
			name: "token ending in a hyphen, then a short name and a sentence",
			in:   "Token: AIzaSyD-SYNTHETIC0123456789abcdefghi-\nnode-1 is affected.",
			want: "Token: [redacted]\nnode-1 is affected.",
		},
		{
			name: "token ending in a hyphen, then a long word with no digit",
			in:   "Token: AIzaSyD-SYNTHETIC0123456789abcdefghi-\nnotification settings changed.",
			want: "Token: [redacted]\nnotification settings changed.",
		},
		{
			name: "token ending in a hyphen, then a capitalised word",
			in:   "Token: AIzaSyD-SYNTHETIC0123456789abcdefghi-\nKubernetes upgrades are paused.",
			want: "Token: [redacted]\nKubernetes upgrades are paused.",
		},
		{
			name: "token at a sentence's end, then a sentence opening with a comma",
			in:   "Your token is ya29.a0SyntheticAccessToken0123.\nAfterwards, restart.",
			want: "Your token is [redacted]\nAfterwards, restart.",
		},
		{
			name: "token ending in a dot, then a numbered step",
			in:   "Use ya29.a0SyntheticAccessToken0123.\n2. Restart the pod.",
			want: "Use [redacted]\n2. Restart the pod.",
		},
		{
			name: "the token is the last thing in the text",
			in:   "token: xoxb-SYNTHETIC-WRAP-",
			want: "token: [redacted]",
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

// A value one rule already redacted is not read again as a value by
// another: the prose rule's value class stops before "]", so it took the
// marker's head for a value and left a stray "]" behind (#8092).
func TestScrubWritesTheMarkerOnceAfterAKeyAndAnEqualsSign(t *testing.T) {
	for _, in := range []string{
		"token = xoxb-SYNTHETIC-WRAP-00-NOT-A-TOKEN",
		"slack-bot-token = xoxb-SYNTHETIC-WRAP-00-NOT-A-TOKEN",
		"the password is [redacted]",
		"token = [redacted]",
	} {
		got := Scrub(in, nil)
		if strings.Count(got, "]") != 1 || !strings.HasSuffix(got, Redacted) {
			t.Fatalf("Scrub(%q) = %q, want one marker at the end and no stray bracket", in, got)
		}
		if again := Scrub(got, nil); again != got {
			t.Fatalf("Scrub is not idempotent on %q: %q", got, again)
		}
	}
}

// A tool result's token is tracked whole whether or not the result wraps
// it, and a key on the line after a token that ends in a joiner still has
// its value tracked (#8092).
func TestCollectToolResultTracksAroundAWrap(t *testing.T) {
	var s Seen
	s.CollectToolResult(terminalResult(t, "GOOGLE_API_KEY: AIzaSyD-SYNTHETIC0123456789abcdefghij_\nDB_PASSWORD: hunter2-synthetic\n"))
	if got := Scrub("Log in with hunter2-synthetic.", &s); got != "Log in with [redacted]." {
		t.Fatalf("the password under the next line's key was not tracked: %q", got)
	}
	if !s.Has("AIzaSyD-SYNTHETIC0123456789abcdefghij_") {
		t.Fatalf("the whole token was not tracked; seen holds %q", s.Values())
	}

	var w Seen
	w.CollectToolResult(terminalResult(t, "slack-bot-token: xoxb-SYNTHETIC-WRAP-\n  00-NOT-A-TOKEN\n"))
	if !w.Has("xoxb-SYNTHETIC-WRAP-") {
		t.Fatalf("the wrapped token's head was not tracked; seen holds %q", w.Values())
	}
	if !w.Has("xoxb-SYNTHETIC-WRAP-00-NOT-A-TOKEN") {
		t.Fatalf("the wrapped token was not tracked joined; seen holds %q", w.Values())
	}
}

// A whole token that ends in a joiner, then a line whose run is followed by
// more text: that line is the answer's own, and every key on it keeps its
// value's redaction (#8092). Each value here is redacted on main. (A
// "the_password is ..." line is not: the prose rule wants the word on its
// own, on main as here.)
func TestScrubKeepsTheKeyOnTheLineAfterATokenEndingInAJoiner(t *testing.T) {
	const tok = "AIzaSyD-SYNTHETIC0123456789abcdefghij_"
	for _, next := range []string{
		`client_secret = "hunter2-synthetic"`,
		"client_secret = hunter2-synthetic",
		"client_secret\t= hunter2-synthetic",
		"aws_secret_access_key : hunter2-synthetic",
		"API_TOKEN := hunter2-synthetic",
		`secret_token => "hunter2-synthetic"`,
		"mysql-client-8 -phunter2-synthetic",
		// A key whose opening mark is missing or on the line before: a
		// closing mark, then the separator.
		`password": "hunter2-synthetic"`,
		`password': 'hunter2-synthetic'`,
		"api_key`: `hunter2-synthetic`",
		"password**: hunter2-synthetic",
		`DB_PASSWORD"="hunter2-synthetic"`,
		`password" : "hunter2-synthetic"`,
	} {
		for _, lead := range []string{"api_key = ", "token: ", "key "} {
			in := lead + tok + "\n" + next
			got := Scrub(in, nil)
			if strings.Contains(got, "hunter2-synthetic") {
				t.Errorf("Scrub(%q) = %q: the next line's value leaked", in, got)
			}
			if strings.Contains(got, tok) {
				t.Errorf("Scrub(%q) = %q: the token leaked", in, got)
			}
		}
	}
}

func TestCollectToolResultTracksAKeyAfterWhitespaceOnTheNextLine(t *testing.T) {
	var s Seen
	s.CollectToolResult(terminalResult(t, "api_key = AIzaSyD-SYNTHETIC0123456789abcdefghij_\nclient_secret = hunter2-synthetic\n"))
	if got := Scrub("Log in with hunter2-synthetic.", &s); got != "Log in with [redacted]." {
		t.Fatalf("the value under the next line's key was not tracked: %q (seen %q)", got, s.Values())
	}
}

// A closing bracket then a separator on the line after a token that ends in
// a joiner is a key, not the token's rest: the line is left whole for the
// key rules, as before the wrap rule.
func TestScrubLeavesAKeyClosedByABracketOnTheLineAfterAToken(t *testing.T) {
	const lead = "token: AIzaSyD-SYNTHETIC0123456789abcdefghij_\n"
	for _, next := range []string{
		"password]: hunter2-synthetic",
		"secret}= hunter2-synthetic",
		"password) : hunter2-synthetic",
		"key> = hunter2-synthetic",
	} {
		got := Scrub(lead+next, nil)
		if want := "token: [redacted]\n" + next; got != want {
			t.Errorf("Scrub(%q)\n     got %q\n    want %q", lead+next, got, want)
		}
	}
}

// Only a line's end or a closing bracket ends a wrapped token's rest: a
// quote or a backtick does not, so a quoted or code-span value's rest is
// left as before the wrap rule.
func TestScrubTakesNoRestClosedByAQuoteOrABacktick(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"the value \"xoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN\" is set", "the value \"[redacted]\n00-NOT-A-TOKEN\" is set"},
		{"use `xoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN` here", "use `[redacted]\n00-NOT-A-TOKEN` here"},
	} {
		if got := Scrub(tc.in, nil); got != tc.want {
			t.Errorf("Scrub(%q)\n     got %q\n    want %q", tc.in, got, tc.want)
		}
	}
}

// A secret noun on the line after a token that ends in a joiner is a label
// for the line below it, not the token's rest: the prose rule still reads
// the noun and redacts the value after it.
func TestScrubLeavesASecretNounOnTheLineAfterATokenToTheProseRule(t *testing.T) {
	const lead = "Use sk-SYNTHETIC0123456789abcdef-\n"
	for _, tail := range []string{
		"password\nis hunter2-synthetic",
		"password\n= hunter2-synthetic",
		"token\nis hunter2-synthetic",
		"api_key\nwas hunter2-synthetic",
		"credential\nshould be hunter2-synthetic",
		"Secret\r\n= hunter2-synthetic",
		"db.password\nis hunter2-synthetic",
		"x-token\nis hunter2-synthetic",
		"admin.secret\n= hunter2-synthetic",
		"password\nis \"" + strings.Repeat("Q", 1100) + "hunter2-synthetic\"",
		"password" + strings.Repeat(" ", 1100) + "\nis hunter2-synthetic",
	} {
		in := lead + tail
		got := Scrub(in, nil)
		if strings.Contains(got, "hunter2-synthetic") {
			t.Errorf("Scrub(%q) = %q: the value after the noun leaked", in, got)
		}
		if strings.Contains(got, "SYNTHETIC0123456789abcdef") {
			t.Errorf("Scrub(%q) = %q: the token leaked", in, got)
		}
	}
}

// A run that is the token's rest stays taken when the line after it starts
// a prose secret: the prose rule reads that line on its own.
func TestScrubTakesTheRestBeforeAProseSecretOnTheNextLine(t *testing.T) {
	in := "Use xoxb-SYNTHETIC-WRAPPED-\n00NOTATOKEN\npassword is hunter2-synthetic"
	got := Scrub(in, nil)
	if want := "Use [redacted]\npassword is [redacted]"; got != want {
		t.Errorf("Scrub(%q)\n     got %q\n    want %q", in, got, want)
	}
}

// A value that is already a redaction marker in another letter case, such as
// the "[REDACTED]" the credential broker writes into a tool result an answer
// quotes, is left as it is: the key/value, prose and auth-scheme rules'
// value classes stop before "]", so each read "[REDACTED" as a value and
// left the marker's "]" behind (#8920). A code-spanned or quoted marker is
// replaced whole, bracket included.
func TestScrubLeavesAnUpperCaseMarkerWhole(t *testing.T) {
	for in, want := range map[string]string{
		"token=[REDACTED]":                 "token=[REDACTED]",
		"token = [REDACTED]":               "token = [REDACTED]",
		"- `token`: [REDACTED]":            "- `token`: [REDACTED]",
		"token: [REDACTED]":                "token: [REDACTED]",
		"token: `[REDACTED]`":              "token: `[redacted]`",
		"| token | [REDACTED] |":           "| token | [REDACTED] |",
		"password=[Redacted]":              "password=[Redacted]",
		`"token": "[REDACTED]"`:            `"token": "[redacted]"`,
		"api_key=[REDACTED] next=1":        "api_key=[REDACTED] next=1",
		"the token is [REDACTED]":          "the token is [REDACTED]",
		"Bearer [REDACTED]":                "Bearer [REDACTED]",
		"Authorization: Bearer [REDACTED]": "Authorization: Bearer [REDACTED]",
		"token: [REDACTED], user: bob":     "token: [redacted]",
	} {
		got := Scrub(in, nil)
		if got != want {
			t.Errorf("Scrub(%q) = %q, want %q", in, got, want)
		}
		if strings.Contains(got, "]]") {
			t.Errorf("Scrub(%q) = %q, a stray bracket", in, got)
		}
		if again := Scrub(got, nil); again != got {
			t.Errorf("Scrub is not idempotent on %q: %q", got, again)
		}
	}
}

// The marker check reads only a whole marker: a value that merely starts
// like one is still a value.
func TestScrubStillRedactsAValueThatOnlyStartsLikeAMarker(t *testing.T) {
	for _, in := range []string{
		"token=[REDACTEDSYNTHETICnotatoken0123",
		"the token is [REDACTSYNTHETICnotatoken0123",
		"Bearer [REDACTEDSYNTHETICnotatoken0123",
	} {
		got := Scrub(in, nil)
		if strings.Contains(got, "SYNTHETIC") {
			t.Errorf("Scrub(%q) = %q, the value kept", in, got)
		}
	}
}

// A marker with more text after it on a line-leading key's line is not the
// whole value: the text may be a credential written after it, so the line's
// rest is redacted as it was before the marker check took any letter case
// (#8920).
func TestScrubRedactsTextAfterAMarkerOnALineLeadingKey(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	for _, in := range []string{
		"token: [REDACTED] " + v,
		"token: [REDACTED]" + v,
		"password: [REDACTED] hunter2" + v,
		"secret: [REDACTED]/" + v,
		"token: [REDACTED], " + v,
		"token: [REDACTED]." + v,
		"Authorization: Bearer [REDACTED]" + v,
		"Authorization: Bearer [REDACTED]." + v,
		"token: [REDACTED] a=" + v,
		"Authorization: Bearer [REDACTED] next=1 " + v,
	} {
		got := Scrub(in, nil)
		if strings.Contains(got, "SYNTHETIC") {
			t.Errorf("Scrub(%q) = %q, the text after the marker kept", in, got)
		}
	}
}

// Under a credential env name, a value with a marker in it and more text is
// still read as a value, in any letter case of the marker (#8920).
func TestScrubRedactsANamedValueThatHoldsAMarkerAndMore(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	for _, in := range []string{
		"- name: API_TOKEN\n  value: [REDACTED]" + v,
		"- name: API_TOKEN\n  value: \"[REDACTED]" + v + "\"",
		"{\"name\": \"API_TOKEN\", \"value\": \"[REDACTED] " + v + "\"}",
	} {
		got := Scrub(in, nil)
		if strings.Contains(got, "SYNTHETIC") {
			t.Errorf("Scrub(%q) = %q, the value kept", in, got)
		}
	}
}

// A code span after a prose credential word that holds a marker and more
// text is the value, and is redacted whole, as it was before the marker
// check took any letter case. A span that holds only the marker is left
// (#8920).
func TestScrubRedactsACodeSpannedProseValueThatHoldsAMarkerAndMore(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	for _, in := range []string{
		"the token is `[REDACTED] " + v + "`",
		"the token is `[REDACTED]" + v + "`",
		"the password is `[Redacted] hunter2" + v + "`",
		"Note: the token is `[REDACTED] " + v + "` today.",
	} {
		got := Scrub(in, nil)
		if strings.Contains(got, "SYNTHETIC") {
			t.Errorf("Scrub(%q) = %q, the value kept", in, got)
		}
	}
	for in, want := range map[string]string{
		"the token is `[REDACTED]`": "the token is `[REDACTED]`",
		"the token is [REDACTED]":   "the token is [REDACTED]",
	} {
		if got := Scrub(in, nil); got != want {
			t.Errorf("Scrub(%q) = %q, want %q", in, got, want)
		}
	}
}

// A value glued straight onto a marker, or a token written after one behind
// a scheme word, is redacted (#9090). The auth-scheme rule returned as soon
// as its value started with a marker, and the key=value and prose rules'
// value classes stopped at the marker's "]", so the value after it passed.
func TestScrubRedactsAValueGluedOntoAMarker(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	for in, keep := range map[string]string{
		"send it as Bearer [REDACTED]" + v + " please": " please",
		"the token is [REDACTED]" + v:                  "the token is ",
		"api_key=[REDACTED]" + v:                       "api_key=",
		"Bearer [REDACTED] " + v:                       "Bearer [REDACTED] ",
	} {
		got := Scrub(in, nil)
		if strings.Contains(got, "SYNTHETIC") {
			t.Errorf("Scrub(%q) = %q, the value kept", in, got)
		}
		if !strings.Contains(got, keep) {
			t.Errorf("Scrub(%q) = %q, lost %q", in, got, keep)
		}
		if strings.Contains(got, "]]") {
			t.Errorf("Scrub(%q) = %q, a stray bracket", in, got)
		}
		if again := Scrub(got, nil); again != got {
			t.Errorf("Scrub is not idempotent on %q: %q", got, again)
		}
	}
}

// The forms #9090 names as already caught stay caught: quoted JSON, a
// code-spanned value and an Authorization header line.
func TestScrubStillRedactsAGluedValueInTheFormsAlreadyCaught(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	for _, in := range []string{
		`{"token": "[REDACTED]` + v + `"}`,
		"token: `[REDACTED]" + v + "`",
		"'Authorization: Bearer [REDACTED]" + v + "'",
	} {
		got := Scrub(in, nil)
		if strings.Contains(got, "SYNTHETIC") {
			t.Errorf("Scrub(%q) = %q, the value kept", in, got)
		}
		if strings.Contains(got, "]]") {
			t.Errorf("Scrub(%q) = %q, a stray bracket", in, got)
		}
	}
}

// With nothing glued on, a marker is left as it is, and a plain word after
// it behind a scheme word is not taken for a credential.
func TestScrubLeavesAMarkerWithNothingGluedOn(t *testing.T) {
	for _, in := range []string{
		"send it as Bearer [REDACTED] please",
		"the token is [REDACTED].",
		"api_key=[REDACTED], next",
		"api_key=[REDACTED]. Then retry.",
		"Bearer [REDACTED]! Then retry.",
	} {
		if got := Scrub(in, nil); got != in {
			t.Errorf("Scrub(%q) = %q, want it unchanged", in, got)
		}
	}
}

// Glued text ends at a second marker or an earlier rule's placeholder, so
// neither is read as part of the value and no "]" is left behind; a value
// after a doubled marker on an Authorization line is still redacted, as on
// main. It ends at a query's "&" as well, and sentence punctuation after the
// value stays.
func TestScrubEndsGluedTextAtAMarkerAQueryParameterOrPunctuation(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	for in, want := range map[string]string{
		"Authorization: Bearer [REDACTED][REDACTED]" + v:             "Authorization: Bearer [redacted]",
		"the token is [REDACTED][redacted]":                          "the token is [REDACTED][redacted]",
		"password=[REDACTED]&user=bob":                               "password=[REDACTED]&user=bob",
		"api_key=[REDACTED]" + v + ".":                               "api_key=[redacted].",
		"Bearer [REDACTED] " + v + ".":                               "Bearer [REDACTED] [redacted].",
		"Bearer [REDACTED]-- then":                                   "Bearer [REDACTED]-- then",
		"api_key=[REDACTED]" + v + "[" + v:                           "api_key=[redacted]",
		"api_key=[REDACTED]" + v + "&" + v:                           "api_key=[redacted]",
		`DB_PASSWORD=[REDACTED]\nAPI_TOKEN='` + v + `'`:              `DB_PASSWORD=[REDACTED]\nAPI_TOKEN='[redacted]'`,
		`DB_PASSWORD=[REDACTED]\nAPI_TOKEN: ` + v:                    `DB_PASSWORD=[REDACTED]\nAPI_TOKEN: [redacted]`,
		"api_key=[REDACTED]" + v + "==":                              "api_key=[redacted]",
		"api_key=[REDACTED]" + v + "/x.y=z":                          "api_key=[redacted]",
		`api_key=[REDACTED]` + v + `\n` + v:                          "api_key=[redacted]",
		"api_key=[REDACTED]" + v + "|" + v:                           "api_key=[redacted]",
		"api_key=[REDACTED]|token: " + v:                             "api_key=[REDACTED]|token: [redacted]",
		"api_key=[REDACTED]" + v + "|API_TOKEN='" + v + "'":          "api_key=[redacted]|API_TOKEN='[redacted]'",
		"the token is [REDACTED]/password: " + v:                     "the token is [REDACTED]/password: [redacted]",
		"Bearer [REDACTED]#client_secret=\"" + v + "\"":              "Bearer [REDACTED]#client_secret=\"[redacted]\"",
		"api_key=[REDACTED]" + v + ".password=" + v:                  "api_key=[redacted]",
		"api_key=[REDACTED]" + v + "/name: x":                        "api_key=[redacted]: x",
		`api_key=[REDACTED]` + v + `\tAPI_TOKEN=` + v:                `api_key=[redacted]\tAPI_TOKEN=[redacted]`,
		`DB_PASSWORD=[REDACTED]\nHost: db`:                           `DB_PASSWORD=[REDACTED]\nHost: db`,
		`api_key=[REDACTED]` + v + `\xname=1`:                        "api_key=[redacted]",
		"api_key=[REDACTED]DB_PASSWORD=" + v:                         "api_key=[REDACTED]DB_PASSWORD=[redacted]",
		`api_key=[REDACTED]` + v + `\tnext`:                          "api_key=[redacted]",
		`DB_PASSWORD=[REDACTED]\n2FA_TOKEN='` + v + `'`:              `DB_PASSWORD=[REDACTED]\n2FA_TOKEN='[redacted]'`,
		"user=bob|password=[REDACTED]|token=\"" + v + "\"":           "user=bob|password=[REDACTED]|token=\"[redacted]\"",
		"x&token: " + v + " api_key=[REDACTED]" + v + "&token: " + v: "x&token: [redacted] api_key=[redacted]&token: [redacted]",
		`DB_PASSWORD=[REDACTED]\r\nAPI_TOKEN=` + v:                   `DB_PASSWORD=[REDACTED]\r\nAPI_TOKEN=[redacted]`,
	} {
		got := Scrub(in, nil)
		if got != want {
			t.Errorf("Scrub(%q) = %q, want %q", in, got, want)
		}
		if strings.Contains(got, "]]") {
			t.Errorf("Scrub(%q) = %q, a stray bracket", in, got)
		}
	}
}

// The marker an earlier rule wrote for a credential is this package's own:
// the text after it, up to a blank or not, is left as written. Each input
// here has no marker of its own.
func TestScrubLeavesTheTextAfterAnEarlierRulesMarker(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	for in, want := range map[string]string{
		"|web|Bearer " + v + "|running|":                      "|web|Bearer [redacted]|running|",
		"kubectl get pods --token " + v + "|grep Running":     "kubectl get pods --token [redacted]|grep Running",
		"level=info|auth=Bearer " + v + "|request_id=42|ok=1": "level=info|auth=Bearer [redacted]|request_id=42|ok=1",
	} {
		got := Scrub(in, nil)
		if got != want {
			t.Errorf("Scrub(%q) = %q, want %q", in, got, want)
		}
		if again := Scrub(got, nil); again != got {
			t.Errorf("Scrub is not idempotent on %q: %q, then %q", in, got, again)
		}
	}
}

// A credential key's whole value is still taken whole when it starts with a
// marker and has a value glued on and more after it: the key-value rule
// reads it before the marker pass could cut it at the marker. A second scrub
// changes nothing: the next word is not read after this package's own
// marker.
func TestScrubTakesAKeyedValueWholeBehindAGluedMarker(t *testing.T) {
	const v = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"
	const w = "SYNTHETICw9k2m4n6p8q1r3s5t7uY"
	for in, want := range map[string]string{
		"Authorization: Bearer [REDACTED]" + v + " " + w:                                  "Authorization: Bearer [redacted]",
		"Authorization: Bearer [REDACTED]" + v + ", " + w:                                 "Authorization: Bearer [redacted]",
		"Authorization: Bearer [REDACTED] " + v + " " + w:                                 "Authorization: Bearer [redacted]",
		"Proxy-Authorization: Basic [REDACTED]" + v + " " + w:                             "Proxy-Authorization: Basic [redacted]",
		"token: Bearer [REDACTED]" + v + " " + w:                                          "token: Bearer [redacted]",
		`{"Authorization": "Bearer [REDACTED]` + v + " " + w + `"}`:                       `{"Authorization": "Bearer [redacted]"}`,
		"curl -H 'Authorization: Bearer [REDACTED]" + v + " " + w + "' https://x.example": "curl -H 'Authorization: Bearer [redacted]' https://x.example",
	} {
		got := Scrub(in, nil)
		if got != want {
			t.Errorf("Scrub(%q) = %q, want %q", in, got, want)
		}
	}
	for _, in := range []string{"Bearer " + v + " " + w, "Bearer [REDACTED]" + v + " " + w} {
		once := Scrub(in, nil)
		if again := Scrub(once, nil); again != once {
			t.Errorf("Scrub is not idempotent on %q: %q, then %q", in, once, again)
		}
	}
}

// A marker that ends its line, or that only closing punctuation follows, is
// the whole value (markerIsWholeValue, #9007): it is left as it is, and the
// next line is not read as its value.
func TestScrubLeavesAMarkerAtALineEndOrBeforePunctuation(t *testing.T) {
	for in, want := range map[string]string{
		"api_key=[REDACTED]\nnext line": "api_key=[REDACTED]\nnext line",
		"api_key=[REDACTED].":           "api_key=[REDACTED].",
		"(api_key=[REDACTED])":          "(api_key=[REDACTED])",
	} {
		if got := Scrub(in, nil); got != want {
			t.Errorf("Scrub(%q) = %q, want %q", in, got, want)
		}
	}
}
