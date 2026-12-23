package answerscrub

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"
)

// A JSON string holds its line breaks as backslash escapes. Each step of the
// chain reads such a string a line at a time. Every value is synthetic.

// stringLineShape is a text and the values the chain must mask in it.
type stringLineShape struct {
	name, in string
	values   []string
}

var stringLineShapes = []stringLineShape{
	{"a private key under tls.key",
		`{"tls.key":"-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\nBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj\n-----END PRIVATE KEY-----\n","name":"web"}`,
		[]string{"MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", "BKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"}},
	{"a private key under data",
		`{"data":"-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAu1SU1LfVLPHCozMx\nH2Mo4lgOEePzNm0tRgeLezV6ffAt0gun\n-----END RSA PRIVATE KEY-----"}`,
		[]string{"MIIEpAIBAAKCAQEAu1SU1LfVLPHCozMx", "H2Mo4lgOEePzNm0tRgeLezV6ffAt0gun"}},
	{"a chain of two certificates under ca.crt",
		`{"ca.crt":"-----BEGIN CERTIFICATE-----\nMIIDdzCCAl+gAwIBAgIEAgAAuTANBgkq\nhkiG9w0BAQUFADBaMQswCQYDVQQGEwJJ\n-----END CERTIFICATE-----\n-----BEGIN CERTIFICATE-----\nRTESMBAGA1UEChMJQmFsdGltb3JlMRMw\nEQYDVQQLEwpDeWJlclRydXN0MSIwIAYD\n-----END CERTIFICATE-----\n"}`,
		[]string{"MIIDdzCCAl+gAwIBAgIEAgAAuTANBgkq", "hkiG9w0BAQUFADBaMQswCQYDVQQGEwJJ", "RTESMBAGA1UEChMJQmFsdGltb3JlMRMw", "EQYDVQQLEwpDeWJlclRydXN0MSIwIAYD"}},
	{"a base64 value over three lines under token",
		`{"token":"ZXlKaGJHY2lPaUpTVXpJMU5pSXNJbXRw\nWkNJNklqRTJOelE1TlRBM01qa3hNVEl3\nTnpRME1UTTNNREF3TmpVd01EZ3hPVEF6"}`,
		[]string{"ZXlKaGJHY2lPaUpTVXpJMU5pSXNJbXRw", "WkNJNklqRTJOelE1TlRBM01qa3hNVEl3", "TnpRME1UTTNNREF3TmpVd01EZ3hPVEF6"}},
	{"a password over two lines",
		`{"password":"quietpasture42\nmorningfog17","user":"app"}`,
		[]string{"quietpasture42", "morningfog17"}},
	{"a password line in a ConfigMap value",
		`{"config.yaml":"server:\n  port: 8080\ndb:\n  password: quietpasture42\n  user: app\n"}`,
		[]string{"quietpasture42"}},
	{"a kubeconfig client key on one line",
		`{"stdout":"users:\n- name: admin\n  user:\n    client-key-data: LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQo=\n"}`,
		[]string{"LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQo="}},
	{"an Authorization line, then a marker with a run on the next line",
		`{"c":"Authorization: Bearer Zq7kPx2mV9wL4tN8\n[redacted]]Rk3vQ9mLp2Xr7Wn5\nnext"}`,
		[]string{"Zq7kPx2mV9wL4tN8", "Rk3vQ9mLp2Xr7Wn5"}},
	{"an Authorization line, then another line",
		`{"c":"Authorization: Bearer Vq8nW2cYq5Ld7Hs\nnext line"}`,
		[]string{"Vq8nW2cYq5Ld7Hs"}},
}

// nestedStringShapes are JSON texts written inside a JSON string: their keys
// and values stand between escaped quotes, which are no line escapes.
var nestedStringShapes = []stringLineShape{
	{"a password", `{"log":"{\"password\":\"quietpasture42\"}"}`, []string{"quietpasture42"}},
	{"a token", `{"log":"{\"token\":\"Rk3vQ9mLp2Xr7Wn5\",\"n\":1}"}`, []string{"Rk3vQ9mLp2Xr7Wn5"}},
	{"an Authorization header", `{"log":"{\"headers\":{\"Authorization\":\"Bearer Zq7kPx2mV9wL4tN8\"}}"}`, []string{"Zq7kPx2mV9wL4tN8"}},
	{"a password, then a line", `{"log":"{\"password\":\"quietpasture42\"}\nnext"}`, []string{"quietpasture42"}},
}

