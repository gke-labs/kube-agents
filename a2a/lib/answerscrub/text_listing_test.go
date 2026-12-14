package answerscrub

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

// listingLine is one line of a listing in a test: a row with its cells and
// what stands around them (before the first cell, between two cells, after
// the last), or text that is no row.
type listingLine struct {
	text  string
	cells []string
	gaps  []string
}

func row(parts ...string) listingLine {
	// parts alternate: gap, cell, gap, cell, ..., gap.
	var l listingLine
	for i, p := range parts {
		if i%2 == 0 {
			l.gaps = append(l.gaps, p)
		} else {
			l.cells = append(l.cells, p)
		}
	}
	return l
}

func note(text string) listingLine { return listingLine{text: text} }

// plainListing is the listing as text, with cells in place of each row's.
func plainListing(lines []listingLine, cells [][]string) string {
	var out []string
	r := 0
	for _, l := range lines {
		if l.cells == nil {
			out = append(out, l.text)
			continue
		}
		var b strings.Builder
		for c := range l.cells {
			b.WriteString(l.gaps[c])
			b.WriteString(cells[r][c])
		}
		b.WriteString(l.gaps[len(l.cells)])
		out = append(out, b.String())
		r++
	}
	return strings.Join(out, "\n")
}

func listingCells(lines []listingLine) [][]string {
	var cells [][]string
	for _, l := range lines {
		if l.cells != nil {
			cells = append(cells, l.cells)
		}
	}
	return cells
}

// markdownTwin is the same cells as a markdown pipe table: the first row,
// a delimiter row, and each row below it.
func markdownTwin(cells [][]string) string {
	line := func(r []string) string { return "| " + strings.Join(r, " | ") + " |" }
	delimiter := make([]string, len(cells[0]))
	for i := range delimiter {
		delimiter[i] = "---"
	}
	out := []string{line(cells[0]), line(delimiter)}
	for _, r := range cells[1:] {
		out = append(out, line(r))
	}
	return strings.Join(out, "\n")
}

// twinCells is the cells of a scrubbed markdownTwin, its delimiter row left out.
func twinCells(t *testing.T, table string, want [][]string) [][]string {
	t.Helper()
	var cells [][]string
	for i, l := range strings.Split(table, "\n") {
		if i == 1 {
			continue
		}
		cells = append(cells, strings.Split(strings.TrimSuffix(strings.TrimPrefix(l, "| "), " |"), " | "))
	}
	if len(cells) != len(want) {
		t.Fatalf("the scrubbed table has %d rows, want %d: %q", len(cells), len(want), table)
	}
	for r := range cells {
		if len(cells[r]) != len(want[r]) {
			t.Fatalf("row %d of the scrubbed table has %d cells, want %d: %q", r, len(cells[r]), len(want[r]), table)
		}
	}
	return cells
}

const (
	listingToken    = "Qm7Lp2Zx9Rt4Vb6Nc8Wd3Yk5Hs1"
	listingPassword = "blue-kettle-4471-orbit"
)

