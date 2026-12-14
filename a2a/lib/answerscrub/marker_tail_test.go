package answerscrub

import (
	"strings"
	"testing"
	"time"
)

// markerTailValue is the synthetic value the marker tests look for.
const markerTailValue = "SYNTHETICa8f3k2j9x7q1w5e4r6tZ"

// checkMarkerRows scrubs each input, compares it with its row, and checks
// that a second scrub changes nothing and that no stray "]]" is left.
func checkMarkerRows(t *testing.T, rows map[string]string) {
	t.Helper()
	for in, want := range rows {
		got := Scrub(in, nil)
		if got != want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", in, got, want)
		}
		if again := Scrub(got, nil); again != got {
			t.Errorf("Scrub is not idempotent on %q: %q, then %q", in, got, again)
		}
		if strings.Contains(got, "]]") && !strings.Contains(in, "]]") {
			t.Errorf("Scrub(%q) = %q, a stray bracket", in, got)
		}
	}
}

// A value glued straight onto a marker goes with it in any position and
// any letter case, this package's own lower-case marker included, a dash
// between them too, and behind a chain of markers.
func TestScrubRedactsAValueGluedOntoAMarkerInAnyPosition(t *testing.T) {
	const v = markerTailValue
	checkMarkerRows(t, map[string]string{
		"api_key=[redacted]" + v:                  "api_key=[redacted]",
		"the token is [redacted]" + v:             "the token is [redacted]",
		"[REDACTED][REDACTED]" + v:                "[REDACTED][redacted]",
		"the key is [REDACTED]-" + v:              "the key is [redacted]",
		"the token is Bearer [REDACTED]" + v:      "the token is [redacted] [redacted]",
		"--token Bearer [REDACTED]" + v:           "--token [redacted] [redacted]",
		"name=TOKEN value=[REDACTED]" + v:         "name=TOKEN [redacted]",
		"api_key=[REDACTED]" + v + ".pass=1":      "api_key=[redacted]",
		"the token is [REDACTED]q1/token=ab":      "the token is [redacted]",
		"api_key=[REDACTED]" + v + "&token: " + v: "api_key=[redacted]&token: [redacted]",
	})
}

// A token-shaped word after a marker on the same line is redacted: after
// blanks, after one "," or ">", or in quotes, behind a chain of markers,
// and after this package's own marker. The marker written for it is read
// the same way, so a second scrub changes nothing.
func TestScrubRedactsATokenWrittenAfterAMarker(t *testing.T) {
	const v = markerTailValue
	checkMarkerRows(t, map[string]string{
		"api_key=[REDACTED] " + v:               "api_key=[REDACTED] [redacted]",
		"the token is [REDACTED] " + v:          "the token is [REDACTED] [redacted]",
		"token: [redacted] " + v:                "token: [redacted] [redacted]",
		"Bearer [redacted] " + v:                "Bearer [redacted] [redacted]",
		"Bearer [REDACTED] '" + v + "'":         "Bearer [REDACTED] '[redacted]'",
		"api_key=[REDACTED]," + v:               "api_key=[REDACTED],[redacted]",
		"Bearer [REDACTED]>" + v:                "Bearer [REDACTED]>[redacted]",
		"the token is [REDACTED]\"" + v + "\"":  "the token is [REDACTED]\"[redacted]\"",
		"Bearer [REDACTED] [REDACTED] " + v:     "Bearer [REDACTED] [REDACTED] [redacted]",
		"Bearer " + v + " " + v + "2":           "Bearer [redacted] [redacted]",
		"the key is [REDACTED] -p" + v:          "the key is [REDACTED] -p[redacted]",
		"the key is [REDACTED] --password=" + v: "the key is [REDACTED] --password=[redacted]",
	})
}

// Text after a marker that is not a value stays: a plain word, a word that
// holds or ends in a marker, a bare flag, plain text glued on, and the text
// after a value an earlier rule took (that rule's marker ends at a
// delimiter, so a "|" after it is the text that followed the value).
func TestScrubLeavesTextAfterAMarkerThatIsNoValue(t *testing.T) {
	const v = markerTailValue
	checkMarkerRows(t, map[string]string{
		"Bearer [REDACTED] please":                                       "Bearer [REDACTED] please",
		"[REDACTED]'s value":                                             "[REDACTED]'s value",
		"see [REDACTED].json":                                            "see [REDACTED].json",
		"the key is [REDACTED] --verbose next":                           "the key is [REDACTED] --verbose next",
		"x&token: " + v + " api_key=[REDACTED] today":                    "x&token: [redacted] api_key=[REDACTED] today",
		"|web|Bearer " + v + "|running|":                                 "|web|Bearer [redacted]|running|",
		"kubectl get pods --token " + v + "|grep x":                      "kubectl get pods --token [redacted]|grep x",
		"x DB_PASSWORD=[REDACTED]\\nDB_HOST=db.internal\\nDB_USER=admin": "x DB_PASSWORD=[REDACTED]\\nDB_HOST=db.internal\\nDB_USER=admin",
	})
}

