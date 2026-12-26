package answerscrub

import (
	"math"
	"slices"
	"strings"
	"testing"
)

// A run of key=value pairs with no blank between them, joined by a mark such
// as &, |, / or #: a later pair whose value opens with a quote is read as
// its own pair, so that value is read under the key in front of it. Every
// value is synthetic.
func TestScrubInlineSecretsReadsEachPairInARunOfPairs(t *testing.T) {
	for _, c := range []struct{ name, in, want string }{
		{"a pipe", `user=bob|password=x|token="quietpasture"`, `user=bob|password=[redacted]"[redacted]"`},
		{"a slash", `conn: password=x/token='quietpasture'`, `conn: password=[redacted]'[redacted]'`},
		{"a hash", `https://x.example/cb?password=x#token='quietpasture'`, `https://x.example/cb?password=[redacted]'[redacted]'`},
		{"an ampersand", `password=x&token="quietpasture"`, `password=[redacted]"[redacted]"`},
		{"four pairs", `a=1&password=x&token="quietpasture"&secret='morningfog'`, `a=1&password=[redacted]"[redacted]"&secret='[redacted]'`},
		{"escaped quotes, in a JSON string", `{"q": "password=x&token=\"quietpasture\""}`, `{"q": "password=[redacted]\"[redacted]\""}`},
		{"no closing quote", `password=x&token='quietpasture`, `password=[redacted]'[redacted]`},
		// A later key with a hyphen, a dot or an underscore is read whole.
		{"a later key with a hyphen", `password=x&api-key='quietpasture'`, `password=[redacted]'[redacted]'`},
		{"a later key with a dot", `password=x&tls.key="quietpasture"`, `password=[redacted]"[redacted]"`},
		{"a later key with an underscore", `password=x&token_value="quietpasture"`, `password=[redacted]"[redacted]"`},
		// The quote opens a value: an even count of its kind stands before
		// it on its line.
		{"two quotes before the run", `a="1" password=x&token="quietpasture"`, `a="1" password=[redacted]"[redacted]"`},
		{"a quote on the line before", "it's set\npassword=x&token='quietpasture'", "it's set\npassword=[redacted]'[redacted]'"},
		{"the other kind of quote is open", `echo "password=x&token='quietpasture'"`, `echo "password=[redacted]'[redacted]'"`},
		{"an apostrophe inside a word before the run", `it's password=x&token='quietpasture'`, `it's password=[redacted]'[redacted]'`},
		// A quote that closes a quoted text opens no value.
		{"a closing quote", `curl "https://h.example/cb?password=x&token=" and paste`, `curl "https://h.example/cb?password=[redacted]" and paste`},
		{"a closing escaped quote", `{"cmd": "echo \"password=x&token=\" done"}`, `{"cmd": "echo \"password=[redacted]\" done"}`},
		{"a closing quote on a line with apostrophes", `Don't put 'password=x&token=' in the URL, since it's logged.`, `Don't put 'password=[redacted]' in the URL, since it's logged.`},
		// A later key that names no credential keeps its value. A comma ends
		// a value, so the pair after it is read in its turn. A base64 pad
		// sign is part of its value.
		{"a later plain pair", `password=x&name="bob"`, `password=[redacted]"bob"`},
		{"a comma", `password=x,token='quietpasture'`, `password=[redacted],token='[redacted]'`},
		{"a base64 value with one pad sign", `PGPASSWORD=YWJjZGVmZ2g= psql -h db`, `PGPASSWORD=[redacted] psql -h db`},
	} {
		got := ScrubInline(c.in)
		if got != c.want {
			t.Errorf("%s: ScrubInline(%q) = %q, want %q", c.name, c.in, got, c.want)
		}
		if again := ScrubInline(got); again != got {
			t.Errorf("%s: a second ScrubInline changes %q to %q", c.name, got, again)
		}
	}
}

