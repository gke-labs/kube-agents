package answerscrub

import (
	"strings"
	"testing"
	"unicode/utf8"
)

// A made-up value of the token form (valueTokenShaped), a made-up base64
// text with padding, a plain word, and ordinary text of the token form (the
// name of a pod).
const (
	nextLineTokenValue   = "SYNTHETICq7mX2vR9tL4wN8zB3kD6fH1jP5sU0y"
	nextLineBase64Value  = "c3ludGhldGljLXZhbHVlLTAxMjM="
	nextLinePlainWord    = "tangerine"
	nextLineOrdinaryText = "app-7d9f8c6b5-x2k4q"
)

// nextLineKeys are strong keys (secretKeyClassOf): each names the credential
// itself.
var nextLineKeys = []string{"password", "api_key", "client_secret", "Authorization"}

// publishedInline and published are ScrubInline and Scrub as a caller
// publishes their output: with the step for a text that is not scrubbed
// again (ScrubMarkerBracketRuns), whose last step is the read of the line
// after a key.
func publishedInline(s string) string { return ScrubMarkerBracketRuns(ScrubInline(s)) }

func published(text string, seen *Seen) string { return ScrubMarkerBracketRuns(Scrub(text, seen)) }

// publishedInlineBeforeNextLine and publishedBeforeNextLine are the same
// texts without that last step.
func publishedInlineBeforeNextLine(s string) string { return scrubMarkerBracketRuns(ScrubInline(s)) }

func publishedBeforeNextLine(text string, seen *Seen) string {
	return scrubMarkerBracketRuns(Scrub(text, seen))
}

// markersStandForText says whether after is before with markers in the place
// of text: each byte of after is a byte of before, in its order, or a byte of
// a marker that stands in the place of a run of bytes of before. With values,
// each run is one value: it holds no blank, no line break and no byte of a
// marker of before, in any letter case.
func markersStandForText(before, after string, values bool) bool {
	inMarker := make([]bool, len(before))
	for i := range before {
		if markerPrefix(before[i:]) {
			for k := i; k < i+len(Redacted); k++ {
				inMarker[k] = true
			}
		}
	}
	failed := map[[2]int]bool{}
	var walk func(i, j int) bool
	walk = func(i, j int) bool {
		if i == len(before) && j == len(after) {
			return true
		}
		if failed[[2]int{i, j}] {
			return false
		}
		if i < len(before) && j < len(after) && before[i] == after[j] && walk(i+1, j+1) {
			return true
		}
		if strings.HasPrefix(after[j:], Redacted) {
			for end := i + 1; end <= len(before); end++ {
				if values && (inMarker[end-1] || strings.IndexByte(" \t\r\n", before[end-1]) >= 0) {
					break
				}
				if walk(end, j+len(Redacted)) {
					return true
				}
			}
		}
		failed[[2]int{i, j}] = true
		return false
	}
	return walk(0, 0)
}

// holdsNextLineStepForm holds the form of the last step for one input, as a
// caller publishes the output of ScrubInline and of Scrub: the result is the
// step on the output of the steps before it; it differs from that output
// only by markers in the place of values; the step on its own result changes
// nothing; each byte of the result of a second scrub is a byte of the first
// result or of a marker; and a valid UTF-8 input gives a valid UTF-8 result.
func holdsNextLineStepForm(t *testing.T, in string) {
	t.Helper()
	for name, scrubs := range map[string][2]func(string) string{
		"ScrubMarkerBracketRuns(ScrubInline)": {publishedInlineBeforeNextLine, publishedInline},
		"ScrubMarkerBracketRuns(Scrub)": {
			func(s string) string { return publishedBeforeNextLine(s, nil) },
			func(s string) string { return published(s, nil) },
		},
	} {
		before, got := scrubs[0](in), scrubs[1](in)
		if step := scrubNextLineValuesLast(before); step != got {
			t.Errorf("%s(%q) = %q, want the last step on the output of the steps before it, %q", name, in, got, step)
		}
		if !markersStandForText(before, got, true) {
			t.Errorf("%s(%q) = %q differs from the output of the steps before the last one, %q, by more than markers in the place of values", name, in, got, before)
		}
		if again := scrubNextLineValuesLast(got); again != got {
			t.Errorf("%s(%q) = %q: the last step changes its own result to %q", name, in, got, again)
		}
		if again := scrubs[1](got); !markersStandForText(got, again, false) {
			t.Errorf("%s(%q) = %q: a second scrub gives %q, which is not the first result with markers in the place of text", name, in, got, again)
		}
		if utf8.ValidString(in) && !utf8.ValidString(got) {
			t.Errorf("%s(%q) = %q is not valid UTF-8", name, in, got)
		}
	}
}