var textListings = []struct {
	name  string
	lines []listingLine
	want  string
}{
	{
		name:  "columns aligned with spaces",
		lines: []listingLine{row("", "USER", "   ", "PASSWORD", ""), row("", "carol", "  ", listingToken, "")},
		want:  "USER   PASSWORD\ncarol  [redacted]",
	},
	{
		name:  "columns split by a tab",
		lines: []listingLine{row("", "USER", "\t", "PASSWORD", ""), row("", "carol", "\t", listingToken, "")},
		want:  "USER\tPASSWORD\ncarol\t[redacted]",
	},
	{
		name:  "the value in the middle column",
		lines: []listingLine{row("", "NAME", "   ", "API KEY", "   ", "AGE", ""), row("", "web", "    ", listingToken, "   ", "5d", "")},
		want:  "NAME   API KEY   AGE\nweb    [redacted]   5d",
	},
	{
		name: "two rows",
		lines: []listingLine{
			row("", "USER", "    ", "PASSWORD", ""),
			row("", "carol", "   ", listingToken, ""),
			row("", "dave", "    ", listingPassword, ""),
		},
		want: "USER    PASSWORD\ncarol   [redacted]\ndave    [redacted]",
	},
	{
		name:  "a divider line under the header",
		lines: []listingLine{row("", "Name", "   ", "Password", ""), note("----   --------"), row("", "carol", "  ", listingToken, "")},
		want:  "Name   Password\n----   --------\ncarol  [redacted]",
	},
	{
		name:  "a header in small letters",
		lines: []listingLine{row("", "user", "   ", "password", ""), row("", "carol", "  ", listingToken, "")},
		want:  "user   password\ncarol  [redacted]",
	},
	{
		name: "in a code fence after a command line",
		lines: []listingLine{
			note("```"), note("$ toolctl users list"),
			row("", "USER", "   ", "PASSWORD", ""), row("", "carol", "  ", listingToken, ""),
			note("```"),
		},
		want: "```\n$ toolctl users list\nUSER   PASSWORD\ncarol  [redacted]\n```",
	},
	{
		name: "a frame with bars between the cells",
		lines: []listingLine{
			row(" ", "login", " | ", "passwd", " "), note("-------+--------"),
			row(" ", "carol", " | ", listingToken, ""), note("(1 row)"),
		},
		want: " login | passwd \n-------+--------\n carol | [redacted]\n(1 row)",
	},
	{
		name: "a boxed frame",
		lines: []listingLine{
			note("+-------+----------+"), row("| ", "user", "  | ", "password", " |"), note("+-------+----------+"),
			row("| ", "carol", " | ", listingToken, " |"), note("+-------+----------+"),
		},
		want: "+-------+----------+\n| user  | password |\n+-------+----------+\n| carol | [redacted] |\n+-------+----------+",
	},
	{
		name:  "comma-separated values",
		lines: []listingLine{row("", "user", ",", "password", ""), row("", "carol", ",", listingToken, "")},
		want:  "user,password\ncarol,[redacted]",
	},
	{
		name:  "a key column and a value column",
		lines: []listingLine{row("", "KEY", "        ", "VALUE", ""), row("", "region", "     ", "us-east1", ""), row("", "password", "   ", listingToken, "")},
		want:  "KEY        VALUE\nregion     us-east1\npassword   [redacted]",
	},
	{
		name:  "a sentence before the listing",
		lines: []listingLine{note("The accounts:"), note(""), row("", "HOST", "              ", "AUTH TOKEN", ""), row("", "reg.example.com", "   ", listingToken, "")},
		want:  "The accounts:\n\nHOST              AUTH TOKEN\nreg.example.com   [redacted]",
	},
	{
		name:  "a line with a gap directly above the header",
		lines: []listingLine{note("Two accounts.  Both are active."), row("", "USER", "    ", "PASSWORD", ""), row("", "carol", "   ", listingToken, "")},
		want:  "Two accounts.  Both are active.\nUSER    PASSWORD\ncarol   [redacted]",
	},
	{
		name:  "columns split by two tabs",
		lines: []listingLine{row("", "USER", "\t\t", "PASSWORD", ""), row("", "carol", "\t\t", listingToken, "")},
		want:  "USER\t\tPASSWORD\ncarol\t\t[redacted]",
	},
	{
		name:  "a header that its divider line makes one",
		lines: []listingLine{row("", "User #", "   ", "Password", ""), note("------   --------"), row("", "7", "        ", listingToken, "")},
		want:  "User #   Password\n------   --------\n7        [redacted]",
	},
	{
		name:  "a header in capitals with a digit",
		lines: []listingLine{row("", "ZONE 1", "   ", "API KEY", ""), row("", "web", "      ", listingToken, "")},
		want:  "ZONE 1   API KEY\nweb      [redacted]",
	},
	{
		name:  "a header in small letters with two words",
		lines: []listingLine{row("", "host", "              ", "auth token", ""), row("", "reg.example.com", "   ", listingToken, "")},
		want:  "host              auth token\nreg.example.com   [redacted]",
	},
	{
		name:  "a key column and a value column in small letters",
		lines: []listingLine{row("", "key", "        ", "value", ""), row("", "region", "     ", "us-east1", ""), row("", "password", "   ", listingToken, "")},
		want:  "key        value\nregion     us-east1\npassword   [redacted]",
	},
}