// A credential key glued onto a marker, straight or behind a joiner, keeps
// its value for the key-value rule: glued text ends before the key and the
// joiner, and the value after it (in quotes, or after a blank) is redacted
// as the key's.
func TestScrubReadsACredentialKeyGluedOntoAMarker(t *testing.T) {
	const v = markerTailValue
	checkMarkerRows(t, map[string]string{
		"password=[REDACTED]token='" + v + "'":             "password=[REDACTED]token='[redacted]'",
		"conn: password=[REDACTED]/token='" + v + "'":      "conn: password=[REDACTED]/token='[redacted]'",
		"user=bob|password=[REDACTED]|token=\"" + v + "\"": "user=bob|password=[REDACTED]|token=\"[redacted]\"",
		"api_key=[REDACTED]|token: " + v:                   "api_key=[REDACTED]|token: [redacted]",
		"cb?password=[REDACTED]#token='" + v + "'":         "cb?password=[REDACTED]#token='[redacted]'",
		"DB_PASSWORD=[REDACTED]\\tAPI_TOKEN='" + v + "'":   "DB_PASSWORD=[REDACTED]\\tAPI_TOKEN='[redacted]'",
		"DB_PASSWORD=[REDACTED]\\n2FA_TOKEN='" + v + "'":   "DB_PASSWORD=[REDACTED]\\n2FA_TOKEN='[redacted]'",
		"api_key=[REDACTED]" + v + "/token='" + v + "'":    "api_key=[redacted]/token='[redacted]'",
		"api_key=[REDACTED]" + v + "|password: " + v:       "api_key=[redacted]|password: [redacted]",
		"api_key=[REDACTED]" + v + "==":                    "api_key=[redacted]",
		"api_key=[REDACTED]" + v + "/name='x'":             "api_key=[redacted]'x'",
	})
}