// nextLineScrubsTo holds the published output of ScrubInline and of Scrub to
// want for in, and the form of the last step on in.
func nextLineScrubsTo(t *testing.T, in, want string) {
	t.Helper()
	if got := publishedInline(in); got != want {
		t.Errorf("ScrubMarkerBracketRuns(ScrubInline(%q)) = %q, want %q", in, got, want)
	}
	if got := published(in, nil); got != want {
		t.Errorf("ScrubMarkerBracketRuns(Scrub(%q)) = %q, want %q", in, got, want)
	}
	holdsNextLineStepForm(t, in)
}

// The scrub reads a value of the token form on the line behind a strong key
// and its separator: behind a line break of one or two bytes, past an
// indent, with or without quotes or brackets, and with or without words
// behind it. The value is redacted where it stands, and the text around it
// is kept.
func TestScrubReadsATokenShapedValueOnTheNextLine(t *testing.T) {
	leads := []struct{ name, text string }{
		{"the key opens its line", ""},
		{"the key ends a sentence", "The service takes this "},
		{"the key is a list item", "- "},
	}
	separators := []struct{ name, text string }{
		{"a colon", ":\n"},
		{"an equals sign", "=\n"},
		{"a colon and a two-byte line break", ":\r\n"},
		{"a colon and a blank before the line break", ": \n"},
		{"a colon and a carriage return", ":\r"},
	}
	values := []struct{ name, text string }{
		{"bare", nextLineTokenValue},
		{"in double quotes", `"` + nextLineTokenValue + `"`},
		{"in single quotes", "'" + nextLineTokenValue + "'"},
		{"in backticks", "`" + nextLineTokenValue + "`"},
		{"behind an indent", "    " + nextLineTokenValue},
		{"behind a tab", "\t" + nextLineTokenValue},
		{"with words after it", nextLineTokenValue + " was used for the login"},
		{"with a semicolon after it", nextLineTokenValue + ";"},
		{"with two semicolons after it", nextLineTokenValue + ";;"},
		{"with a line after it", nextLineTokenValue + "\nThe login worked."},
		{"with a comma after it", nextLineTokenValue + ","},
		{"in round brackets", "(" + nextLineTokenValue + ")"},
		{"in square brackets", "[" + nextLineTokenValue + "]"},
		{"in curly brackets", "{" + nextLineTokenValue + "}"},
		{"in round brackets that end a sentence", "(" + nextLineTokenValue + ")."},
		{"in two pairs of round brackets", "((" + nextLineTokenValue + "))"},
		{"with a closing bracket after it", nextLineTokenValue + ")"},
		{"behind an opening quote", `"` + nextLineTokenValue},
		{"in quotes with words after it", `"` + nextLineTokenValue + ` was used for the login"`},
		{"in backticks that end a sentence", "`" + nextLineTokenValue + "`."},
		{"in front of a quote and more text", nextLineTokenValue + `","level":"info"}`},
		{"in front of an escaped quote", nextLineTokenValue + `\"}`},
	}
	for _, key := range nextLineKeys {
		for _, lead := range leads {
			for _, sep := range separators {
				for _, value := range values {
					in := lead.text + key + sep.text + value.text
					want := strings.Replace(in, nextLineTokenValue, Redacted, 1)
					t.Run(key+", "+lead.name+", "+sep.name+", "+value.name, func(t *testing.T) {
						nextLineScrubsTo(t, in, want)
					})
				}
			}
		}
	}
}

