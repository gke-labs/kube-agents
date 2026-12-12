package answerscrub

import (
	"slices"
	"strings"
	"testing"
)

// The value of the rows below: made up, and token-shaped (valueTokenShaped).
const prosePairValue = "Synth3tic-Pass-0001"

// scrubsTo holds ScrubInline to each row of rows, and holds that a second
// scrub of a result changes nothing.
func scrubsTo(t *testing.T, rows map[string]string) {
	t.Helper()
	for in, want := range rows {
		got := ScrubInline(in)
		if got != want {
			t.Errorf("ScrubInline(%q) = %q, want %q", in, got, want)
		}
		if again := ScrubInline(got); again != got {
			t.Errorf("ScrubInline(%q) = %q: a second scrub changes it to %q", in, got, again)
		}
	}
}

// TestScrubProseSecretsRedactsThePairsValueUnderASecretKey: a prose value
// that is a secret key with its separator and a value is redacted, and the
// pair's value is redacted as the key/value rule redacts it under that key.
func TestScrubProseSecretsRedactsThePairsValueUnderASecretKey(t *testing.T) {
	scrubsTo(t, map[string]string{
		// A quoted value after =.
		"the token is API_TOKEN='" + prosePairValue + "'":          "the token is [redacted]'[redacted]'",
		`the token is token="` + prosePairValue + `"`:              `the token is [redacted]"[redacted]"`,
		"my password is PASSWORD='" + prosePairValue + "'.":        "my password is [redacted]'[redacted]'.",
		"The **password** is DB_PASSWORD='" + prosePairValue + "'": "The **password** is [redacted]'[redacted]'",
		// A value after a colon.
		"The password is password: " + prosePairValue:                          "The password is [redacted]: [redacted]",
		"The password is db_password: '" + prosePairValue + "'":                "The password is [redacted]: '[redacted]'",
		"the api key is x-api-key: " + prosePairValue:                          "the api key is [redacted]: [redacted]",
		"the token is Authorization: Bearer " + prosePairValue:                 "the token is [redacted]: Bearer [redacted]",
		`the token is "token": "` + prosePairValue + `"`:                       `the token is [redacted]: "[redacted]"`,
		"The password is password: " + prosePairValue + " and the user is bob": "The password is [redacted]: [redacted] and the user is bob",
		// A value that is no token-shaped word, under a key that names the
		// credential itself.
		"The password is password: quietpasture": "The password is [redacted]: [redacted]",
		// A mark left against the key is no part of the key.
		"The secret is ENCRYPTION_KEY_: quietpasture": "The secret is [redacted]: [redacted]",
		// The pair on a later line. A key that opens its line takes the
		// line's rest.
		"The password is:\npassword: " + prosePairValue:                          "The password is:\n[redacted]: [redacted]",
		"The password is:\npassword: " + prosePairValue + " and the user is bob": "The password is:\n[redacted]: [redacted]",
		"The token is:\n\nAPI_TOKEN='" + prosePairValue + "'":                    "The token is:\n\n[redacted]'[redacted]'",
		"Here the secret is\n  client_secret: \"" + prosePairValue + "\"":        "Here the secret is\n  [redacted]: \"[redacted]\"",
		// Inside a JSON string: plain and escaped quotes.
		`{"answer": "The token is API_TOKEN='` + prosePairValue + `'"}`:         `{"answer": "The token is [redacted]'[redacted]'"}`,
		`{"answer": "the token is token=\"` + prosePairValue + `\""}`:           `{"answer": "the token is [redacted]"[redacted]\""}`,
		`{"answer": "The password is password: \"` + prosePairValue + `\""}`:    `{"answer": "The password is [redacted]: \"[redacted]\""}`,
		`{"answer": "The password is db_password: \'` + prosePairValue + `\'"}`: `{"answer": "The password is [redacted]: \'[redacted]\'"}`,
		// The key straight after the backslash escape of a line break or a
		// tab, as a JSON string holds them, also escaped a second time.
		`{"answer": "The password is:\npassword: ` + prosePairValue + `"}`:        `{"answer": "The password is:[redacted]: [redacted]"}`,
		`{"answer": "The password is:\n\nDB_PASSWORD='` + prosePairValue + `'"}`:  `{"answer": "The password is:[redacted]'[redacted]'"}`,
		`{"answer": "The password is:\tpassword: ` + prosePairValue + `"}`:        `{"answer": "The password is:[redacted]: [redacted]"}`,
		`"{\"answer\": \"The password is:\\npassword: ` + prosePairValue + `\"}"`: `"{\"answer\": \"The password is:[redacted]: [redacted]\"}"`,
		// A pair of the first read in front of a pair of the second read,
		// and behind it.
		"API_KEY='" + prosePairValue + "-2' and " + `{"x": "The password is:\npassword: ` + prosePairValue + `"}`:                `API_KEY='[redacted]' and {"x": "The password is:[redacted]: [redacted]"}`,
		`{"x": "The password is:\npassword: ` + prosePairValue + `"}` + " and the token is API_TOKEN='" + prosePairValue + "-2'": `{"x": "The password is:[redacted]: [redacted]"} and the token is [redacted]'[redacted]'`,
		`{"x": "The password is:\npassword: ` + prosePairValue + `"}` + " and API_KEY='" + prosePairValue + "-2'":                `{"x": "The password is:[redacted]: [redacted]"} and API_KEY='[redacted]'`,
		// Two statements in one text.
		"the token is API_TOKEN='" + prosePairValue + "' and the password is DB_PASSWORD='" + prosePairValue + "-2'": "the token is [redacted]'[redacted]' and the password is [redacted]'[redacted]'",
		// A later pair inside the value of the pair, a pair behind it on the
		// line, and a second statement that starts inside the value of the
		// first one: each value is redacted whole.
		`The password is password: token="Synth3tic Pass 0001"`:                           `The password is [redacted]: [redacted]"[redacted]"`,
		"The password is password: " + prosePairValue + " token=" + prosePairValue + "-2": "The password is [redacted]: [redacted] token=[redacted]",
		"the token is API_TOKEN='abc and the password is \"Synth3tic-Pass's-0001\"":       "the token is [redacted]'[redacted]",
		// A key that carries the credential word elsewhere: the value goes
		// when it is token-shaped.
		"the token is token-ttl='" + prosePairValue + "'": "the token is [redacted]'[redacted]'",
		// A prose value that is the credential and reads as a key: it is
		// redacted, and the word after the colon with it.
		"The password is " + prosePairValue + ": Please change it after the first login.": "The password is [redacted]: [redacted] change it after the first login.",
		"The password is correct-horse-password: use it once.":                            "The password is [redacted]: [redacted] it once.",
		"The password is:\npass: hunter secret is " + prosePairValue:                      "The password is:\n[redacted]: [redacted]",
	})
}