// Each listing below is scrubbed as the markdown table with the same cells
// is: each cell the table rule redacts there is redacted here, and every
// other byte of the listing stays as written.
func TestScrubInlineTextListingReadsAsItsMarkdownTable(t *testing.T) {
	for _, tc := range textListings {
		t.Run(tc.name, func(t *testing.T) {
			cells := listingCells(tc.lines)
			text := plainListing(tc.lines, cells)
			got := ScrubInline(text)
			if got != tc.want {
				t.Errorf("ScrubInline(%q) = %q, want %q", text, got, tc.want)
			}
			twin := twinCells(t, ScrubInline(markdownTwin(cells)), cells)
			if byTwin := plainListing(tc.lines, twin); got != byTwin {
				t.Errorf("ScrubInline(%q) = %q, but its markdown table gives %q", text, got, byTwin)
			}
			if again := ScrubInline(got); again != got {
				t.Errorf("a second ScrubInline changed %q to %q", got, again)
			}
		})
	}
}

// A redaction marker in a listing, in any letter case, stays as written,
// and the values of the other rows are redacted. A second scrub changes
// nothing.
func TestScrubInlineTextListingKeepsAMarkerAsWritten(t *testing.T) {
	for text, want := range map[string]string{
		"USER    PASSWORD\ncarol   [REDACTED]\ndave    " + listingPassword:                          "USER    PASSWORD\ncarol   [REDACTED]\ndave    [redacted]",
		"USER    PASSWORD     AGE\ncarol   [Redacted]   5d\ndave    " + listingToken + "   6d":      "USER    PASSWORD     AGE\ncarol   [Redacted]   5d\ndave    [redacted]   6d",
		"user,password,age\ncarol,[REDACTED],5d\ndave," + listingToken + ",6d":                      "user,password,age\ncarol,[REDACTED],5d\ndave,[redacted],6d",
		" login | passwd \n-------+--------\n carol | [redacted]\n dave  | " + listingPassword:      " login | passwd \n-------+--------\n carol | [redacted]\n dave  | [redacted]",
		"PASSWORD   TOKEN        AGE\nBearer     [REDACTED]   5d\n" + listingPassword + "   -   6d": "PASSWORD   TOKEN        AGE\nBearer     [REDACTED]   5d\n[redacted]   -   6d",
	} {
		got := ScrubInline(text)
		if got != want {
			t.Errorf("ScrubInline(%q) = %q, want %q", text, got, want)
		}
		if again := ScrubInline(got); again != got {
			t.Errorf("a second ScrubInline changed %q to %q", got, again)
		}
	}
}

// The listing rule reads the text the other rules have finished: a cell
// that holds a key and its value, on one line or over lines, is theirs.
func TestScrubInlineTextListingRunsAfterTheOtherRules(t *testing.T) {
	text := "NOTE                                 PASSWORD                 AGE\ntoken: " + listingToken + "   " + listingPassword + "   5d"
	if got := ScrubInline(text); strings.Contains(got, listingToken) || strings.Contains(got, listingPassword) {
		t.Errorf("ScrubInline(%q) = %q, want both values redacted", text, got)
	}
	wrapped := "NAME   PASSWORD\nweb    password=\"kettle77\n" + listingPassword + "\n[redacted]c29tZXN5bnRoZXRpY3ZhbHVlMTIz\""
	if got, want := ScrubInline(wrapped), "NAME   PASSWORD\nweb    password=\"[redacted]\""; got != want {
		t.Errorf("ScrubInline(%q) = %q, want %q", wrapped, got, want)
	}
}