// The key at the end of its line is read as the key-value rule reads a key:
// a bold, code-spanned or quoted key, a short parenthetical before the
// colon, a heading, and a separator that the markdown step reads as a colon
// give the plain pair. A sentence mark at the end of a bare value goes into
// the marker, as on one line.
func TestScrubReadsTheNextLineBehindAMarkedUpKey(t *testing.T) {
	for in, want := range map[string]string{
		"**password:**\n" + nextLineTokenValue:             "**password:**\n" + Redacted,
		"**password**:\n" + nextLineTokenValue:             "**password**:\n" + Redacted,
		"`api_key`:\n  " + nextLineTokenValue + ".":        "`api_key`:\n  " + Redacted,
		"\"password\":\n  \"" + nextLineTokenValue + "\",": "\"password\":\n  \"" + Redacted + "\",",
		"## Password:\n" + nextLineTokenValue:              "## Password:\n" + Redacted,
		"Password (decoded):\n" + nextLineTokenValue:       "Password (decoded):\n" + Redacted,
		"password -> \n" + nextLineTokenValue:              "password -> \n" + Redacted,
		"password → \n" + nextLineTokenValue:               "password → \n" + Redacted,
		"password => \n" + nextLineTokenValue:              "password => \n" + Redacted,
		"password ⇒ \n" + nextLineTokenValue:               "password ⇒ \n" + Redacted,
		"'password':\n" + nextLineTokenValue:               "'password':\n" + Redacted,
		"{\\\"password\\\":\n" + nextLineTokenValue:        "{\\\"password\\\":\n" + Redacted,
		"password:\t\n" + nextLineTokenValue:               "password:\t\n" + Redacted,
		"*password*:\n" + nextLineTokenValue:               "*password*:\n" + Redacted,
		"_password_ :\n" + nextLineTokenValue:              "_password_ :\n" + Redacted,
		"password_:\n" + nextLineTokenValue:                "password_:\n" + Redacted,
		"__password:__\n" + nextLineTokenValue:             "__password:__\n" + Redacted,
		"`password:`\n" + nextLineTokenValue:               "`password:`\n" + Redacted,
		"password*:\n" + nextLineTokenValue:                "password*:\n" + Redacted,
		"password:\n" + nextLineTokenValue + "?":           "password:\n" + Redacted,
		"password:\n" + nextLineTokenValue + ")?":          "password:\n" + Redacted + ")?",
		"password:\n" + nextLineTokenValue + "\\\\\\\"}":   "password:\n" + Redacted + "\\\\\\\"}",
		"password:\nXk9#mP2vL'7nQzR4tY":                    "password:\n" + Redacted,
		"password:\n**" + nextLineTokenValue + "**":        "password:\n" + Redacted,
		"password:\n*" + nextLineTokenValue + "*.":         "password:\n" + Redacted,
		"password:\n" + nextLineOrdinaryText:               "password:\n" + Redacted,
	} {
		nextLineScrubsTo(t, in, want)
	}
}

// A word that is a pair of its own, on the line behind a key, is read by its
// parts. Under a key that is no credential key, the text behind its
// separator decides, and the word is redacted whole. A base64 text with
// padding is a value. An empty credential key is a key line in its own turn.
func TestScrubReadsAPairOnTheNextLineByItsValue(t *testing.T) {
	for in, want := range map[string]string{
		"password:\nFOO=" + nextLineTokenValue:          "password:\n" + Redacted,
		"password:\n\"FOO=" + nextLineTokenValue + "\"": "password:\n\"" + Redacted + "\"",
		"password:\n" + nextLineBase64Value:             "password:\n" + Redacted,
		"password:\n\"" + nextLineBase64Value + "\"":    "password:\n\"" + Redacted + "\"",
		"API_KEY=\nSECRET_KEY=\n" + nextLineTokenValue:  "API_KEY=\nSECRET_KEY=\n" + Redacted,
	} {
		nextLineScrubsTo(t, in, want)
	}
}