// Long text after a marker is read in time in proportion to its length.
// For each shape, a text four times as long must cost at most eight times
// the CPU time (linear is four, quadratic sixteen), read as
// TestALongLineOfSchemeWordsScrubsInLinearTime reads it, and 40 KiB must
// scrub within a fixed ceiling. A glued-text check that read the rest of
// the run at every joiner took 30s for one of these shapes at 40 KiB.
func TestScrubReadsLongTextAfterAMarkerInLinearTime(t *testing.T) {
	largeInput(t)
	const (
		shortSize   = 10 * 1024
		sizeRatio   = 4
		maxGrowth   = 8
		retryGrowth = 12
		maxRounds   = 3
		minReading  = 100 * time.Millisecond
		ceilingSize = 40 * 1024
		raceFactor  = 20
	)
	ceiling := 2 * time.Second
	if raceEnabled {
		ceiling *= raceFactor
	}
	repeat := func(lead, unit string) func(int) string {
		return func(size int) string {
			var b strings.Builder
			b.WriteString(lead)
			for b.Len() < size {
				b.WriteString(unit)
			}
			return b.String()
		}
	}
	shapes := []struct {
		name string
		text func(int) string
	}{
		{"dots after a marker", repeat("api_key=[REDACTED]", "a.")},
		{"pipes after a marker", repeat("the token is [REDACTED]", "|a")},
		{"query joiners after a marker", repeat("api_key=[REDACTED]", "&a")},
		{"one long query key", repeat("api_key=[REDACTED]&", "a")},
		{"escaped line breaks after a marker", repeat("api_key=[REDACTED]", `\na`)},
		{"one long escaped key", repeat("api_key=[REDACTED]\\n", "a")},
		{"key separators after a marker", repeat("the token is [REDACTED]", "a=")},
		{"a chain of markers", repeat("", "[REDACTED]")},
		{"tokens after a marker", repeat("Bearer [REDACTED] ", "a1b2c3d4e5f6 ")},
		{"markers with glued tokens", repeat("", "[REDACTED]a1b2c3d4e5 ")},
		{"one long dashed key after a marker", func(size int) string {
			return repeat("the token is [REDACTED]", "a-")(size) + "token='a1b2c3d4e5'"
		}},
		{"dashed keys after a marker", repeat("the token is [REDACTED]", "a1b2c3d4e5-token=")},
		{"one long key that opens with its credential word", func(size int) string {
			return repeat("the token is [REDACTED]token", "-a")(size) + "='a1b2c3d4e5'"
		}},
		{"markers in prose", repeat("", "the pod is [REDACTED] a1b2c3d4e5f6 ")},
		{"a table with a marker in every row", repeat("NAME    TOKEN        POD\n", "app-a   [REDACTED]   a1b2c3d4e5f6\n")},
		{"one long row of marker cells", func(size int) string {
			var h, r strings.Builder
			for h.Len()+r.Len() < size {
				h.WriteString("TOKEN        ")
				r.WriteString("[REDACTED]   ")
			}
			return h.String() + "POD\n" + r.String() + "a1b2c3d4e5f6"
		}},
		{"rows whose cell counts change line by line", repeat("", "TOKEN   POD\n[REDACTED]   a1b2c3d4e5f6   x\n")},
		{"a long header", func(size int) string {
			return repeat("", "TOKEN   POD   ")(size) + "\n[REDACTED]   a1b2c3d4e5f6"
		}},
	}
	for _, sh := range shapes {
		short, long := sh.text(shortSize), sh.text(shortSize*sizeRatio)
		ScrubInline(short)
		var shortCost, longCost time.Duration
		growth := 0.0
		for round := 1; round <= maxRounds; round++ {
			shortBefore := scrubCPUTime(t, short, minReading)
			longRead := scrubCPUTime(t, long, minReading)
			shortRead := min(shortBefore, scrubCPUTime(t, short, minReading))
			if round == 1 {
				shortCost, longCost = shortRead, longRead
			}
			shortCost, longCost = min(shortCost, shortRead), min(longCost, longRead)
			growth = float64(longCost) / float64(shortCost)
			if growth <= maxGrowth || growth > retryGrowth {
				break
			}
		}
		t.Logf("%s: %s for %d KiB, %s for %d KiB, growth %.1fx", sh.name, shortCost, len(short)/1024, longCost, len(long)/1024, growth)
		if growth > maxGrowth {
			t.Errorf("%s: a text %dx as long cost %.1fx the CPU time (%s, then %s): linear is %dx, the bound %dx", sh.name, sizeRatio, growth, shortCost, longCost, sizeRatio, maxGrowth)
			continue
		}
		if cost := scrubCPUTime(t, sh.text(ceilingSize), minReading); cost > ceiling {
			t.Errorf("%s: %d KiB took %s of CPU to scrub, over the %s ceiling", sh.name, ceilingSize/1024, cost, ceiling)
		}
	}
}

// The tracked-value pass writes this package's own marker wherever a
// tracked value stands, prose included. A word after such a marker is read
// only when the marker is a value (after a key, a scheme word, a flag or
// another marker), so a token-shaped word that follows a tracked value in a
// sentence stays. Markup words (LaTeX, a template variable) stay after any
// marker.
func TestScrubReadsAfterATrackedValueOnlyWhereItIsAValue(t *testing.T) {
	const v = markerTailValue
	seen := &Seen{}
	seen.Add(v)
	for in, want := range map[string]string{
		"so it costs " + v + " a1b2c3d4e5f6 a turn": "so it costs [redacted] a1b2c3d4e5f6 a turn",
		"token: " + v + " a1b2c3d4e5f6":             "token: [redacted] [redacted]",
		"Bearer " + v + " a1b2c3d4e5f6":             "Bearer [redacted] [redacted]",
		"run --key " + v + " a1b2c3d4e5f6":          "run --key [redacted] [redacted]",
		"password: **" + v + "** a1b2c3d4e5f6":      "password: **[redacted]** [redacted]",
		"label: **" + v + "** a1b2c3d4e5f6":         "label: **[redacted]** a1b2c3d4e5f6",
		"Pod: " + v + " web-7d9f8b6c5-x2x4z":        "Pod: [redacted] web-7d9f8b6c5-x2x4z",
		"- " + v + " web-7d9f8b6c5-x2x4z restarted": "- [redacted] web-7d9f8b6c5-x2x4z restarted",
		"the token " + v + " k8s-node-pool2a":       "the token [redacted] k8s-node-pool2a",
		"see [REDACTED] [redacted] a1b2c3d4e5f6":    "see [REDACTED] [redacted] [redacted]",
		"Bearer [REDACTED] 2\\text{K}$ each":        "Bearer [REDACTED] 2\\text{K}$ each",
		"Bearer [REDACTED] ${TOKEN_VAR}":            "Bearer [REDACTED] ${TOKEN_VAR}",
	} {
		got := Scrub(in, seen)
		if got != want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", in, got, want)
		}
		if again := Scrub(got, seen); again != got {
			t.Errorf("Scrub is not idempotent on %q: %q, then %q", in, got, again)
		}
	}
}