// TestScrubProseSecretsRedactsASecondPairInThePairsValue: where the value of
// the pair at the prose value is a second pair, or holds one, the second
// pair's value is redacted as the key/value rule redacts it under that key.
func TestScrubProseSecretsRedactsASecondPairInThePairsValue(t *testing.T) {
	scrubsTo(t, map[string]string{
		// The second key with its separator is the first pair's value; the
		// second pair's value stands behind a blank.
		"the token is API_TOKEN: token: " + prosePairValue:                        "the token is [redacted]: [redacted] [redacted]",
		"the token is API_TOKEN: token= " + prosePairValue:                        "the token is [redacted]: [redacted] [redacted]",
		"the token is API_TOKEN: token: password: " + prosePairValue:              "the token is [redacted]: [redacted] [redacted] [redacted]",
		"The password is:\npassword: token: " + prosePairValue:                    "The password is:\n[redacted]: [redacted]",
		`{"answer": "The password is:\npassword: token: ` + prosePairValue + `"}`: `{"answer": "The password is:[redacted]: [redacted] [redacted]"}`,
		// The second pair's value is in quotes, behind the second key.
		"the token is API_TOKEN: token='" + prosePairValue + "'":                               "the token is [redacted]: [redacted]'[redacted]'",
		`the token is API_TOKEN: x,token="` + prosePairValue + ` more"`:                        `the token is [redacted]: [redacted],token="[redacted]"`,
		`{"answer": "The token is API_TOKEN: token="two words ` + prosePairValue + `"`:         `{"answer": "The token is [redacted]: [redacted]"[redacted]"`,
		`{"answer": "The token is API_TOKEN: Abc12345x=token="one ` + prosePairValue + `" end`: `{"answer": "The token is [redacted]: [redacted]"[redacted]" end`,
		`{"answer": "The token is API_TOKEN=my.token="` + prosePairValue + `"`:                 `{"answer": "The token is [redacted]"[redacted]"`,
		// The first pair's value holds the second pair whole.
		"the token is API_TOKEN: token=" + prosePairValue:                               "the token is [redacted]: [redacted]",
		"the token is API_TOKEN: token:" + prosePairValue + ";" + prosePairValue + "-2": "the token is [redacted]: [redacted]",
		"the token is API_TOKEN: 'Zk3vQ9mLp2Xr7 token=" + prosePairValue + "'":          "the token is [redacted]: '[redacted]'",
		// Two statements, each with a second pair.
		"the token is API_TOKEN: token: " + prosePairValue + " and the password is DB_PASSWORD: password: " + prosePairValue + "-2": "the token is [redacted]: [redacted] [redacted] and the password is [redacted]: [redacted] [redacted]",
		// The second pair's value is a run of pairs: a later pair of the run
		// is redacted with it.
		`the token is API_TOKEN: token: password=x&secret="Synth3tic Pass 0001"`: `the token is [redacted]: [redacted] [redacted]"[redacted]"`,
		// A second pair whose value the key/value rule keeps.
		"the token is API_TOKEN: token: expired": "the token is [redacted]: [redacted] expired",
	})
}