// A word that holds a credential key and its separator is read by the
// key-value rule under that key, and a word whose separator stands behind a
// blank is a key and no value: for both, the last step changes nothing of
// the output of the steps before it.
func TestScrubLeavesAKeyOnTheNextLineToItsOwnPair(t *testing.T) {
	for in, want := range map[string]string{
		"password:\ntoken=" + nextLineTokenValue:                                                     "password:\ntoken=" + Redacted,
		"password:\n\"token:" + nextLineTokenValue + "\"":                                            "password:\n\"token:" + Redacted + "\"",
		"password:\nAPI_TOKEN=" + nextLinePlainWord:                                                  "password:\nAPI_TOKEN=" + Redacted,
		"password:\na=1&token=" + nextLineTokenValue:                                                 "password:\na=1&token=" + Redacted,
		"credentials:\n  dbRootUserPassword: " + nextLinePlainWord:                                   "credentials:\n  dbRootUserPassword: " + Redacted,
		"secrets:\n  \"oauth2ClientSecret\": \"" + nextLinePlainWord + "\"\n":                        "secrets:\n  \"oauth2ClientSecret\": \"" + Redacted + "\"\n",
		"secrets:\n  k8sToken: " + nextLinePlainWord + "\n  dbPassword: " + nextLinePlainWord + "\n": "secrets:\n  k8sToken: " + Redacted + "\n  dbPassword: " + Redacted + "\n",
		"Here are the credentials:\nk8sToken = " + nextLinePlainWord + "\n":                          "Here are the credentials:\nk8sToken = " + Redacted + "\n",
		"password:\nk8sToken = " + nextLinePlainWord:                                                 "password:\nk8sToken = " + Redacted,
		"secrets:\n  db2Password : " + nextLinePlainWord + "\n":                                      "secrets:\n  db2Password : " + Redacted + "\n",
		"credentials:\n  k8sToken    = " + nextLinePlainWord + "\n  region      = us-central1\n":     "credentials:\n  k8sToken    = " + Redacted + "\n  region      = us-central1\n",
		"API_KEY=\noauth2ClientSecret = " + nextLineTokenValue:                                       "API_KEY=\noauth2ClientSecret = " + Redacted,
		"apiKeys:\n  web3ApiKey = " + nextLinePlainWord + "\n":                                       "apiKeys:\n  web3ApiKey = " + Redacted + "\n",
		"**Password:**\n**k8sToken** = " + nextLinePlainWord:                                         "**Password:**\n**k8sToken** = " + Redacted,
		"password:\nk8sToken -> " + nextLinePlainWord:                                                "password:\nk8sToken -> " + Redacted,
		"token:\n+api_token = " + nextLinePlainWord:                                                  "token:\n+api_token = " + Redacted,
		"password:\n(k8sToken = " + nextLinePlainWord + ")":                                          "password:\n(k8sToken = " + Redacted + ")",
		"credentials:\nk8sToken = \"" + nextLinePlainWord + "\"\n":                                   "credentials:\nk8sToken = \"" + Redacted + "\"\n",
		"password:\ns3BucketNameV2 = my-bucket":                                                      "password:\ns3BucketNameV2 = my-bucket",
		"password:\n\"s3BucketNameV2\": \"my-bucket\"":                                               "password:\n\"s3BucketNameV2\": \"my-bucket\"",
		"password:\nuser: bob\nregion: us-central1":                                                  "password:\nuser: bob\nregion: us-central1",
		"password:\na=1&token=expired":                                                               "password:\na=1&token=expired",
		"credentials:\n  username: bob\n  host: db":                                                  "credentials:\n  username: bob\n  host: db",
	} {
		nextLineScrubsTo(t, in, want)
		if before := publishedInlineBeforeNextLine(in); before != want {
			t.Errorf("the steps before the last one give %q for %q, want %q", before, in, want)
		}
	}
}

// A first word with "," or ";" between items is a list, and it is judged by
// its items. A line of names stays, and the listing below it gives the
// result of the steps before the last one. A list with one item of the token
// form is redacted whole. A list of plain words stays.
func TestScrubJudgesAListOnTheNextLineByItsItems(t *testing.T) {
	for in, want := range map[string]string{
		"Here are the credentials:\nuserName,apiKey,createdAt\nadmin,hunter2abc,2026-01-01\n": "Here are the credentials:\nuserName,apiKey,createdAt\nadmin," + Redacted + ",2026-01-01\n",
		"credentials:\nuserName,apiKey,createdAt\n":                                           "credentials:\nuserName,apiKey,createdAt\n",
		"credentials:\nUserName;Password;AccessKeyId;SecretAccessKey\n":                       "credentials:\nUserName;Password;AccessKeyId;SecretAccessKey\n",
		"password:\nalpha,beta,gamma":                                                         "password:\nalpha,beta,gamma",
		"password:\nalpha;beta;gamma":                                                         "password:\nalpha;beta;gamma",
		"password:\nalpha," + nextLineTokenValue + ",beta":                                    "password:\n" + Redacted,
		"password:\n" + nextLineTokenValue + ";alpha rest":                                    "password:\n" + Redacted + " rest",
		"password:\nxK9#mP2$vL,7nQ!zR":                                                        "password:\n" + Redacted,
		"password:\n" + nextLineTokenValue + "," + nextLineTokenValue + ",":                   "password:\n" + Redacted + ",",
		"{\"log\":\"x\npassword:\n" + nextLineTokenValue + "\",\"level\":\"info\"}":           "{\"log\":\"x\npassword:\n" + Redacted + "\",\"level\":\"info\"}",
	} {
		nextLineScrubsTo(t, in, want)
	}
}