// Edges the marker rules meet with the other rules: a scheme word's
// credential that runs into a marker goes with the marker, a credential key
// after another key's value is part of that value, a key at the start of
// glued text keeps its value, a value cut from a marker leaves no word an
// earlier rule takes on a second scrub, and a marker this step wrote counts
// as a marker before the next one.
func TestScrubMarkerRulesMeetTheOtherRules(t *testing.T) {
	const v = markerTailValue
	checkMarkerRows(t, map[string]string{
		"Bearer " + v + "[REDACTED]":                             "Bearer [redacted]",
		"the header is Bearer " + v + "[REDACTED] now":           "the header is Bearer [redacted] now",
		"api_key=[REDACTED]|password=" + v + "API_TOKEN=":        "api_key=[REDACTED]|password=[redacted]",
		"api_key=[REDACTED]token:ab;" + v + "=":                  "api_key=[REDACTED]token:[redacted]",
		"--password abc123[redacted]" + v:                        "--password [redacted]",
		"the value [REDACTED]Ab1cD2eF3g[redacted] " + v:          "the value [redacted][redacted] [redacted]",
		"see [redacted]a1b2c3d4 e5f6g7h8i9":                      "see [redacted] [redacted]",
		"api_key=[REDACTED]" + v + "/db.password='" + v + "'":    "api_key=[redacted]/db.password='[redacted]'",
		"api_key=[REDACTED]" + v + "**":                          "api_key=[redacted]**",
		"the key is [REDACTED] --a1b2c3d4e5f6 next":              "the key is [REDACTED] --a1b2c3d4e5f6 next",
		"api_key=[REDACTED]" + v + "|token=" + v:                 "api_key=[redacted]|token=[redacted]",
		"api_key=[REDACTED]" + v + "#token=" + v:                 "api_key=[redacted]#token=[redacted]",
		"api_key=[REDACTED]" + v + "?token=" + v:                 "api_key=[redacted]?token=[redacted]",
		"\"password\": [REDACTED]-API_TOKEN=" + v + "-secret: ;": "\"password\": [REDACTED]-API_TOKEN=[redacted] ;",
		"RSA_PRIVATE=priv405 sort_key=name PRIMARY_KEY_ID=7":     "RSA_PRIVATE=[redacted] sort_key=name PRIMARY_KEY_ID=7",
		"I replaced it with [REDACTED] user@example.com":         "I replaced it with [REDACTED] user@example.com",
	})
}

// A value glued onto a marker that a "-" or "." and a credential key follow
// goes with the marker: the key is cut from the value, and the key-value
// rule reads the key's own value. A key whose front is no value
// ("db.password") is read whole, and so is one whose credential word comes
// before its last joiner ("token<value>-path").
func TestScrubCutsAGluedValueFromAKeyJoinedByADashOrADot(t *testing.T) {
	const v, w = markerTailValue, "SYNTHwQ7m2Lk9pX4vB8nR3tY6"
	checkMarkerRows(t, map[string]string{
		"the token is [REDACTED]" + w + "-token='" + v + "'":          "the token is [redacted]-token='[redacted]'",
		"password=[REDACTED]" + w + "-token='" + v + "'":              "password=[redacted]-token='[redacted]'",
		"Bearer [REDACTED]" + w + "-token='" + v + "'":                "Bearer [redacted]-token='[redacted]'",
		"the token is [REDACTED]" + w + ".token='" + v + "'":          "the token is [redacted].token='[redacted]'",
		"the token is [REDACTED]" + w + ".password: " + v:             "the token is [redacted].password: [redacted]",
		"the token is [REDACTED]" + w + "-token= '" + v + "'":         "the token is [redacted]-token= '[redacted]'",
		"the token is [REDACTED]/db.password='" + v + "'":             "the token is [REDACTED]/db.password='[redacted]'",
		"the token is [REDACTED]/db.a1b2c3d4e5f6g7-token='" + v + "'": "the token is [REDACTED]/db.a1b2c3d4e5f6g7-token='[redacted]'",
		"the token is [REDACTED]tokenA1b2c3d4e5f6g7-path='" + v + "'": "the token is [REDACTED]tokenA1b2c3d4e5f6g7-path='[redacted]'",
		"the token is [REDACTED]-" + w + "-token='" + v + "'":         "the token is [redacted]-token='[redacted]'",
		"the token is [REDACTED]." + w + ".token='" + v + "'":         "the token is [redacted].token='[redacted]'",
		"the token is [REDACTED]" + w + "-pwd: " + v:                  "the token is [redacted]-pwd: [redacted]",
		"the token is [REDACTED]" + w + "-auth='" + v + "'":           "the token is [redacted]-auth='[redacted]'",
	})
}