// checkChainMasks runs both callers' chains over each shape: no value is
// left, valid JSON stays valid, and the result is a fixed point of the
// chain.
func checkChainMasks(t *testing.T, shapes []stringLineShape) {
	t.Helper()
	for _, c := range shapes {
		for chain, scrub := range map[string]func(string) string{"inline": gatewayScrub, "scrub": executorScrub} {
			out := scrub(c.in)
			for _, v := range c.values {
				if strings.Contains(out, v) {
					t.Errorf("%s (%s chain): %q is left in %q", c.name, chain, v, out)
				}
			}
			if json.Valid([]byte(c.in)) && !json.Valid([]byte(out)) {
				t.Errorf("%s (%s chain): the result is not valid JSON: %q", c.name, chain, out)
			}
			if again := gatewayScrub(out); again != out {
				t.Errorf("%s (%s chain): the chain changes its own result:\n once %q\nagain %q", c.name, chain, out, again)
			}
		}
	}
}

func TestTheChainReadsAJSONStringALineAtATime(t *testing.T) {
	checkChainMasks(t, stringLineShapes)
}

func TestTheChainKeepsNestedEscapedJSONTogether(t *testing.T) {
	checkChainMasks(t, nestedStringShapes)
}

// The marker after a line ends that line's value; the next line is read on
// its own, and the closing quote and what follows it stay.
func TestTheChainEndsAValueAtAStringLineEscape(t *testing.T) {
	for _, c := range []struct{ in, want string }{
		{`{"c":"Authorization: Bearer Zq7kPx2mV9wL4tN8\n[redacted]]Rk3vQ9mLp2Xr7Wn5\nnext"}`, `{"c":"Authorization: Bearer [redacted]\n[redacted]\nnext"}`},
		{`{"c":"user: bob\ntoken: Rk3vQ9mLp2Xr7Wn5\nport: 5432","n":1}`, `{"c":"user: bob\ntoken: [redacted]\nport: 5432","n":1}`},
	} {
		for _, scrub := range []func(string) string{gatewayScrub, executorScrub} {
			if got := scrub(c.in); got != c.want {
				t.Errorf("chain(%q) = %q, want %q", c.in, got, c.want)
			}
		}
	}
}

// The split points: line and control escapes inside a string literal, and
// no other escape.
func TestStringLiteralsSplitAtLineAndControlEscapesOnly(t *testing.T) {
	for _, c := range []struct {
		in    string
		split bool
	}{
		{`{"c":"a\nb"}`, true},
		{`{"c":"a\r\nb"}`, true},
		{`{"c":"a\tb"}`, true},
		{`{"c":"a\fb"}`, true},
		{`{"c":"a` + bs + `u000ab"}`, true},
		{`{"c":"a` + bs + `u2028b"}`, true},
		{`{"c":"a\"b\"c"}`, false},
		{`{"c":"a\\nb"}`, false},
		{`{"c":"a\/b"}`, false},
		{`{"c":"a` + bs + `u0026b"}`, false},
		{`re.compile(r"\btoken=(\w+)")`, false},
		{`a\nb outside a string`, false},
		{"\"a\nb\\nc", false},
	} {
		if got := hasStringLineEscape(c.in); got != c.split {
			t.Errorf("hasStringLineEscape(%q) = %v, want %v", c.in, got, c.split)
		}
	}
}

// todaysScrub is Scrub on a text read whole.
func todaysScrub(text string) string {
	out := scrubLastStepOf(scrubInlineJoinedJWTs(text), lastStepTexts{parts: jwtJoinedParts(text)})
	given, glued := gluedAuthorizationCredentials(text)
	return scrubGluedAuthorizationLast(out, lastStepTexts{creds: given, gluedAuth: glued})
}