// nextLineKeptTexts are texts with a key and its separator at the end of a
// line that the scrub gives back as they are.
func nextLineKeptTexts() []string {
	var texts []string
	for _, key := range nextLineKeys {
		texts = append(texts,
			key+":\n"+nextLinePlainWord,
			key+"=\n"+nextLinePlainWord,
			key+":\r\n"+nextLinePlainWord,
			key+":\n\""+nextLinePlainWord+"\"",
			key+":\n    "+nextLinePlainWord,
			key+":\n"+nextLinePlainWord+" was used for the login",
			"The service takes this "+key+":\n"+nextLinePlainWord,
			// Ordinary text of a paragraph, a list, a quote and a table
			// below the line.
			key+":\n\n"+nextLineOrdinaryText,
			key+":\r\n\r\n"+nextLineOrdinaryText,
			key+":\n  \n"+nextLineOrdinaryText,
			key+":\n\t\n"+nextLineOrdinaryText,
			key+":\nuse "+nextLineOrdinaryText,
			key+":\n- "+nextLineOrdinaryText,
			key+":\n> "+nextLineOrdinaryText,
			key+":\n1. "+nextLineOrdinaryText,
			key+":\n| "+nextLineOrdinaryText+" |",
			// A plain word in emphasis marks.
			key+":\n**"+nextLinePlainWord+"**",
			key+":\n*"+nextLinePlainWord+"*",
		)
	}
	return append(texts,
		"Password:\nThe value is in the vault, under the name of the service.",
		"## Password:\nThe value is in the vault, under the name of the service.",
		"password:\nshouldn't be shared with the team",
		"password:\ncustomer's choice, set at the first login",
		"## Password:\nShouldn't be shared; rotate it every 90 days",
		"## Password:\nKubernetes's secret store holds it",
		"## Password:\n**Rotate it** every 90 days",
		"## Password:\n*Important:* rotate it every 90 days",
		"Token:\nsee the next section",
		"Data\n====\napi-key:\n----\nmaps-value-1\nregion:\n----\nus-central1\n",
		"password:\n/var/run/secrets/app/password",
		"token:\nhttps://vault.example/v1/secret/data/app",
		"password:\n<none>",
		"password:\n${DB_PASSWORD}",
		"password:\n<your-password>",
		"password:\n<your-password>.",
		"password:\n\\\"x",
		"password:\n\"<your-password>\"",
		"password:\n\"the pod is "+nextLineOrdinaryText+"\"",
		"password:\n<token-abc12345>",
		"password =\n<your-password>:",
		"token =\n<x>:abcde",
		"password:\n$(kubectl get secret db -o jsonpath={.data.password})",
		"password:\n[$(kubectl get secret db -o jsonpath={.data.password})]",
		"password:\n($(kubectl get secret db -o jsonpath={.data.password}))",
		"password:\n**$(kubectl get secret db -o jsonpath={.data.password})**",
		"password:\n{{ .Values.dbPassword }}",
		"password:\n[the value](https://vault.example/v1/secret/data/app)",
		"DB_PASSWORD=\nDB_PORT=5432",
		"password:\nreplicas=3 and more",
		"API_TOKEN=\nLOG_LEVEL=debug\nREGION=us-central1\n",
		"API_KEY=\nSECRET_KEY=\nDB_PASSWORD=\n",
		"API_KEY=\nk8sToken=\nDB_HOST=\n",
		"PASSWORD=\nDB_PORT=\nDB_HOST=\n",
		"SMTP_PASSWORD=\r\nSMTP_PORT=587\r\n",
		"[client]\npassword=\nhost=localhost\n",
		"spring.datasource.password=\nspring.datasource.username=app\n",
		"adminPassword:\ns3BucketName: my-bucket\n",
		"token:\nexpired",
		"password:\n  secretKeyRef:\n    name: app-db\n    key: password",
		"password:\n  valueFrom:\n    secretKeyRef:\n      name: app-db",
		"api_key:\n- name: first\n- name: second",
		"password:\n"+Redacted,
		"password:\n",
		"password:",
		"password:\r",
		"password:\r\n",
	)
}