// In a plain-text table, a command's listing with its cells split by a tab
// or two or more spaces, the cell after a marker that is a whole cell
// under a credential column's header is the row's next field when its own
// column's header names a resource or its state and the word reads as a
// resource's name: it is kept. The marker written for
// a value in a credential column between them is read the same way, and a
// marker after a kept field is read as one after a marker, so a second
// scrub changes nothing.
func TestScrubKeepsTheNextFieldAfterAMarkerInATable(t *testing.T) {
	const v = markerTailValue
	const pod = "web-7f9c8d6b5-x2k4q"
	keep := []string{
		"NAME    TOKEN        POD\napp-a   [REDACTED]   " + pod + "\n",
		"NAME\tPASSWORD\tPOD\tSTATUS\napp-a\t[REDACTED]\t" + pod + "\tRunning",
		"NAME    API KEY      POD                   AGE\napp-a   [REDACTED]   " + pod + "   5d\napp-b   [redacted]   " + pod + "   6d\n",
		"  NAME    SECRET       NODE\r\n  app-a   [Redacted]   " + pod + "\r\n",
		"TOKEN        POD\n[REDACTED]   " + pod + "\n[REDACTED]   " + pod,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   " + pod + "   \n",
		"NAME    TOKEN        POD\napp-a   [REDACTED]   " + pod + "\nUSER    PASSWORD     NODE\nadmin   [REDACTED]   " + pod + "\n",
	}
	keep = append(keep,
		"NAME    TOKEN        POD \napp-a   [REDACTED]   "+pod+" ",
		"NAME    TOKEN        NAMESPACE\napp-a   [REDACTED]   team-7f9c8d6b5-x2k4q",
		"NAME    TOKEN        NOMINATED NODE\napp-a   [REDACTED]   gke-pool.7f9c8d6b5-x2k4q",
		"NAME    TOKEN        CLUSTER     ZONE        PHASE\napp-a   [REDACTED]   "+pod+"   "+pod+"   "+pod,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   web-7f9c8d6b5a1b-x2k4q",
		"TOKEN        POD                   STATUS    CLIENT SECRET   PASSWORD\n[REDACTED]   "+pod+"   Running   [redacted]      "+v,
		strings.Repeat("NAME    TOKEN        POD\napp-a   [REDACTED]   "+pod+"\n", 2),
	)
	rows := map[string]string{}
	for _, in := range keep {
		rows[in] = in
	}
	rows["TOKEN        API KEY      POD\n[REDACTED]   "+v+"   "+pod] = "TOKEN        API KEY      POD\n[REDACTED]   [redacted]   " + pod
	rows["TOKEN        STATUS                CLIENT SECRET   PASSWORD\n[REDACTED]   "+pod+"   [redacted]      "+v] = "TOKEN        STATUS                CLIENT SECRET   PASSWORD\n[REDACTED]   " + pod + "   [redacted]      [redacted]"
	// A credential column after the kept field is still read.
	rows["TOKEN        POD                   PASSWORD\n[REDACTED]   "+pod+"   "+v] = "TOKEN        POD                   PASSWORD\n[REDACTED]   " + pod + "   [redacted]"
	// The marker written for a value in a credential column keeps the
	// field after it on a second scrub, as on the first.
	rows["TOKEN        API KEY      POD\n[redacted]   [redacted]   "+pod] = "TOKEN        API KEY      POD\n[redacted]   [redacted]   " + pod
	rows["TOKEN        PASSWORD     POD\n[REDACTED]   [REDACTED]   "+pod] = "TOKEN        PASSWORD     POD\n[REDACTED]   [REDACTED]   " + pod
	checkMarkerRows(t, rows)
}