// The other rules read the markers the listing rule writes in the same
// scrub, so a second scrub changes nothing.
func TestScrubInlineTextListingIsStableAtASecondScrub(t *testing.T) {
	for _, text := range []string{
		"NAME    COUNT   PASSWORD\nauth:   3       " + listingPassword + ";",
		"API KEY   STATUS\ntoken     Bearer node-a1b2c3d4e5.zone-b",
		"SECRET, API KEY\ntoken:, Authorization:",
	} {
		got := ScrubInline(text)
		if again := ScrubInline(got); again != got {
			t.Errorf("ScrubInline(%q) = %q, and a second ScrubInline changed it to %q", text, got, again)
		}
	}
}

// A listing in a tool result adds no value to the seen set.
func TestTextListingInAToolResultTracksNoValue(t *testing.T) {
	raw, err := json.Marshal("USER    PASSWORD\ncarol   " + listingPassword)
	if err != nil {
		t.Fatal(err)
	}
	var seen Seen
	seen.CollectToolResult(raw)
	if values := seen.Values(); len(values) != 0 {
		t.Errorf("the seen set holds %q after the listing, want no value", values)
	}
}

// Where the scrub hands its values to a sink, its caller drops the text,
// and the listing rule does not run: the text comes back as the other
// rules wrote it, and the sink gets no value.
func TestTextListingDoesNotRunWithASink(t *testing.T) {
	text := "USER    PASSWORD\ncarol   " + listingPassword
	var values []string
	got := scrubInlineTo(text, func(value string) { values = append(values, value) })
	if want := scrubInlineRules(text, nil); got != want {
		t.Errorf("scrubInlineTo(%q) with a sink = %q, want the text of the other rules, %q", text, got, want)
	}
	if len(values) != 0 {
		t.Errorf("the sink got %q, want no value", values)
	}
}

// A second header line in a listing stays as written: a line of upper-case
// labels with the header's cell count whose cells under a credential header
// name a column. If it names a credential past its first cell, or a column
// of values in its second cell, the rows below it are read under it, and
// under the first header as the rows above it are. A line with another word
// under a credential header, or with another cell count, is a row.
func TestScrubInlineTextListingKeepsASecondHeaderLine(t *testing.T) {
	for _, tc := range []struct{ name, text, want string }{
		{
			"a second header line with no credential column",
			"USER    PASSWORD\nNAME    STATUS\ncarol   " + listingPassword,
			"USER    PASSWORD\nNAME    STATUS\ncarol   [redacted]",
		},
		{
			"a second header line with a credential column",
			"USER   PASSWORD   STATE\nNAME   PASSWORD   AGE\nweb    " + listingToken + "   5d",
			"USER   PASSWORD   STATE\nNAME   PASSWORD   AGE\nweb    [redacted]   5d",
		},
		{
			"a second header line that names the only credential column",
			"NAME    STATUS\nUSER    PASSWORD\ncarol   " + listingPassword,
			"NAME    STATUS\nUSER    PASSWORD\ncarol   [redacted]",
		},
		{
			"a second header line that names one more credential column",
			"USER   PASSWORD   NOTE\nNAME   STATUS     TOKEN\nweb    " + listingPassword + "   " + listingToken,
			"USER   PASSWORD   NOTE\nNAME   STATUS     TOKEN\nweb    [redacted]   [redacted]",
		},
		{
			"a second header line that names no column to read is passed over",
			"NAME    STATUS\nUSER    PASSWORD\nROLE    STATE\ncarol   " + listingPassword,
			"NAME    STATUS\nUSER    PASSWORD\nROLE    STATE\ncarol   [redacted]",
		},
		{
			"a key and value header below another header",
			"NAME       STATUS\nKEY        VALUE\npassword   " + listingPassword,
			"NAME       STATUS\nKEY        VALUE\npassword   [redacted]",
		},
		{
			"a row below an upper-case line that names a credential past its first cell is read under it",
			"FIELD      KIND\nUSERNAME   TEXT\nLOGIN      PASSWORD\nEMAIL      TEXT\nphone      text",
			"FIELD      KIND\nUSERNAME   TEXT\nLOGIN      PASSWORD\nEMAIL      TEXT\nphone      [redacted]",
		},
		{
			"a row of upper-case words is a row, and the rows below it stay under the header above",
			"USER    PASSWORD   STATE\nADMIN   HUNTER     TOKEN\nweb     " + listingPassword + "   " + listingToken,
			"USER    PASSWORD   STATE\nADMIN   [redacted]     TOKEN\nweb     [redacted]   " + listingToken,
		},
		{
			"a key row is a row, also where its value names a credential",
			"KEY      VALUE\nTOKEN    PASSWORD\nregion   " + listingPassword,
			"KEY      VALUE\nTOKEN    PASSWORD\nregion   " + listingPassword,
		},
		{
			"a row of upper-case words is a row",
			"USER    PASSWORD\nBOB     HUNTER\ncarol   " + listingPassword,
			"USER    PASSWORD\nBOB     [redacted]\ncarol   [redacted]",
		},
		{
			"a line with another cell count is a row",
			"USER    PASSWORD   STATE\nADMIN   TOKEN\nweb     " + listingToken + "   5d",
			"USER    PASSWORD   STATE\nADMIN   [redacted]\nweb     [redacted]   5d",
		},
		{
			"a key row under a key and value header is a row",
			"KEY        VALUE\nPASSWORD   TOKEN",
			"KEY        VALUE\nPASSWORD   [redacted]",
		},
	} {
		got := ScrubInline(tc.text)
		if got != tc.want {
			t.Errorf("%s: ScrubInline(%q) = %q, want %q", tc.name, tc.text, got, tc.want)
		}
		if again := ScrubInline(got); again != got {
			t.Errorf("%s: a second ScrubInline changed %q to %q", tc.name, got, again)
		}
	}
}