// Text of another form on the line behind a key and its separator comes back
// as it is (nextLineKeptTexts).
func TestScrubKeepsOtherTextOnTheNextLine(t *testing.T) {
	for _, in := range nextLineKeptTexts() {
		nextLineScrubsTo(t, in, in)
	}
}

// The step reads the line behind a strong key, as the key-value rule reads
// one. A key that names another thing (a build, a checksum, a token minter,
// the lifetime of a token) keeps the text on the next line.
func TestScrubKeepsTheNextLineUnderAnOrdinaryKey(t *testing.T) {
	for _, in := range []string{
		"build:\n" + nextLineTokenValue,
		"revision =\n" + nextLineTokenValue,
		"Checksum:\n  " + nextLineTokenValue,
		"token-minter:\n" + nextLineTokenValue,
		"token-ttl:\n" + nextLineTokenValue,
	} {
		nextLineScrubsTo(t, in, in)
	}
}

// The value on the line of its key is read by the key-value rule.
func TestScrubReadsTheValueOnTheLineOfItsKey(t *testing.T) {
	for _, key := range nextLineKeys {
		for in, want := range map[string]string{
			key + ": " + nextLineTokenValue:                              key + ": " + Redacted,
			key + "=" + nextLineTokenValue:                               key + "=" + Redacted,
			key + ": " + nextLinePlainWord + "\n" + nextLineOrdinaryText: key + ": " + Redacted + "\n" + nextLineOrdinaryText,
		} {
			nextLineScrubsTo(t, in, want)
			if before := publishedInlineBeforeNextLine(in); before != want {
				t.Errorf("the steps before the last one give %q for %q, want %q", before, in, want)
			}
		}
	}
}

// The last step reads its input as it is. A word that holds a marker, in any
// letter case, as the whole word or as a part of it, gives no value, so no
// marker of the input is cut.
func TestScrubNextLineValuesLastKeepsMarkersAndOtherLines(t *testing.T) {
	for _, in := range []string{
		"password:\n" + Redacted,
		"password:\n[REDACTED]",
		"password:\n" + Redacted + nextLineTokenValue,
		"password:\n[REDACTED]" + nextLineTokenValue,
		"password:\n" + nextLineTokenValue + Redacted,
		"password:\n" + nextLineTokenValue + "[REDACTED]",
		"password:\n\"[Redacted]" + nextLineTokenValue + "\"",
		"password:\nabc123XYZ99" + Redacted + "def456UVW00",
		"password:\na[0][REDACTED]" + nextLineTokenValue,
		"password:\n\"" + Redacted + nextLineTokenValue + "\"",
		"password:\n(" + Redacted + ")",
		"password:\n`" + nextLineTokenValue + Redacted + "`",
		"password:\n\n" + nextLineOrdinaryText,
		"password:\n" + nextLinePlainWord + "\n" + nextLineOrdinaryText,
		"password: " + nextLineTokenValue,
		"password:" + nextLineTokenValue,
		"password:",
		"",
	} {
		if got := scrubNextLineValuesLast(in); got != in {
			t.Errorf("scrubNextLineValuesLast(%q) = %q, want it as it is", in, got)
		}
	}
	// A marker behind the word, past a blank, is not part of the word.
	in := "password:\n" + nextLineTokenValue + " " + Redacted
	if got, want := scrubNextLineValuesLast(in), "password:\n"+Redacted+" "+Redacted; got != want {
		t.Errorf("scrubNextLineValuesLast(%q) = %q, want %q", in, got, want)
	}
}

