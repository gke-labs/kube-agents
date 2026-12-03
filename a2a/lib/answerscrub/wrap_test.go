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
			name: "GitHub token wrapped at an underscore",
			in:   "token ghp_SyntheticWrap_\nFixture0123456789ab",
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
