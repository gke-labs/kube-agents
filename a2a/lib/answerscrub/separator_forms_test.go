package answerscrub

import (
	"regexp"
	"strings"
	"testing"
	"unicode/utf8"
)

// separatorFormsValue is the synthetic value the separator tests look for.
const separatorFormsValue = "SYNTHq7mX2vR9tL4wN8zB"

// separatorFormsKeys are keys the key/value rule reads, in several
// spellings: the last byte is a letter, a digit or an underscore.
var separatorFormsKeys = []string{"password", "Authorization", "api_key", "DB_PASSWORD", "client_secret", "token", "PASSWORD2", "password_"}

// separatorFormsRests are what stands after a separator: a value, bare, in
// a sentence or quoted, and text that the rule keeps after a key.
var separatorFormsRests = []string{
	separatorFormsValue,
	separatorFormsValue + " was used",
	`"` + separatorFormsValue + `" end`,
	"(none)",
	"********",
	"$DB_PASSWORD",
	"next is the list link",
	"header is set by the proxy",
}

// separatorFormsScrubs are the scrubs each text is read with, each as a
// caller publishes it: the scrub, then the steps after the last scrub.
var separatorFormsScrubs = map[string]func(string) string{
	"ScrubInline":  func(s string) string { return afterLastScrub(ScrubInline(s)) },
	"Scrub":        func(s string) string { return afterLastScrub(Scrub(s, nil)) },
	"oneLineTwice": oneLineTwice,
}

// afterLastScrub is the steps a caller runs after its last scrub of a text.
func afterLastScrub(out string) string {
	return ScrubMarkerBracketRuns(ScrubKeySeparatorForms(out))
}

// oneLineTwice is a text as a one-line title carries it: scrubbed, its
// white space folded to single blanks, scrubbed again, and then the steps
// after the last scrub.
func oneLineTwice(s string) string {
	return afterLastScrub(Scrub(strings.Join(strings.Fields(Scrub(s, nil)), " "), nil))
}

// checkReadsAs scrubs written with each scrub and compares it with the
// scrub of reference, where from stands in reference and to in written.
// The value is in neither result, the result is valid UTF-8, and a second
// scrub changes nothing.
func checkReadsAs(t *testing.T, written, reference, from, to string) {
	t.Helper()
	for name, scrub := range separatorFormsScrubs {
		got := scrub(written)
		if strings.Contains(got, separatorFormsValue) {
			t.Errorf("%s(%q) = %q, keeps the value", name, written, got)
		}
		if !utf8.ValidString(got) {
			t.Errorf("%s(%q) = %q, not valid UTF-8", name, written, got)
		}
		if want := strings.Replace(scrub(reference), from, to, 1); got != want {
			t.Errorf("%s(%q)\n got %q\nwant %q, as %q reads", name, written, got, want, reference)
		}
		if again := scrub(got); again != got {
			t.Errorf("%s is not idempotent on %q: %q, then %q", name, written, got, again)
		}
	}
}

// An arrow straight after a key is the key's separator, as an arrow after
// a blank is: the two spellings give the same text but for that blank.
func TestArrowStraightAfterAKeyIsItsSeparator(t *testing.T) {
	for _, key := range separatorFormsKeys {
		for _, arrow := range []string{"->", "=>", "→", "⇒"} {
			for _, rest := range append([]string{"`" + separatorFormsValue + "` end"}, separatorFormsRests...) {
				for _, lead := range []string{"", "the ", "- "} {
					checkReadsAs(t, lead+key+arrow+" "+rest, lead+key+" "+arrow+" "+rest, key+" "+arrow, key+arrow)
				}
			}
		}
	}
}

// A run of backticks between a key and its colon, with no run on the line
// to pair with, reads as a code span's closing run: the key/value rule
// reads the key and its colon as it does with no run there.
func TestBackticksBetweenAKeyAndItsColon(t *testing.T) {
	for _, key := range separatorFormsKeys {
		for _, ticks := range []string{"`", "``"} {
			for _, rest := range separatorFormsRests {
				for _, lead := range []string{"", "the ", "- "} {
					checkReadsAs(t, lead+key+ticks+": "+rest, lead+key+": "+rest, key+":", key+ticks+":")
				}
			}
		}
	}
}