// Each key line of a text is read in its turn, and each value is redacted
// where it stands.
func TestScrubReadsEachKeyLineOfAText(t *testing.T) {
	in := "password:\n" + nextLineTokenValue + "\nnote: done\napi_key=\r\n  \"" + nextLineTokenValue + "\"\r\nclient_secret:\n" + nextLinePlainWord + "\n"
	want := "password:\n" + Redacted + "\nnote: done\napi_key=\r\n  \"" + Redacted + "\"\r\nclient_secret:\n" + nextLinePlainWord + "\n"
	nextLineScrubsTo(t, in, want)
}

// A line whose first word the step redacts is read for its own key with the
// marker in the place of that word. Here the backtick in the first word of
// the second line pairs with the one in front of its key; with the marker in
// its place, the two backticks around the key pair, and the key ends the
// line. The step on its own result changes nothing.
func TestScrubReadsARedactedLineForItsOwnKey(t *testing.T) {
	in := "password:\nabc`123XYZ99 `password`:\n" + nextLineTokenValue
	want := "password:\n" + Redacted + " `password`:\n" + Redacted
	nextLineScrubsTo(t, in, want)
}

// A value read on the line behind its key is redacted where it stands: the
// seen set gets no value from this read.
func TestScrubTracksNoValueReadOnTheNextLine(t *testing.T) {
	var s Seen
	s.CollectToolResult(terminalResult(t, "Pods that mount the token:\napp-7d9f8c6b5-x2k4q   1/1   Running\n"))
	if n := s.Size(); n != 0 {
		t.Fatalf("the set holds %d values: %q", n, s.Values())
	}
	answer := "The pod app-7d9f8c6b5-x2k4q is Running."
	if got := published(answer, &s); got != answer {
		t.Errorf("ScrubMarkerBracketRuns(Scrub(%q)) = %q, want it as it is", answer, got)
	}
}

// With a seen set, the last step reads the output of the seen pass and of
// the rules: a tracked value is redacted where the seen pass finds it, and
// the value on the line behind a key where it stands.
func TestScrubReadsTheNextLineBehindTheSeenPass(t *testing.T) {
	var s Seen
	s.CollectToolResult(terminalResult(t, "password: "+nextLineBase64Value+"\n"))
	if !s.Has(nextLineBase64Value) {
		t.Fatalf("the set does not hold the value of the tool result: %q", s.Values())
	}
	in := "The value " + nextLineBase64Value + " is set.\napi_key:\n" + nextLineTokenValue + "\npassword:\n" + nextLineBase64Value + "\n"
	want := "The value " + Redacted + " is set.\napi_key:\n" + Redacted + "\npassword:\n" + Redacted + "\n"
	if got := published(in, &s); got != want {
		t.Errorf("ScrubMarkerBracketRuns(Scrub(%q)) = %q, want %q", in, got, want)
	}
	before := publishedBeforeNextLine(in, &s)
	if got := scrubNextLineValuesLast(before); got != want {
		t.Errorf("the last step gives %q on %q, want %q", got, before, want)
	}
}

// The step reads a text that is not scrubbed again, and is no part of Scrub
// or ScrubInline. A caller that scrubs a text, joins its lines and scrubs it
// again publishes the text that the key-value rule gives on the joined line:
// the value and the words behind it under one marker.
func TestScrubReadsTheNextLineOfATextThatLeavesOnly(t *testing.T) {
	joinLines := func(s string) string { return strings.Join(strings.Fields(s), " ") }
	for in, want := range map[string]string{
		"password:\n" + nextLineTokenValue + " was used for the login":       "password: " + Redacted,
		"PASSWORD:\n" + nextLineTokenValue + "\n" + nextLinePlainWord + "\n": "PASSWORD: " + Redacted,
	} {
		joined := Scrub(joinLines(Scrub(in, nil)), nil)
		if got := ScrubMarkerBracketRuns(joined); got != want {
			t.Errorf("a text scrubbed, joined to one line and scrubbed again: %q gives %q, want %q", in, got, want)
		}
		if got, before := ScrubMarkerBracketRuns(joined), scrubMarkerBracketRuns(joined); got != before {
			t.Errorf("the last step changes the joined line %q to %q", before, got)
		}
		if got := ScrubMarkerBracketRuns(ScrubInline(joinLines(ScrubInline(in)))); got != want {
			t.Errorf("a text scrubbed inline, joined to one line and scrubbed again: %q gives %q, want %q", in, got, want)
		}
	}
}