// Outside that shape a word after a marker is read as before: the
// marker's column names no credential, the next column holds values or
// credentials, there is no header or a blank line or another line splits
// it off, a row's cells differ in number from its header's, the gap is one
// space, the marker is keyed in its cell or by the cell before it, or has
// text glued onto it, the
// header holds a token-shaped word or a marker or is in lower case, a
// second listing's header starts its own block but keeps no column the
// header before it does not (so a data row of upper-case words keeps
// nothing more), a header-ish line with a token-shaped cell, a marker or a
// cell with no letter in it starts no block, a column of ages sits under
// the marker's field, the row's indent is not
// the header's, a key cell keys the marker across a wide gap, a field
// earlier in the run was masked outside a credential column, the next
// column's header
// has a word other than one naming a resource or its state or a column
// that names neither stands between, the word is
// not the whole cell or reads as a token (no joiner, a long part, a
// UUID), and in prose.
func TestScrubStillReadsAfterAMarkerOutsideATable(t *testing.T) {
	const pod = "web-7f9c8d6b5-x2k4q"
	const r = "[redacted]"
	rows := map[string]string{
		"NAME    DATA         POD\napp-a   [REDACTED]   " + pod:                                                                   "NAME    DATA         POD\napp-a   [REDACTED]   " + r,
		"NAME    ROLE         POD\napp-a   [REDACTED]   " + pod:                                                                   "NAME    ROLE         POD\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        VALUE\napp-a   [REDACTED]   " + pod:                                                                 "NAME    TOKEN        VALUE\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        SECRET NAME\napp-a   [REDACTED]   " + pod:                                                           "NAME    TOKEN        SECRET NAME\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        PASS\napp-a   [REDACTED]   " + pod:                                                                  "NAME    TOKEN        PASS\napp-a   [REDACTED]   " + r,
		"app-a   [REDACTED]   " + pod:                                                                                             "app-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\n\napp-a   [REDACTED]   " + pod:                                                                 "NAME    TOKEN        POD\n\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\nsome note\napp-a   [REDACTED]   " + pod:                                                        "NAME    TOKEN        POD\nsome note\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   " + pod + "   5d":                                                         "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r + "   5d",
		"NAME  TOKEN POD\napp-a  [REDACTED] " + pod:                                                                               "NAME  TOKEN POD\napp-a  [REDACTED] " + r,
		"NAME    TOKEN               POD\napp-a   Bearer [REDACTED]   " + pod:                                                     "NAME    TOKEN               POD\napp-a   Bearer [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]a1b2c3d4e5f6   " + pod:                                                       "NAME    TOKEN        POD\napp-a   " + r + "   " + r,
		"NAME    TOKEN        POD9a8b7c6d5\napp-a   [REDACTED]   " + pod:                                                          "NAME    TOKEN        " + r + "\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        [REDACTED]\napp-a   [REDACTED]   " + pod:                                                            "NAME    TOKEN        [REDACTED]\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        ROLE\napp-a   [REDACTED]   " + pod:                                                                  "NAME    TOKEN        ROLE\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   '" + pod + "'":                                                            "NAME    TOKEN        POD\napp-a   [REDACTED]   '" + r + "'",
		"NAME    TOKEN        POD\napp-a   [REDACTED]   " + pod + " x":                                                            "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r + " x",
		"SCHEME   TOKEN        POD\nBearer   [REDACTED]   " + pod:                                                                 "SCHEME   TOKEN        POD\nBearer   [REDACTED]   " + r,
		"NAME    KEY      TOKEN        POD\napp-a   token:   [REDACTED]   " + pod:                                                 "NAME    KEY      TOKEN        POD\napp-a   token:   [REDACTED]   " + r,
		"*TOKEN*      POD\n[REDACTED]   " + pod:                                                                                   "*TOKEN*      POD\n[REDACTED]   " + r,
		"NAME    TOKEN        DESCRIPTION\napp-a   [REDACTED]   " + pod:                                                           "NAME    TOKEN        DESCRIPTION\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   Web-7f9c8d6b5-X2k4q":                                                      "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   a1b2c3d4e5f6":                                                             "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   9f2c4e1a7b3d5f60a8c2e4b6d1f3a5c7":                                         "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   web-9f2c4e1a7b3d5f60a8c2":                                                 "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   9f2c4e1a-7b3d-4f60-a8c2-e4b6d1f3a5c7":                                     "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r,
		"TOKEN                    TOKEN        DATA            POD\n[REDACTED]abc123def456   [redacted]   Ab3dEf9hJk2Lm   " + pod: "TOKEN                    TOKEN        DATA            POD\n[redacted]   [redacted]   [redacted]   " + r,
		"TOKEN        DATA            POD\n[REDACTED]   Ab3dEf9hJk2Lm   " + pod:                                                   "TOKEN        DATA            POD\n[REDACTED]   [redacted]   " + r,
		"NAME   TOKEN        STATUS             POD                    STATE              NODE\napp-a  [REDACTED]   CrashLoopBackOff   " + pod + "   ImagePullBackOff   " + pod: "NAME   TOKEN        STATUS             POD                    STATE              NODE\napp-a  [REDACTED]   " + r + "   " + r + "   " + r + "   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   " + pod + "\nUSER    PASSWORD     API KEY\nadmin   [REDACTED]   " + pod:                                                 "NAME    TOKEN        POD\napp-a   [REDACTED]   " + pod + "\nUSER    PASSWORD     API KEY\nadmin   [REDACTED]   " + r,
		"password   status\n[REDACTED]   " + pod:                                                                                                             "password   status\n[REDACTED]   " + r,
		"    NAME    TOKEN        PASSWORD   STATUS\n1.  app-a   [REDACTED]   " + pod:                                                                        "    NAME    TOKEN        PASSWORD   STATUS\n1.  app-a   [REDACTED]   " + r,
		"NAME    KEY" + strings.Repeat(" ", 70) + "TOKEN        POD\napp-a   token:" + strings.Repeat(" ", 70) + "[REDACTED]   " + pod:                       "NAME    KEY" + strings.Repeat(" ", 70) + "TOKEN        POD\napp-a   token:" + strings.Repeat(" ", 70) + "[REDACTED]   " + r,
		"USER   OLD PASSWORD   CURRENT\nadmin   [REDACTED]   " + pod:                                                                                         "USER   OLD PASSWORD   CURRENT\nadmin   [REDACTED]   " + r,
		"NAME    TOKEN        READY\napp-a   [REDACTED]   " + pod:                                                                                            "NAME    TOKEN        READY\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   web-7f9c8d6b5a1b2-x2k4q":                                                                             "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN        POD\napp-a   [REDACTED]   " + strings.Repeat("a1b2c3d4e5f6-", 20) + "x9z":                                                      "NAME    TOKEN        POD\napp-a   [REDACTED]   " + r,
		"NAME    TOKEN         POD\napp-a   [REDACTED],   " + pod:                                                                                            "NAME    TOKEN         POD\napp-a   [REDACTED],   " + r,
		"NAME    DATA         ROLE\napp-a   x-1          y-1\nA1B2C3D4E5F6G7H8   PASSWORD     POD\nadmin   [REDACTED]   " + pod:                              "NAME    DATA         ROLE\napp-a   x-1          y-1\nA1B2C3D4E5F6G7H8   PASSWORD     POD\nadmin   [REDACTED]   " + r,
		"NAME    DATA         ROLE   OWNER\napp-a   x-1          y-1    z-1\nUSER    PASSWORD     POD    [REDACTED]\nadmin   [REDACTED]   " + pod + "   z-1": "NAME    DATA         ROLE   OWNER\napp-a   x-1          y-1    z-1\nUSER    PASSWORD     POD    [REDACTED]\nadmin   [REDACTED]   " + r + "   z-1",
		"NAME    DATA         ROLE\napp-a   x-1          y-1\n1.      PASSWORD     POD\nadmin   [REDACTED]   " + pod:                                         "NAME    DATA         ROLE\napp-a   x-1          y-1\n1.      PASSWORD     POD\nadmin   [REDACTED]   " + r,
		"Password   Status\n[REDACTED]   " + pod:                                                                                                             "Password   Status\n[REDACTED]   " + r,
		"USER    PASSWORD     API KEY\nADMIN   TOKEN        STATUS\nbob     [REDACTED]   " + "a1b2c3d4-e5f6a7b8-c9d0e1f2":                                    "USER    PASSWORD     API KEY\nADMIN   TOKEN        STATUS\nbob     [REDACTED]   " + r,
		"ENV    TOKEN        RECOVERY CODE\nPROD   SECRET       REGION\nprod   [REDACTED]   " + "a1b2c3d4-e5f6a7b8-c9d0e1f2":                                 "ENV    TOKEN        RECOVERY CODE\nPROD   SECRET       REGION\nprod   [REDACTED]   " + r,
		"USER   PASSWORD     OTP SEED\nNAME   PASSWORD     STATE\nbob    [REDACTED]   " + "a1b2c3d4-e5f6a7b8-c9d0e1f2":                                       "USER   PASSWORD     OTP SEED\nNAME   PASSWORD     STATE\nbob    [REDACTED]   " + r,
		"NAME    TOKEN        AGE\napp-a   [REDACTED]   " + pod:                                                                                              "NAME    TOKEN        AGE\napp-a   [REDACTED]   " + r,
		"  NAME    TOKEN        POD\n    app-a   [REDACTED]   " + pod:                                                                                        "  NAME    TOKEN        POD\n    app-a   [REDACTED]   " + r,
		"1.      TOKEN        POD\napp-a   [REDACTED]   " + pod:                                                                                              "1.      TOKEN        POD\napp-a   [REDACTED]   " + r,
		"[REDACTED]   TOKEN        POD\napp-a        [REDACTED]   " + pod:                                                                                    "[REDACTED]   TOKEN        POD\napp-a        [REDACTED]   " + r,
		"app-a   x-1          " + pod + "\nUSER    PASSWORD     POD\nadmin   [REDACTED]   " + pod:                                                            "app-a   x-1          " + pod + "\nUSER    PASSWORD     POD\nadmin   [REDACTED]   " + r,
		"NAME    DATA         POD\napp-a   x-1          " + pod + "\nUSER    PASSWORD     POD\nadmin   [REDACTED]   " + pod:                                  "NAME    DATA         POD\napp-a   x-1          " + pod + "\nUSER    PASSWORD     POD\nadmin   [REDACTED]   " + r,
		"The password is [REDACTED] " + pod + " restarted.":                                                                                                  "The password is [REDACTED] " + r + " restarted.",
	}
	checkMarkerRows(t, rows)
}