// TestScrubProseSecretsRedactsATokenShapedValueUnderAnotherKey: under a key
// that is no secret key, the prose value is redacted, and the first word of
// the pair's value is redacted as well when it is token-shaped.
func TestScrubProseSecretsRedactsATokenShapedValueUnderAnotherKey(t *testing.T) {
	scrubsTo(t, map[string]string{
		"The token is name: " + prosePairValue:                       "The token is [redacted]: [redacted]",
		"The token is name: " + prosePairValue + ", and more":        "The token is [redacted]: [redacted], and more",
		"The token is name='" + prosePairValue + "', the rest":       "The token is [redacted]'[redacted]', the rest",
		`{"answer": "The token is name=\"` + prosePairValue + `\""}`: `{"answer": "The token is [redacted]"[redacted]\""}`,
		`The token is name: "` + prosePairValue + `" and more`:       `The token is [redacted]: "[redacted]" and more`,
		"The token is name: '" + prosePairValue + " and more'":       "The token is [redacted]: '[redacted] and more'",
		`The token is name: "` + prosePairValue:                      `The token is [redacted]: "[redacted]`,
		"The token is name: \"" + prosePairValue + "\nand a \"":      "The token is [redacted]: \"[redacted]\nand a \"",
		// A quoted value ends at its quote, not at a ; in it.
		`The token is name: "` + prosePairValue + `;v2" and more`:        `The token is [redacted]: "[redacted]" and more`,
		`{"answer": "The token is name: \"` + prosePairValue + `;v2\""}`: `{"answer": "The token is [redacted]: \"[redacted]\""}`,
		// Inside a JSON string: an escaped quote that closes, one that does
		// not, an escaped quote straight behind an unquoted value, and the
		// key after an escaped line break.
		`{"answer": "The token is name: \"` + prosePairValue + `\""}`:    `{"answer": "The token is [redacted]: \"[redacted]\""}`,
		`{"answer": "The token is name: \"` + prosePairValue + `"}`:      `{"answer": "The token is [redacted]: \"[redacted]"}`,
		`"{\"answer\": \"The token is name: ` + prosePairValue + `\"}"`:  `"{\"answer\": \"The token is [redacted]: [redacted]\"}"`,
		`{"answer": "The password is:\nname: ` + prosePairValue + `"}`:   `{"answer": "The password is:[redacted]: [redacted]"}`,
		`{"answer": "The password is:\n\nname: ` + prosePairValue + `"}`: `{"answer": "The password is:[redacted]: [redacted]"}`,
		// A form feed ends the first word.
		"The token is name: " + prosePairValue + "\fmore":                   "The token is [redacted]: [redacted]\fmore",
		"The token is name: \"" + prosePairValue + "\fmore\"":               "The token is [redacted]: \"[redacted]\fmore\"",
		"the token is Zk3vQ9mLp2: abc12345\ftoken\fis\fSynth3tic}Pass-0001": "the token is [redacted]: [redacted]\ftoken\fis\f[redacted]",
		// A first word that starts a pair with a secret key stays whole for
		// the key/value rule.
		"The password is here: DB_PASSWORD='" + prosePairValue + "'": "The password is [redacted]: DB_PASSWORD='[redacted]'",
		"The token is this: API_KEY= " + prosePairValue:              "The token is [redacted]: API_KEY= [redacted]",
		"The token is this: token:abc12345;def67890":                 "The token is [redacted]: token:[redacted]",
		// A secret key inside the first word: its pair is redacted with the
		// word.
		`The token is name: Abc12345x=token="Synth3tic Pass 0001" end`: `The token is [redacted]: [redacted]"[redacted]" end`,
		// A value that is not token-shaped stays.
		"The secret is name: db-credentials":   "The secret is [redacted]: db-credentials",
		"The token is type: Opaque":            "The token is [redacted]: Opaque",
		"The secret is namespace: kube-system": "The secret is [redacted]: kube-system",
		"The token is expires: 2027-01-01":     "The token is [redacted]: 2027-01-01",
		"The token is name:":                   "The token is [redacted]:",
	})
}