// Text with the same joiners and no credential value in it comes back as it
// is: a table row, a shell pipe, a path, a URL fragment, a query string.
func TestScrubInlineSecretsKeepsTextBetweenJoiners(t *testing.T) {
	for _, in := range []string{
		"| name | region | note |\n| --- | --- | --- |\n| db | us-east1 | key: primary |",
		"kubectl get pods | grep api | wc -l",
		"the file /etc/app/config.d/token-ttl.conf has mode=0644",
		"see https://x.example/docs/auth#token-lifetime for ttl=3600",
		`https://x.example/cb?state=abc&code='q1'#frag='x'`,
		`mode=fast&tokenizer='bert'`,
		`mode=fast&ntoken='abc'`,
	} {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// A pair that stands inside a later pair's quoted value is read too: its
// value is tracked under its own key, and so is the quoted value around it.
func TestScrubInlineKVSecretsTracksAPairInsideALaterPairsValue(t *testing.T) {
	var tracked []string
	in := `password=x&token="password=quietpasture and more"`
	got := scrubInlineKVSecrets(in, func(v string) { tracked = append(tracked, v) })
	if want := `password=[redacted]"[redacted]"`; got != want {
		t.Errorf("scrubInlineKVSecrets(%q) = %q, want %q", in, got, want)
	}
	for _, want := range []string{"password=quietpasture and more", "quietpasture"} {
		if !slices.Contains(tracked, want) {
			t.Errorf("scrubInlineKVSecrets(%q) tracks %q, want %q among them", in, tracked, want)
		}
	}
}

// lineQuotes.opensAt says of each place, asked in the order of the text,
// whether a quote stands there and opens a quoted text. A ^ in a row marks a
// place that is asked; it is not part of the text.
func TestLineQuotesOpensAt(t *testing.T) {
	for _, c := range []struct {
		name, marked string
		want         []bool
	}{
		{"a pair of quotes, two times", `^"a^" ^"b^"`, []bool{true, false, true, false}},
		{"the two quote characters are counted apart", `'a ^"b^" ^'c`, []bool{true, false, false}},
		{"an apostrophe inside a word is no quote", `it's ^'b^' don't ^'c`, []bool{true, false, true}},
		{"a line break starts a new count", "\"a\n^\"b^\"", []bool{true, false}},
		{"an escaped quote is counted apart from a plain one", `\"a ^"b^" ^\"c ^\"d`, []bool{true, false, false, true}},
		{"no quote at the place", `"a" ^b`, []bool{false}},
		{"the end of the text", `"a" ^`, []bool{false}},
	} {
		text := strings.ReplaceAll(c.marked, "^", "")
		var quotes lineQuotes
		at, asked := 0, 0
		for _, part := range strings.Split(c.marked, "^")[:strings.Count(c.marked, "^")] {
			at += len(part)
			if got := quotes.opensAt(text, at); got != c.want[asked] {
				t.Errorf("%s: opensAt(%q, %d) = %v, want %v", c.name, text, at, got, c.want[asked])
			}
			asked++
		}
		if asked != len(c.want) {
			t.Errorf("%s: the row marks %d places and wants %d answers", c.name, asked, len(c.want))
		}
	}
}

// tailKeyStart finds a key and its separator at the end of a value, and
// says where the key starts.
func TestTailKeyStart(t *testing.T) {
	for _, c := range []struct {
		value string
		start int
		ok    bool
	}{
		{"x&token=", len("x&"), true},
		{"x|api-key:", len("x|"), true},
		{"token=", 0, true},
		{"x&token", 0, false},
		{"x&=", 0, false},
		{"=", 0, false},
		{"", 0, false},
	} {
		start, ok := tailKeyStart(c.value)
		if ok != c.ok || ok && start != c.start {
			t.Errorf("tailKeyStart(%q) = %d, %v, want %d, %v", c.value, start, ok, c.start, c.ok)
		}
	}
}

// isKVKeyByte and kvSeparators hold the bytes inlineKVSecretPattern takes in
// a key and for a separator, so a later key is cut where the pattern cuts it.
func TestKVKeyBytesAndSeparatorsAreThePatterns(t *testing.T) {
	for i := 0; i <= math.MaxUint8; i++ {
		b := string([]byte{byte(i)})
		m := inlineKVSecretPattern.FindStringSubmatch(b + "=")
		if inKey := m != nil && m[2] == b; inKey != isKVKeyByte(byte(i)) {
			t.Errorf("isKVKeyByte(%q) = %v, the pattern takes it in a key: %v", b, !inKey, inKey)
		}
		m = inlineKVSecretPattern.FindStringSubmatch("k" + b + "v")
		if isSep := m != nil && m[5] == b; isSep != strings.Contains(kvSeparators, b) {
			t.Errorf("kvSeparators holds %q: %v, the pattern takes it for a separator: %v", b, !isSep, isSep)
		}
	}
}