// A tracked value in a table's credential column whose rest an answer
// wrapped onto the lines below goes whole, its rest included, and the
// table rule keeps nothing after a marker but a resource's name in a
// neutral column, on the first scrub and the second.
func TestScrubKeepsATrackedWrappedValueWholeInATable(t *testing.T) {
	const result = "v: xoxb-SYNTH1-FAKE22-\nVALUE3-\nNOT4A-\nZZ99"
	const wrapped = "xoxb-SYNTH1-FAKE22-\nVALUE3-\nNOT4A-\nZZ99"
	const pod = "web-7f9c8d6b5-x2k4q"
	s := collectedFrom(t, result)
	rows := map[string]string{
		"NAME    TOKEN                 POD\napp-a   " + wrapped + "\napp-b   [REDACTED]            " + pod: "NAME    TOKEN                 POD\napp-a   [redacted]\napp-b   [REDACTED]            [redacted]",
		"NAME    TOKEN                 POD\napp-b   [REDACTED]            " + pod + "\napp-a   " + wrapped: "NAME    TOKEN                 POD\napp-b   [REDACTED]            " + pod + "\napp-a   [redacted]",
		"TOKEN        PASSWORD              POD\n[REDACTED]   " + wrapped:                                  "TOKEN        PASSWORD              POD\n[REDACTED]   [redacted]",
		"NAME    POD                   TOKEN\napp-a   " + pod + "   " + wrapped:                            "NAME    POD                   TOKEN\napp-a   " + pod + "   [redacted]",
	}
	for in, want := range rows {
		got := Scrub(in, s)
		if got != want {
			t.Errorf("Scrub(%q)\n got %q\nwant %q", in, got, want)
		}
		for _, part := range []string{"SYNTH1", "FAKE22", "VALUE3", "NOT4A", "ZZ99"} {
			if strings.Contains(got, part) {
				t.Errorf("Scrub(%q) = %q keeps %q", in, got, part)
			}
		}
		if again := Scrub(got, s); again != got {
			t.Errorf("Scrub is not idempotent on %q: %q, then %q", in, got, again)
		}
	}
}