// TestScrubProseSecretsReadsNoPairBehindAValueItKeeps: where the prose rule
// redacts no value (a state word), it reads no pair behind it; and a prose
// value that holds its pair's value, or has no pair straight behind it,
// gives the result of the prose value alone.
func TestScrubProseSecretsReadsNoPairBehindAValueItKeeps(t *testing.T) {
	scrubsTo(t, map[string]string{
		"the token is valid: yes":                              "the token is valid: yes",
		"The token is expired: 2026-12-11T10:31:21Z":           "The token is expired: 2026-12-11T10:31:21Z",
		"The password is stored in the vault: see the runbook": "The password is stored in the vault: see the runbook",
		// The prose value holds the pair's value.
		"the token is token=" + prosePairValue:                "the token is [redacted]",
		"the token is `API_TOKEN='" + prosePairValue + "'`":   "the token is `[redacted]`",
		"The password is: `password: " + prosePairValue + "`": "The password is: `[redacted]`",
		// The key/value rule redacts nothing for the pair.
		"the token is token:\nsee the next section":   "the token is [redacted]:\nsee the next section",
		"the token is token: expired":                 "the token is [redacted]: expired",
		"the token is token: expired, see [redacted]": "the token is [redacted]: expired, see [redacted]",
		"the token is token:":                         "the token is [redacted]:",
		// A pair further on is no pair of the prose value.
		"The token is hunter2 and name: " + prosePairValue: "The token is [redacted] and name: " + prosePairValue,
	})
}