// A markdown table with a delimiter row is a framed listing too, so both
// rules read it. The result is the result of the table rule.
func TestScrubInlineMarkdownTableStaysAsTheTableRuleWroteIt(t *testing.T) {
	text := "| Name | Note | Token |\n| --- | --- | --- |\n| web | `x|y` | " + listingToken + " |"
	want := "| Name | Note | Token |\n| --- | --- | --- |\n| web | `x|y` | [redacted] |"
	got := ScrubInline(text)
	if got != want {
		t.Errorf("ScrubInline(%q) = %q, want %q", text, got, want)
	}
	if again := ScrubInline(got); again != got {
		t.Errorf("a second ScrubInline changed %q to %q", got, again)
	}
}

// A listing of resources, of states or of settings, a cell with a
// placeholder or a marker, a command line, and prose with gaps or commas
// have no value to redact: each stays as written.
func TestScrubInlineTextListingWithNoValueStaysAsWritten(t *testing.T) {
	for _, text := range []string{
		"NAME     TYPE     DATA   AGE\napp-db   Opaque   2      5d",
		"NAME      SECRETS   AGE\ndefault   1         5d",
		"USER    PASSWORD\ncarol   <none>",
		"USER    PASSWORD\ncarol   ********",
		"NAME   TOKEN   AGE\nweb    yes     5d",
		"NAME    PASSWORD SET   LAST LOGIN\ncarol   true           2026-12-01",
		"KEY        VALUE\nreplicas   3\nimage      nginx:1.27",
		// A table of upper-case rows, one with the name of a credential.
		"KEY         VALUE\nAPI_TOKEN   UNSET\nLOG_LEVEL   INFO\nregion      us-east1",
		"VARIABLE      SOURCE\nLOG_LEVEL     CONFIGMAP\nDB_PASSWORD   SECRET\nDB_HOST       CONFIGMAP",
		"CHECK      RESULT\nDNS        OK\nPASSWORD   SET\nMFA        ENABLED",
		"CHECK      RESULT\nPASSWORD   SET\ndns        ok",
		"COLUMN     TYPE\nEMAIL      VARCHAR\nPASSWORD   VARCHAR\nCREATED    DATETIME",
		"USER    PASSWORD\ncarol   [redacted]",
		"USER    PASSWORD\nNAME    PASSWORD",
		"NAME   READY   STATUS    RESTARTS   AGE\nweb    1/1     Running   0          5d",
		"name,zone,nodes\nalpha,us-east1-b,3",
		" id | name  \n----+-------\n  1 | alpha\n(1 row)",
		"The rollout finished.  Three pods are ready.\nNo restarts so far.  The service answers.",
		// The first column of a command's listing names resources.
		"NAME          STORE           REFRESH INTERVAL   STATUS         READY\ndb-password   vault-backend   1h                 SecretSynced   True",
		"NAME          TYPE     DATA   AGE   LABELS\ndb-password   Opaque   1      5d    app=web",
		" Column   | Type \n----------+------\n password | text",
		// A command line with a pipe, sentences, and a line above a line
		// of dashes are no header.
		"kubectl get secret db -o yaml | grep password\nkubectl get secret db -o yaml | grep username",
		"Then rotate the token.  Update the password\nNext restart the pod.  Check the logs",
		"Rotate it.  Update the password\nNext restart.  Check the logs",
		"get secrets | grep password\nget secrets | grep username",
		"Rotation plan 2, the password\n---\nweb, us-east1",
		"First rotate the old token  Then update the password\nweb  us-east1",
		"Rotation plan, next steps\n---\npassword, rotated weekly",
		"Step 1  the password\n--------------------\nweb  us-east1",
		"db-1    password\nweb     us-east1",
		"password   note\nus-east1   primary",
		// A comma-separated row with another cell count ends the listing.
		"key,value\nregion,us-east1\nThe password, as agreed, rotates weekly",
	} {
		if got := ScrubInline(text); got != text {
			t.Errorf("ScrubInline(%q) = %q, want it as written", text, got)
		}
	}
}