// A text with no line or control escape inside a string literal takes each
// step's path over the whole text, unchanged.
func TestATextWithNoStringLineEscapeIsReadWhole(t *testing.T) {
	texts := []string{
		"token=Rk3vQ9mLp2Xr7Wn5",
		`{"password":"quietpasture42","user":"app"}`,
		`{"log":"{\"password\":\"quietpasture42\"}"}`,
		"Authorization: Bearer Zq7kPx2mV9wL4tN8\n[redacted]]Rk3vQ9mLp2Xr7Wn5\nnext",
		`HOST=db\nPASSWORD=quietpasture`,
		`{"c":"a\\nb password=quietpasture42"}`,
		`{"url":"https:\/\/u:quietpasture42@example.test\/x"}`,
		`re.compile(r"\btoken=(\w+)")`,
		"-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----",
	}
	texts = append(texts, fixedPointCorpus(9847, 3000)...)
	for _, x := range texts {
		if hasStringLineEscape(x) {
			continue
		}
		if got, want := ScrubInline(x), scrubInlineCore(x); got != want {
			t.Errorf("ScrubInline(%q) = %q, want %q", x, got, want)
		}
		if got, want := Scrub(x, nil), todaysScrub(x); got != want {
			t.Errorf("Scrub(%q) = %q, want %q", x, got, want)
		}
		in := ScrubInline(x)
		if hasStringLineEscape(in) {
			continue
		}
		if got, want := ScrubKeySeparatorForms(in), scrubKeySeparatorFormsCore(in); got != want {
			t.Errorf("ScrubKeySeparatorForms(%q) = %q, want %q", in, got, want)
		}
		if got, want := ScrubMarkerBracketRuns(in), scrubMarkerBracketRunsCore(in); got != want {
			t.Errorf("ScrubMarkerBracketRuns(%q) = %q, want %q", in, got, want)
		}
	}
}

// Over the fixed-point corpus written as JSON string values, the chain's
// result is a fixed point of the chain, the gateway's pass changes nothing
// in what an executor publishes, and no more results are invalid JSON than
// the chain over each text read whole gives.
func TestTheChainSettlesOnTextsWrittenAsJSONStrings(t *testing.T) {
	split, broken, brokenWhole := 0, 0, 0
	for i, x := range fixedPointCorpus(9847, 3000) {
		b, _ := json.Marshal(map[string]string{"c": x})
		in := string(b)
		if hasStringLineEscape(in) {
			split++
		}
		e := executorScrub(in)
		if g := gatewayScrub(e); g != e {
			t.Errorf("text %d: the gateway's pass changed the executor's output:\n executor %q\n  gateway %q", i, e, g)
		}
		once := gatewayScrub(in)
		if twice := gatewayScrub(once); twice != once {
			t.Errorf("text %d: the chain is not a fixed point:\n  once %q\n twice %q", i, once, twice)
		}
		if !json.Valid([]byte(once)) {
			broken++
		}
		if !json.Valid([]byte(gatewayScrubWhole(in))) {
			brokenWhole++
		}
	}
	if broken > brokenWhole {
		t.Errorf("%d results are not valid JSON, more than the %d of the chain over each text read whole", broken, brokenWhole)
	}
	if split < 1000 {
		t.Fatalf("%d texts hold a string line escape, want at least 1000", split)
	}
}

// gatewayScrubWhole is the gateway's chain over a text read whole.
func gatewayScrubWhole(s string) string {
	return scrubMarkerBracketRunsCore(scrubKeySeparatorFormsCore(scrubInlineCore(s)))
}

// chainGives holds both callers' chains to want over each input.
func chainGives(t *testing.T, rows map[string]string) {
	t.Helper()
	for in, want := range rows {
		for chain, scrub := range map[string]func(string) string{"inline": gatewayScrub, "scrub": executorScrub} {
			if got := scrub(in); got != want {
				t.Errorf("%s chain(%q) = %q, want %q", chain, in, got, want)
			}
		}
	}
}

// Within a string, a block from a "-----BEGIN " line through its "-----END "
// line is masked, and a base64 line straight after a masked line: only the
// text inside the string, the quotes and what follows them kept.
func TestTheChainMasksABlockOfStringLines(t *testing.T) {
	chainGives(t, map[string]string{
		`{"content":"-----BEGIN CERTIFICATE-----\nMIIDdzCCAl+gAwIBAgIEAgAAuTANBgkq\nhkiG9w0BAQUFADBaMQswCQYDVQQGEwJJ\n-----END CERTIFICATE-----","next":"kept"}`: `{"content":"[redacted]","next":"kept"}`,
		`{"content":"cert:\n-----BEGIN CERTIFICATE-----\nMIIDdzCCAl+gAwIBAgIEAgAAuTANBgkq\n-----END CERTIFICATE-----\ndone","n":1}`:                              `{"content":"cert:\n[redacted]\ndone","n":1}`,
		`{"content":"  -----BEGIN CERTIFICATE-----\n  MIIDdzCCAl+gAwIBAgIEAgAAuTANBgkq\n  hkiG9w0BAQUFADBaMQswCQYDVQQGEwJJ"}`:                                    `{"content":"[redacted]"}`,
		`{"log":"password: [redacted]\nQUJDREVGR0hJSktMTU5PUFFSU1RV\nWFlaYWJjZGVmZ2hpamtsbW5vcHFy\nshort","n":1}`:                                                `{"log":"password: [redacted]\n[redacted]\n[redacted]\nshort","n":1}`,
	})
}

