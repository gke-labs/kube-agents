package answerscrub

import (
	"slices"
	"testing"
)

// bs is a backslash, for a row that spells out a unicode escape: the six
// bytes of such an escape stand in this file as two strings.
const bs = `\`

// Text inside a JSON, Go or shell string holds its line breaks and tabs as
// backslash escapes. The key=value rule reads the pairs of such a text as it
// reads them with real line breaks: a key after the escape opens a line, and
// a value ends where the line does. Every value is synthetic.
func TestScrubInlineSecretsReadsPairsBetweenBackslashEscapes(t *testing.T) {
	for _, c := range []struct{ name, in, want string }{
		// A key straight after the escape.
		{"an escaped line break, quoted", `{"stdout": "HOST=db\nTOKEN='quietpasture'"}`, `{"stdout": "HOST=db\nTOKEN='[redacted]'"}`},
		{"an escaped line break, no quotes", `HOST=db\nPASSWORD=quietpasture`, `HOST=db\nPASSWORD=[redacted]`},
		{"a colon pair", `user: bob\ntoken: quietpasture`, `user: bob\ntoken: [redacted]`},
		{"an escaped tab", `name: db\tSECRET: quietpasture`, `name: db\tSECRET: [redacted]`},
		{"an escaped carriage return", `HOST=db\rTOKEN=quietpasture`, `HOST=db\rTOKEN=[redacted]`},
		{"two escaped line breaks", `user: bob\n\ntoken: quietpasture`, `user: bob\n\ntoken: [redacted]`},
		{"the first text of the string", `\ntoken: quietpasture`, `\ntoken: [redacted]`},
		{"a scheme word in the value", `host: x\nauthorization: Bearer quietpasture`, `host: x\nauthorization: Bearer [redacted]`},
		// A unicode escape inside a value is part of the value.
		{"a unicode escape inside the value", `HOST=db\nPASSWORD=quiet` + bs + `u0026pasture next`, `HOST=db\nPASSWORD=[redacted] next`},
		// The value ends where its line ends.
		{"a later plain pair stays", `{"stdout": "host=db\npassword=quietpasture\nport=5432"}`, `{"stdout": "host=db\npassword=[redacted]\nport=5432"}`},
		{"a passphrase of several words", `{"out": "user: bob\npassword: quiet pasture gate\nport: 5432"}`, `{"out": "user: bob\npassword: [redacted]\nport: 5432"}`},
		{"colon pairs in a JSON string", `{"out": "host: db\npassword: x\ntoken: quietpasture"}`, `{"out": "host: db\npassword: [redacted]\ntoken: [redacted]"}`},
		// A quoted value ends at its closing quote: a line inside it is not
		// read as a pair of its own, so the closing quote stays.
		{"a later line inside a quoted value", `echo -e "token: $T\npassword: $P" > creds.txt`, `echo -e "token: [redacted]\n[redacted]: [redacted]" > creds.txt`},
		// What the two reads find is joined where it overlaps.
		{"the two reads overlap in part", `{"out": "user: bob\npassword: quiet region=us token=quietpasture\nxyz"}`, `{"out": "user: bob\npassword: [redacted]\n[redacted]"}`},
		// A run of pairs joined by escapes. The later key stands in the
		// first value up to the quote, so the first value's marker covers it.
		{"single quotes", `DB_PASSWORD=x\nAPI_TOKEN='quietpasture'`, `DB_PASSWORD=[redacted]'[redacted]'`},
		{"double quotes", `DB_PASSWORD=x\nAPI_TOKEN="quietpasture"`, `DB_PASSWORD=[redacted]"[redacted]"`},
		{"escaped quotes, in a JSON string", `{"stdout": "DB_HOST=db\nDB_PASSWORD=x\nAPI_TOKEN=\"quietpasture\""}`, `{"stdout": "DB_HOST=db\nDB_PASSWORD=[redacted]\n[redacted]\"[redacted]\""}`},
		{"an escaped CR LF", `DB_PASSWORD=x\r\nAPI_TOKEN='quietpasture'`, `DB_PASSWORD=[redacted]'[redacted]'`},
		{"an escaped tab between pairs", `DB_PASSWORD=x\tAPI_TOKEN='quietpasture'`, `DB_PASSWORD=[redacted]'[redacted]'`},
		{"no closing quote", `DB_PASSWORD=x\nAPI_TOKEN='quietpasture`, `DB_PASSWORD=[redacted]'[redacted]`},
		{"three pairs", `PASSWORD=x\nTOKEN='quietpasture'\nSECRET='morningfog'`, `PASSWORD=[redacted]'[redacted]'\nSECRET='[redacted]'`},
		{"a string escaped two times", `PASSWORD=x\\nTOKEN='quietpasture'`, `PASSWORD=[redacted]'[redacted]'`},
		{"a colon pair after an equals pair, quoted", `PASSWORD=x\ntoken: 'quietpasture'`, `PASSWORD=[redacted] '[redacted]'`},
		{"a colon pair after an equals pair", `PASSWORD=x\ntoken: quietpasture`, `PASSWORD=[redacted] [redacted]`},
		{"a quoted pair, then a key after the escape", `DB_PASSWORD='x'\nTOKEN='quietpasture'`, `DB_PASSWORD='[redacted]'\nTOKEN='[redacted]'`},
		// A later value with no quotes is part of the first value. A later
		// key that names no credential keeps its value, and a state word
		// stays.
		{"a later value with no quotes", `DB_PASSWORD=x\nAPI_TOKEN=quietpasture`, `DB_PASSWORD=[redacted]`},
		{"a later key that names no credential", `DB_PASSWORD=x\nREGION='us-east1'`, `DB_PASSWORD=[redacted]'us-east1'`},
		{"a later state word", `PASSWORD=x\ntoken: expired`, `PASSWORD=[redacted] expired`},
		{"a later plain key and a word", `PASSWORD=x\nregion: us-east1`, `PASSWORD=[redacted] us-east1`},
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

// A value that both reads report is tracked one time: the first read reads
// its key with the escape's letter, the second read reads the key itself.
func TestScrubInlineKVSecretsTracksAValueOfBothReadsOneTime(t *testing.T) {
	var tracked []string
	in := `HOST=db\nAPI_TOKEN=quietpasture next`
	got := scrubInlineKVSecrets(in, func(v string) { tracked = append(tracked, v) })
	if want := `HOST=db\nAPI_TOKEN=[redacted] next`; got != want {
		t.Errorf("scrubInlineKVSecrets(%q) = %q, want %q", in, got, want)
	}
	if want := []string{"quietpasture"}; !slices.Equal(tracked, want) {
		t.Errorf("scrubInlineKVSecrets(%q) tracks %q, want %q", in, tracked, want)
	}
}

// Text with backslash escapes and no credential value in it comes back as it
// is: JSON strings with ordinary keys after an escape, a state word, a
// heading with its value on the next line, a placeholder, Windows paths, a
// regular expression.
func TestScrubInlineSecretsKeepsTextBetweenBackslashEscapes(t *testing.T) {
	for _, in := range []string{
		`{"msg": "line one\nnote: done\ttime: 5"}`,
		`{"msg": "refresh failed\ntoken: expired"}`,
		`{"msg": "ok\nname='db'\tregion='us'\nreplicas=3"}`,
		`{"usage": "prompt=12\nmax_tokens=4096"}`,
		`DB_HOST=db\nREGION='us-east1'`,
		`"Data\n====\napi-key:\n----\nmaps-value-1\nregion:\n----\nus-central1\n"`,
		`{"out": "name:   default\ntokens: <none>\nevents: <none>"}`,
		`{"path": "C:\\temp\\notes=1"}`,
		`{"p": "C:\users\bob\files=3"}`,
		`C:\new\token.txt`,
		`re.compile(r"\btoken=(\w+)")`,
		`{"re": "\\btoken=(\\w+)"}`,
		`the pattern \dtoken=(\d+) has one group`,
		// A key with no escape straight in front of it is read one time.
		`"token: [redacted]\n"`,
		`{"msg": "caf` + bs + `u00e9 menu` + bs + `u0026more: yes"}`,
	} {
		if got := ScrubInline(in); got != in {
			t.Errorf("ScrubInline(%q) = %q, want it unchanged", in, got)
		}
	}
}

// escapesWrittenOut keeps each byte's place, so a span found in its result
// is the same span of the text.
func TestEscapesWrittenOutKeepsEveryBytesPlace(t *testing.T) {
	for _, c := range []struct{ in, want string }{
		{`a\nb`, "a\n b"},
		{`a\r\nb`, "a\r \n b"},
		{`a\tb`, "a  b"},
		{`a\\nb`, "a\n  b"},
		{`a\tb\fc`, "a  b" + `\fc`},
		// Left as written: an escaped quote, a form feed escape, a unicode
		// escape, a hex escape, a backslash at the end, a backslash before
		// other text.
		{`a\"b`, ""},
		{`a\fb`, ""},
		{"a" + bs + "u0026b", ""},
		{`a\x0ab`, ""},
		{`a\`, ""},
		{`C:\users\data`, ""},
		{"no backslash", ""},
	} {
		got, ok := escapesWrittenOut(c.in)
		if ok != (c.want != "") || got != c.want {
			t.Errorf("escapesWrittenOut(%q) = %q, %v, want %q", c.in, got, ok, c.want)
		}
		if ok && len(got) != len(c.in) {
			t.Errorf("escapesWrittenOut(%q) has %d bytes, the text has %d", c.in, len(got), len(c.in))
		}
	}
}