// The two forms on a one-line title: a key at the end of a run after a
// marker, its value on the next line, folded onto one line.
func TestSeparatorFormsOnAOneLineTitle(t *testing.T) {
	for in, want := range map[string]string{
		"host: [redacted]]abc12345xAuthorization->\n" + separatorFormsValue + " was used":  "host: [redacted]-> [redacted] was used",
		"host: [redacted]]abc12345xAuthorization ->\n" + separatorFormsValue + " was used": "host: [redacted] -> [redacted] was used",
		"host: [redacted]]abc12345xCookie=>\n" + separatorFormsValue + " was used":         "host: [redacted]=> [redacted] was used",
		"host: [redacted]]abc12345xAuthorization`:\n" + separatorFormsValue + " was used":  "host: [redacted]`: [redacted] was used",
		"host: [redacted]]abc12345xAuthorization:\n" + separatorFormsValue + " was used":   "host: [redacted]: [redacted] was used",
	} {
		if got := oneLineTwice(in); got != want {
			t.Errorf("oneLineTwice(%q)\n got %q\nwant %q", in, got, want)
		}
	}
}

// Text with an arrow or a backtick that is no key's separator is as it
// was, byte for byte: an arrow inside an expression or between words that
// name no credential, and a lone backtick that is not between a key and
// its colon.
func TestSeparatorFormsLeaveOtherTextAsItIs(t *testing.T) {
	for _, in := range []string{
		"use a->b and ptr->field here",
		"`a->b` and `x => y` in code",
		"```\nptr->field = x => y\n```",
		"token->Get(ctx) returns the client",
		"password->hash is computed by the server",
		"secret->data is a field",
		"the build-> deploy flow is described above",
		"step1-> step2-> step3 is the order",
		"A=> B means that A implies B",
		"f(x)-> y and g[i]-> z",
		"10-> 20 retries",
		"x_count-> 5 and y_count-> 6",
		"a lone ` backtick in a value",
		"set width`: 10 in the note",
		"the note`: see above",
		"use `kubectl get` output: foo",
		"time`: 10:30 and size`: 12",
	} {
		for name, scrub := range separatorFormsScrubs {
			want := in
			if name == "oneLineTwice" {
				want = strings.Join(strings.Fields(in), " ")
			}
			if got := scrub(in); got != want {
				t.Errorf("%s(%q) = %q, want it as it is", name, in, got)
			}
		}
	}
}

// The step with the two forms reads the text that the rules above it have
// finished, and it only adds: a value that a rule takes whole stays whole,
// also with a form in it; a row of a listing keeps the cells that the
// listing rule redacts; and a marker stays as it is.
func TestSeparatorFormsAddToWhatTheRulesFind(t *testing.T) {
	for in, want := range map[string]string{
		"password: abc123 then-> " + separatorFormsValue:                                          "password: [redacted]",
		"password: abc123 note`: " + separatorFormsValue:                                          "password: [redacted]",
		"password: abc123 token-> " + separatorFormsValue + " and more":                           "password: [redacted]",
		"password: abc123 token`: " + separatorFormsValue + " and more":                           "password: [redacted]",
		"see token-> [REDACTED] and more":                                                         "see token-> [REDACTED] and more",
		"see token`: [redacted] and more":                                                         "see token`: [redacted] and more",
		"see token-> ([REDACTED]) and more":                                                       "see token-> ([REDACTED]) and more",
		"see token`: ([REDACTED]) and more":                                                       "see token`: ([REDACTED]) and more",
		"NAME     PASSWORD     NOTE\nweb      hunter2pw    token-> " + separatorFormsValue + "\n": "NAME     PASSWORD     NOTE\nweb      [redacted]    token-> [redacted]\n",
		"user,password,comment\nroot,Zx81kQpLm9,old token`: " + separatorFormsValue + "\n":        "user,password,comment\nroot,[redacted],old token`: [redacted]\n",
	} {
		for _, name := range []string{"ScrubInline", "Scrub"} {
			scrub := separatorFormsScrubs[name]
			if got := scrub(in); got != want {
				t.Errorf("%s(%q)\n got %q\nwant %q", name, in, got, want)
			}
		}
	}
}