// A string under a JSON key that names a credential outright is masked from
// its opening quote to its closing quote, across its lines.
func TestTheChainMasksAKeyedStringOverItsLines(t *testing.T) {
	chainGives(t, map[string]string{
		`{"password":"quietpasture42\n[redacted]]Rk3vQ9mLp2Xr7Wn5\nmorningfog17","user":"app"}`: `{"password":"[redacted]","user":"app"}`,
		`{"db_password" : "quiet pasture\nmorning fog", "user":"app"}`:                          `{"db_password" : "[redacted]", "user":"app"}`,
		`[{"apiToken":"Rk3vQ9mLp2Xr7Wn5\n[redacted]\nZq7kPx2mV9wL4tN8"},{"n":1}]`:               `[{"apiToken":"[redacted]"},{"n":1}]`,
	})
}

// TestLiteralTailReadsAnEscapedBackslashBeforeAQuote: a quote after an
// escaped backslash closes the literal, so the text after it is the tail.
func TestLiteralTailReadsAnEscapedBackslashBeforeAQuote(t *testing.T) {
	for in, want := range map[string]string{
		// The last quote closes a literal that ends in an escaped backslash.
		`{"a":"x\\"`:   "",
		`{"a":"x\\" b`: " b",
		// An escaped quote is not a closing quote.
		`{"a":"x\"y`:     `x\"y`,
		`no quotes here`: "no quotes here",
	} {
		if got := literalTail(in); got != want {
			t.Errorf("literalTail(%q) = %q, want %q", in, got, want)
		}
	}
}

// A value written as printable \u escapes (as JSON encoders that keep to
// ASCII write other characters) is one word to the floor: on a line after
// a split, it is masked where the text read whole masks it.
func TestTheChainMasksAValueWrittenAsUnicodeEscapes(t *testing.T) {
	const value = bs + `u00e9` + bs + `u00e8` + bs + `u00ea` + bs + `u00eb` + bs + `u00ee` + bs + `u00ef` + bs + `u00f4`
	const cjk = bs + `u5bc6` + bs + `u7801` + bs + `u5b89` + bs + `u5168`
	for _, in := range []string{
		`{"c": "password=\n` + value + `"}`,
		`{"c": "password=abc\n` + value + `"}`,
		`{"c": "password=` + bs + `u0000` + value + `"}`,
		`{"c": "X_PASSWORD=\r\n` + cjk + `"}`,
		`{"c": "password=a\/b\n` + value + `"}`,
	} {
		for chain, scrub := range map[string]func(string) string{"inline": gatewayScrub, "scrub": executorScrub} {
			out := scrub(in)
			for _, v := range []string{value, cjk, bs + `u00e9`, bs + `u5bc6`} {
				if strings.Contains(out, v) {
					t.Errorf("%s chain(%q) = %q, leaves %q", chain, in, out, v)
				}
			}
			if !json.Valid([]byte(out)) {
				t.Errorf("%s chain(%q) = %q, not valid JSON", chain, in, out)
			}
		}
	}
}

// A mask on a line after a split never takes the backslash of an escaped
// quote and leaves the quote bare: the result stays valid JSON, and the
// value is still masked.
func TestTheChainKeepsAnEscapedQuoteAfterAMaskedValue(t *testing.T) {
	for _, in := range []string{
		`{"c":"x\nBearer abcdefgh123\"x\""}`,
		`{"c":"x\nmysql -pabcdefgh123\"x\" db"}`,
		`{"c":"run\nAuthorization: Basic abcdefgh123\"\nnext"}`,
		// A literal ending in an escaped backslash: its closing quote is bare.
		`{"c":"x\nBearer abcdefgh123\\","d":"Bearer abcdefgh123\"y\""}`,
	} {
		for chain, scrub := range map[string]func(string) string{"inline": gatewayScrub, "scrub": executorScrub} {
			out := scrub(in)
			if !json.Valid([]byte(out)) {
				t.Errorf("%s chain(%q) = %q, not valid JSON", chain, in, out)
			}
			if strings.Contains(out, "abcdefgh123") {
				t.Errorf("%s chain(%q) = %q, leaves the value", chain, in, out)
			}
			if again := gatewayScrub(out); again != out {
				t.Errorf("%s chain(%q): not a fixed point:\n once %q\nagain %q", chain, in, out, again)
			}
		}
	}
}