// A long listing is read in time in proportion to its length. For each
// shape, a text four times as long must cost at most eight times the CPU
// time (linear is four, quadratic sixteen), read as
// TestScrubReadsLongTextAfterAMarkerInLinearTime reads it.
func TestScrubReadsALongTextListingInLinearTime(t *testing.T) {
	const (
		shortSize   = 10 * 1024
		sizeRatio   = 4
		maxGrowth   = 8
		retryGrowth = 12
		maxRounds   = 3
		minReading  = 100 * time.Millisecond
	)
	rows := func(header, row string) func(int) string {
		return func(size int) string {
			var b strings.Builder
			b.WriteString(header)
			for b.Len() < size {
				b.WriteString(row)
			}
			return b.String()
		}
	}
	shapes := []struct {
		name string
		text func(int) string
	}{
		{"many rows under one header", rows("USER  PASSWORD\n", "carol  a1b2c3d4e5f6\n")},
		{"one long credential header cell", func(size int) string {
			return rows("NAME  "+strings.Repeat("a", size/2)+"_password\n", "a  b\n")(size)
		}},
		{"a header of many credential cells", func(size int) string {
			return rows(strings.Repeat("TOKEN  ", size/14)+"\n", "a  b\n")(size)
		}},
		{"a header of many cells and rows with a key cell", func(size int) string {
			return rows("KEY  VALUE"+strings.Repeat("  NOTE", size/12)+"\n", "password  a1b2c3d4e5f6\n")(size)
		}},
		{"header lines with no row", rows("", "USER  PASSWORD\nx\n")},
		{"divider lines", rows("USER  PASSWORD\n", "----  --------\n")},
		{"rows with a marker", rows("USER  PASSWORD\n", "carol  [REDACTED]\n")},
		{"second header lines", rows("USER  PASSWORD\n", "NAME  PASSWORD\n")},
		{"second header lines with a row", rows("NAME  STATUS\n", "USER  PASSWORD\ncarol  a1b2c3d4e5f6\n")},
		{"upper-case rows under one long header", func(size int) string {
			return rows(strings.Repeat("NAME ", size/20)+" "+strings.Repeat("STATUS ", size/28)+"\n", "A  B\n")(size)
		}},
		{"upper-case rows under one long second header line", func(size int) string {
			return rows("NAME  STATUS\n"+strings.Repeat("USER ", size/20)+" "+strings.Repeat("PASSWORD ", size/36)+"\n", "A  N/A\n")(size)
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
		}
	}
}

func TestTextListingCells(t *testing.T) {
	for _, tc := range []struct {
		line  string
		split textListingSplit
		want  []string
	}{
		{"USER   PASSWORD", textListingGaps, []string{"USER", "PASSWORD"}},
		{"  NAME\tAPI KEY\tAGE  ", textListingGaps, []string{"NAME", "API KEY", "AGE"}},
		{"USER\t\tPASSWORD", textListingGaps, []string{"USER", "PASSWORD"}},
		{"USER\t  PASSWORD\r", textListingGaps, []string{"USER", "PASSWORD"}},
		{"one word", textListingGaps, []string{"one word"}},
		{" login | passwd ", textListingBars, []string{"login", "passwd"}},
		{"| user  | password |", textListingBars, []string{"user", "password"}},
		{`| a \| b | c |`, textListingBars, []string{`a \| b`, "c"}},
		{"(1 row)", textListingBars, nil},
		{"user,password", textListingCommas, []string{"user", "password"}},
		{"a,,c\r", textListingCommas, []string{"a", "", "c"}},
		{"anything", textListingNoSplit, nil},
	} {
		var got []string
		for _, c := range textListingCells(tc.line, [2]int{0, len(tc.line)}, tc.split) {
			got = append(got, tc.line[c[0]:c[1]])
		}
		if strings.Join(got, "\x00") != strings.Join(tc.want, "\x00") || len(got) != len(tc.want) {
			t.Errorf("textListingCells(%q) = %q, want %q", tc.line, got, tc.want)
		}
	}
}

func TestTextListingHoldsMarker(t *testing.T) {
	for line, want := range map[string]bool{
		"carol   [REDACTED]":        true,
		"carol   [redacted]   5d":   true,
		"[Redacted]":                true,
		"carol   Bearer [REDACTED]": true,
		"a [b] [REDACTED]c":         true,
		"carol   [REDACTE":          false,
		"carol   [list]   [x]":      false,
		"carol   redacted":          false,
		"":                          false,
	} {
		if got := textListingHoldsMarker(line); got != want {
			t.Errorf("textListingHoldsMarker(%q) = %v, want %v", line, got, want)
		}
	}
}

func TestTextListingDividerLine(t *testing.T) {
	for line, want := range map[string]bool{
		"----   --------":      true,
		"-------+--------":     true,
		"+-------+----------+": true,
		"| --- | :---: |":      true,
		"=====  =====":         true,
		"- one item":           false,
		"a -- b":               false,
		"":                     false,
		"|":                    false,
		"-":                    false,
		"| - | - |":            false,
	} {
		if got := textListingDividerLine(line); got != want {
			t.Errorf("textListingDividerLine(%q) = %v, want %v", line, got, want)
		}
	}
}

func TestTextListingSplitOf(t *testing.T) {
	for line, want := range map[string]textListingSplit{
		"USER   PASSWORD":   textListingGaps,
		"USER\tPASSWORD":    textListingGaps,
		" login | passwd ":  textListingBars,
		"user,password":     textListingCommas,
		"one two three":     textListingNoSplit,
		"a, b   c":          textListingGaps,
		"  one, two":        textListingCommas,
		"USER   PASS | x,y": textListingBars,
	} {
		if got := textListingSplitOf(line); got != want {
			t.Errorf("textListingSplitOf(%q) = %v, want %v", line, got, want)
		}
	}
}