// A Unicode arrow is one character of three bytes. A redaction of the read
// with the two forms that ends at one takes it whole, so the text stays
// valid UTF-8.
func TestSeparatorFormsLeaveValidText(t *testing.T) {
	for _, arrow := range []string{"→", "⇒"} {
		for in, want := range map[string]string{
			"password" + arrow + " api_key" + arrow + " " + separatorFormsValue: "password" + arrow + " [redacted]",
			"see token" + arrow + " " + separatorFormsValue + arrow + " done":   "see token" + arrow + " [redacted] done",
			"token=" + separatorFormsValue + arrow + " done":                    "token=[redacted] done",
			"see password" + arrow + " my.token" + arrow + " done":              "see password" + arrow + " [redacted] done",
		} {
			for name, scrub := range separatorFormsScrubs {
				got := scrub(in)
				if !utf8.ValidString(got) || got != want {
					t.Errorf("%s(%q)\n got %q\nwant %q", name, in, got, want)
				}
			}
		}
	}
}

// The two patterns take a word whose last byte is a letter, a digit or an
// underscore: an arrow straight after it with a blank or a tab after the
// arrow, and a run of backticks straight after it with a colon straight
// after the run.
func TestKeySeparatorFormPatterns(t *testing.T) {
	for _, c := range []struct {
		pattern *regexp.Regexp
		text    string
		match   bool
	}{
		{markdownKeyArrowPattern, "name-> x", true},
		{markdownKeyArrowPattern, "name2=>\tx", true},
		{markdownKeyArrowPattern, "name_→ x", true},
		{markdownKeyArrowPattern, "name -> x", false},
		{markdownKeyArrowPattern, "name->field", false},
		{markdownKeyArrowPattern, "name--> x", false},
		{markdownKeyArrowPattern, "name.-> x", false},
		{markdownKeyTickPattern, "name`: x", true},
		{markdownKeyTickPattern, "name2``: x", true},
		{markdownKeyTickPattern, "name_`:x", true},
		{markdownKeyTickPattern, "name`= x", false},
		{markdownKeyTickPattern, "name` : x", false},
		{markdownKeyTickPattern, "name-`: x", false},
		{markdownKeyTickPattern, "name.`: x", false},
	} {
		if got := c.pattern.MatchString(c.text); got != c.match {
			t.Errorf("%q on %q: match = %v, want %v", c.pattern, c.text, got, c.match)
		}
	}
}

// normalizeKeySeparatorForms reads a form only straight after a key that
// the key/value rule reads, and only where the text does not read as a pair
// already.
func TestKeySeparatorFormsAreReadOnlyAfterAKey(t *testing.T) {
	for _, c := range []struct {
		text string
		read bool
	}{
		{"token-> x", true},
		{"token=> x", true},
		{"token→ x", true},
		{"token⇒\tx", true},
		{"PASSWORD2-> x", true},
		{"password_-> x", true},
		{"PGPASSWORD_-> x", true},
		{"my.token-> x", true},
		{`"text\ntoken-> x"`, true},
		{"token`: x", true},
		{"token``: x", true},
		{"PASSWORD2`: x", true},
		{"password_`: x", true},
		{`"text\ttoken` + "`: x\"", true},
		{"`token`: x", false},
		{"token -> x", false},
		{"token: x", false},
		{"step-> x", false},
		{"note`: x", false},
		{`"text\nstep-> x"`, false},
	} {
		if _, _, _, read := normalizeKeySeparatorForms(c.text); read != c.read {
			t.Errorf("normalizeKeySeparatorForms(%q): read = %v, want %v", c.text, read, c.read)
		}
	}
}
