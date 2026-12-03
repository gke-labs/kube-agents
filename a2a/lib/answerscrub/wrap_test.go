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
			name: "JSON string, closing quote after the continuation",
			in:   "{\"slack-bot-token\": \"xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN\", \"channel\": \"alerts\"}",
			want: "{\"slack-bot-token\": \"[redacted]\", \"channel\": \"alerts\"}",
		},
		{
			name: "bare token in prose, CRLF line break",
			in:   "Use xoxb-SYNTHETIC-WRAP-\r\n00-NOT-A-TOKEN for the bot.",
			want: "Use [redacted] for the bot.",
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
			name: "rest closed by markdown emphasis",
			in:   "**xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN**",
			want: "**[redacted]**",
		},
		{
			name: "rest in a markdown table cell",
			in:   "| xoxb-SYNTHETIC-WRAP-\n00-NOT-A-TOKEN | bot |",
			want: "| [redacted] | bot |",
		},
		{
			name: "rest with no digit, mid-sentence",
			in:   "Use xoxb-SYNTHETIC-WRAP-\nNOTaTOKENxyz for the bot.",
			want: "Use [redacted] for the bot.",
		},
		{
			name: "rest with a dash and no digit or capital, mid-sentence",
			in:   "Use xoxb-SYNTHETIC-WRAP-\nnotatoken-xyz for the bot.",
			want: "Use [redacted] for the bot.",
		},
		{
			name: "rest with digits only besides lower case, mid-sentence",
			in:   "Use xoxb-SYNTHETIC-WRAP-\nabcd1234efgh for the bot.",
			want: "Use [redacted] for the bot.",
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