// TestScrubProseSecretsReportsThePairsValueToTheSink: the prose rule hands
// its own value to the sink where its noun names a credential outright. It
// hands the pair's value over as well: under a secret key where that key
// names a credential outright, under another key where the noun does.
func TestScrubProseSecretsReportsThePairsValueToTheSink(t *testing.T) {
	for in, want := range map[string][]string{
		"the token is API_TOKEN='" + prosePairValue + "'":    {"API_TOKEN=", prosePairValue},
		"The password is password: " + prosePairValue:        {"password", prosePairValue},
		"The credential is db_password: " + prosePairValue:   {prosePairValue},
		"The password is ENCRYPTION_KEY_: " + prosePairValue: {"ENCRYPTION_KEY_"},
		"the token is token-ttl='" + prosePairValue + "'":    {"token-ttl="},
		// A prose value that holds its pair's value is handed over whole;
		// under a secret key, the pair's value is handed over as well.
		"the token is token=" + prosePairValue: {"token=" + prosePairValue, prosePairValue},
		// A span that both reads of the key/value rule report is handed
		// over one time.
		`{"a": "The password is:\nAPI_TOKEN='` + prosePairValue + `'"}`: {`\nAPI_TOKEN=`, prosePairValue},
		"the token is name=" + prosePairValue:                           {"name=" + prosePairValue},
		"The token is name: " + prosePairValue:                          {"name", prosePairValue},
		"The secret is name: " + prosePairValue:                         nil,
		"The token is expired: 2026-12-11T10:31:21Z":                    nil,
		"The password is " + prosePairValue + ": Please use":            {prosePairValue},
		// A second pair in the value of the first one: its value is handed
		// over as the key/value rule hands it, also where a span of the
		// first pair holds it.
		"the token is API_TOKEN: token: " + prosePairValue:                     {"API_TOKEN", "token:", prosePairValue},
		"the token is API_TOKEN: token=" + prosePairValue:                      {"API_TOKEN", "token=" + prosePairValue, prosePairValue},
		"the token is API_TOKEN: 'Zk3vQ9mLp2Xr7 token=" + prosePairValue + "'": {"API_TOKEN", "Zk3vQ9mLp2Xr7 token=" + prosePairValue, prosePairValue},
	} {
		var seen []string
		scrubProseSecrets(in, func(v string) { seen = append(seen, v) })
		if !slices.Equal(seen, want) {
			t.Errorf("scrubProseSecrets(%q) reported %q to the sink, want %q", in, seen, want)
		}
	}
}

// TestScrubProseSecretsRedactsAPairThatHoldsAnAddedSpan: a pair whose value
// holds the statement is the key/value rule's when the prose rule redacts
// its value alone. Where the prose rule adds a span in that value, it
// redacts the outer pair's value as the key/value rule does.
func TestScrubProseSecretsRedactsAPairThatHoldsAnAddedSpan(t *testing.T) {
	for in, want := range map[string]string{
		`DB_PASSWORD="the token is hunter2secret"`:                `DB_PASSWORD="the token is [redacted]"`,
		`DB_PASSWORD="The token is name: ` + prosePairValue + `"`: `DB_PASSWORD="[redacted]"`,
	} {
		if got := scrubProseSecrets(in, nil); got != want {
			t.Errorf("scrubProseSecrets(%q) = %q, want %q", in, got, want)
		}
		if whole := ScrubInline(in); strings.Contains(whole, prosePairValue) || ScrubInline(whole) != whole {
			t.Errorf("ScrubInline(%q) = %q: the value is in the result, or a second scrub changes it to %q", in, whole, ScrubInline(whole))
		}
	}
}

// TestScrubProseSecretsLeavesAPairThatItsSpansDoNotReach: the prose rule
// alone redacts and reports no value of a pair whose key none of its spans
// reaches. That pair is the key/value rule's, which runs after it.
func TestScrubProseSecretsLeavesAPairThatItsSpansDoNotReach(t *testing.T) {
	other := "DB_PASSWORD='" + prosePairValue + "-2'"
	for in, want := range map[string]struct {
		out  string
		seen []string
	}{
		"the token is hunter2secret and " + other: {"the token is [redacted] and " + other, []string{"hunter2secret"}},
		other + " and the token is hunter2secret": {other + " and the token is [redacted]", []string{"hunter2secret"}},
		// Also where the rule reads a second pair in the value of the pair
		// at its value.
		"the token is API_TOKEN: token: " + prosePairValue + " and " + other: {"the token is [redacted]: [redacted] [redacted] and " + other, []string{"API_TOKEN", "token:", prosePairValue}},
		other + " and the token is API_TOKEN: token: " + prosePairValue:      {other + " and the token is [redacted]: [redacted] [redacted]", []string{"API_TOKEN", "token:", prosePairValue}},
	} {
		var seen []string
		got := scrubProseSecrets(in, func(v string) { seen = append(seen, v) })
		if got != want.out {
			t.Errorf("scrubProseSecrets(%q) = %q, want %q", in, got, want.out)
		}
		if !slices.Equal(seen, want.seen) {
			t.Errorf("scrubProseSecrets(%q) reported %q to the sink, want %q", in, seen, want.seen)
		}
		if whole := ScrubInline(in); strings.Contains(whole, prosePairValue) {
			t.Errorf("ScrubInline(%q) = %q: the value of the pair is in the result", in, whole)
		}
	}
}