// A valid UTF-8 text gives a valid UTF-8 result: the value ends at a blank,
// a quote, a bracket or a line break, and a character of more than one byte
// beside it stays whole.
func TestScrubNextLineKeepsCharactersWhole(t *testing.T) {
	for in, want := range map[string]string{
		"Le mot de passe, password:\n" + nextLineTokenValue + " é":   "Le mot de passe, password:\n" + Redacted + " é",
		"пароль password:\n(" + nextLineTokenValue + ") …":           "пароль password:\n(" + Redacted + ") …",
		"пароль password:\n(" + nextLineOrdinaryText + ")…":          "пароль password:\n(" + nextLineOrdinaryText + ")…",
		"密码 api_key:\n\t\"" + nextLineTokenValue + "\"。":             "密码 api_key:\n\t\"" + Redacted + "\"。",
		"password:\n" + nextLinePlainWord + "é" + nextLineTokenValue: "password:\n" + Redacted,
		"password:\né" + nextLinePlainWord:                           "password:\né" + nextLinePlainWord,
	} {
		nextLineScrubsTo(t, in, want)
	}
}

// One very long word on the line behind a key is read a bounded number of
// times, whatever bytes it is made of.
func TestScrubNextLineValuesLastReadsALongWord(t *testing.T) {
	largeInput(t)
	const size = 1 << 20
	for _, word := range []struct {
		text string
		kept bool
	}{
		{strings.Repeat(")", size), true},
		{strings.Repeat("(", size), true},
		{strings.Repeat(",", size), true},
		{strings.Repeat(";a", size/2), true},
		{strings.Repeat("a:", size/2), true},
		{strings.Repeat("[", size), true},
		{strings.Repeat("ab ", size/3), true},
		// A run of pairs with keys that are no credential keys: the text
		// behind the first separator is of the token form.
		{strings.Repeat("a=", size/2), false},
		{strings.Repeat("(", size/2) + nextLineTokenValue + strings.Repeat(")", size/2), false},
	} {
		in := "password:\n" + word.text + "\npassword:\n" + nextLineTokenValue
		want := "password:\n" + word.text + "\npassword:\n" + Redacted
		if !word.kept {
			want = strings.Replace(in, word.text, strings.Replace(word.text, strings.Trim(word.text, "()"), Redacted, 1), 1)
			want = strings.Replace(want, nextLineTokenValue, Redacted, 1)
		}
		if got := scrubNextLineValuesLast(in); got != want {
			t.Errorf("scrubNextLineValuesLast of a word of %d bytes that starts with %q: the result has %d bytes, want %d", len(word.text), word.text[:2], len(got), len(want))
		}
	}
}

// BenchmarkScrubNextLineStep measures Scrub with and without its last step,
// and the last step alone, on texts of 1 MiB: many lines that end in a
// strong key, many lines that end in another key, no line that ends in a
// separator, one line, and one word on the line behind a key.
func BenchmarkScrubNextLineStep(b *testing.B) {
	const size = 1 << 20
	fill := func(unit string) string { return strings.Repeat(unit, size/len(unit)) }
	for _, text := range []struct{ name, text string }{
		{"key-lines", fill("password:\n" + nextLineTokenValue + "\nnote: done\n")},
		{"other-key-lines", fill("metadata:\n  name: app\nspec:\n  replicas: 3\n")},
		{"no-key-line", fill("a log line with nothing in it\n")},
		{"one-line", fill("a log line with nothing in it ")},
		{"one-word", "password:\n" + fill("x9Q-")},
	} {
		before := publishedBeforeNextLine(text.text, nil)
		b.Run(text.name+"/scrub", func(b *testing.B) {
			b.SetBytes(int64(len(text.text)))
			for b.Loop() {
				published(text.text, nil)
			}
		})
		b.Run(text.name+"/scrub-without-the-step", func(b *testing.B) {
			b.SetBytes(int64(len(text.text)))
			for b.Loop() {
				publishedBeforeNextLine(text.text, nil)
			}
		})
		b.Run(text.name+"/the-step-alone", func(b *testing.B) {
			b.SetBytes(int64(len(before)))
			for b.Loop() {
				scrubNextLineValuesLast(before)
			}
		})
	}
}