// A text that is no JSON, with escaped quotes and a line escape, settles in
// one pass of the chain.
func TestTheChainSettlesEscapedQuotesBeforeALineEscape(t *testing.T) {
	for _, in := range []string{
		`token:\"Authorization:\"Bearer vfnAYqk\"\npassword=C`,
	} {
		for chain, scrub := range map[string]func(string) string{"inline": gatewayScrub, "scrub": executorScrub} {
			out := scrub(in)
			if again := gatewayScrub(out); again != out {
				t.Errorf("%s chain(%q): not a fixed point:\n once %q\nagain %q", chain, in, out, again)
			}
		}
	}
}

// A text whose escapes stand outside any literal is read whole, and a mask
// that takes an escaped quote's backslash can pair its quotes differently,
// putting an escape inside a literal. The step reads that output split in
// the same pass, so a second pass changes nothing.
func TestTheChainSettlesATextReadWhole(t *testing.T) {
	for _, in := range []string{
		`"-password Authorization: Bearer abcdefgh123\""-password y\nghp_SYNTHabcdefgh1234\`,
		`"note Bearer abcdefgh123\"" key=v\tnext`,
	} {
		for chain, scrub := range map[string]func(string) string{"inline": gatewayScrub, "scrub": executorScrub} {
			out := scrub(in)
			if strings.Contains(out, "abcdefgh123") {
				t.Errorf("%s chain(%q) = %q, leaves the value", chain, in, out)
			}
			if again := gatewayScrub(out); again != out {
				t.Errorf("%s chain(%q): not a fixed point:\n once %q\nagain %q", chain, in, out, again)
			}
		}
	}
}

// The re-read of a text read whole stays linear: a text whose mask leaves a
// quote bare, so that every one of its many escapes then stands inside a
// literal and the step re-reads it split. Eight times the lines may take at
// most sixteen times as long (the best of three tries each).
func TestTheChainReReadsATextReadWholeInLinearTime(t *testing.T) {
	largeInput(t)
	text := func(n int) string {
		return `"-password Authorization: Bearer abcdefgh123\""` + strings.Repeat(`-password y\n`, n) + `\`
	}
	best := func(s string) time.Duration {
		d := time.Duration(1 << 62)
		for range 3 {
			start := time.Now()
			_ = executorScrub(s)
			d = min(d, time.Since(start))
		}
		return d
	}
	small, large := best(text(250)), best(text(2000))
	t.Logf("250 lines %v, 2000 lines %v", small, large)
	if large > 16*small+50*time.Millisecond {
		t.Errorf("2000 lines took %v, more than sixteen times 250 lines' %v", large, small)
	}
	if out := executorScrub(text(2000)); strings.Contains(out, "abcdefgh123") || gatewayScrub(out) != out {
		t.Errorf("2000 lines: value left %v, fixed point %v", strings.Contains(out, "abcdefgh123"), gatewayScrub(out) == out)
	}
}

// The chain stays linear in the lines of a JSON string whose every line
// gives the last step a credential: four times the lines may take at most
// eight times as long (the best of three tries each).
func TestTheChainReadsManyStringLinesInLinearTime(t *testing.T) {
	largeInput(t)
	text := func(lines int) string {
		var b strings.Builder
		b.WriteString(`{"log":"`)
		for i := range lines {
			fmt.Fprintf(&b, `xAuthorization:Bearer Zq%014d\n`, i)
		}
		b.WriteString(`"}`)
		return b.String()
	}
	best := func(s string) time.Duration {
		d := time.Duration(1 << 62)
		for range 3 {
			start := time.Now()
			_ = gatewayScrub(s)
			d = min(d, time.Since(start))
		}
		return d
	}
	small, large := best(text(500)), best(text(2000))
	t.Logf("500 lines %v, 2000 lines %v", small, large)
	if large > 8*small+50*time.Millisecond {
		t.Errorf("2000 lines took %v, more than eight times 500 lines' %v", large, small)
	}
}

// A line whose every value takes an escaped quote's backslash costs a bounded
// number of passes over its piece: eight times the values may take at most
// sixteen times as long (the best of three tries each).
func TestTheChainRestoresManyEscapedQuotesInLinearTime(t *testing.T) {
	largeInput(t)
	text := func(n int) string {
		return `{"c":"x\n` + strings.Repeat(`Bearer abcdefgh123\" `, n) + `"}`
	}
	best := func(s string) time.Duration {
		d := time.Duration(1 << 62)
		for range 3 {
			start := time.Now()
			_ = gatewayScrub(s)
			d = min(d, time.Since(start))
		}
		return d
	}
	small, large := best(text(500)), best(text(4000))
	t.Logf("500 values %v, 4000 values %v", small, large)
	if large > 16*small+50*time.Millisecond {
		t.Errorf("4000 values took %v, more than sixteen times 500 values' %v", large, small)
	}
	if out := gatewayScrub(text(4000)); !json.Valid([]byte(out)) || strings.Contains(out, "abcdefgh123") {
		t.Errorf("4000 values: valid %v, value left %v", json.Valid([]byte(out)), strings.Contains(out, "abcdefgh123"))
	}
}

// restoreEscapedQuotes looks at a bounded number of markers in a piece: within
// the budget it puts each taken backslash back; past it the piece is left for
// coreFramed to mask with its quotes kept.
func TestRestoringEscapedQuotesStopsAtItsBudget(t *testing.T) {
	piece := func(n int) (in, out string) {
		var i, o strings.Builder
		i.WriteString(`"`)
		o.WriteString(`"`)
		for k := range n {
			fmt.Fprintf(&i, `v%d \"w%d `, k, k)
			fmt.Fprintf(&o, `%s"w%d `, Redacted, k)
		}
		i.WriteString(`"`)
		o.WriteString(`"`)
		return i.String(), o.String()
	}
	in, out := piece(3)
	if got := restoreEscapedQuotes(in, out, bareQuotes(in)); bareQuotes(got) != bareQuotes(in) {
		t.Errorf("3 taken backslashes: %q, want each put back", got)
	}
	in, out = piece(restoreQuoteBudget + 1)
	if got := restoreEscapedQuotes(in, out, bareQuotes(in)); got != out {
		t.Errorf("%d taken backslashes: %q, want the piece left as it was", restoreQuoteBudget+1, got)
	}
}

// Where a piece's scrub changes its quotes and putting back a backslash does
// not restore them, the piece keeps its masks: the text the scrub changed is
// masked with its quotes and escaped quotes kept as they were.
func TestCoreFramedKeepsMasksWhereQuotesCannotBeRestored(t *testing.T) {
	for _, c := range []struct {
		name, piece, from, to string
		lead, trail           bool
		gone                  []string
	}{
		{"a mask takes the closing quote", `Authorization: Bearer Zq7kPx2mV9wL4tN8 tail"}`, `Zq7kPx2mV9wL4tN8 tail"}`, Redacted, true, false, []string{"Zq7kPx2mV9wL4tN8", "tail"}},
		{"a mask takes a quote and an escaped quote", `key: Rk3vQ9mLp2Xr7Wn5 \"q\" end","n":"x`, `Rk3vQ9mLp2Xr7Wn5 \"q\" end"`, Redacted, true, true, []string{"Rk3vQ9mLp2Xr7Wn5", "end"}},
	} {
		core := func(s string) string { return strings.Replace(s, c.from, c.to, 1) }
		out := coreFramed(core, c.piece, c.lead, c.trail)
		for _, g := range c.gone {
			if strings.Contains(out, g) {
				t.Errorf("%s: coreFramed(%q) = %q, leaves %q", c.name, c.piece, out, g)
			}
		}
		if bareQuotes(out) != bareQuotes(c.piece) || strings.Count(out, `\"`) != strings.Count(c.piece, `\"`) {
			t.Errorf("%s: coreFramed(%q) = %q, changes the quotes", c.name, c.piece, out)
		}
		whole := `{"c":"x\n` + out
		if c.trail {
			whole += `"}`
		}
		if !json.Valid([]byte(whole)) {
			t.Errorf("%s: %q is not valid JSON", c.name, whole)
		}
	}
}
