package lib

import (
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"unicode"
)

// applyCasesPath is the table of replies incident_context._is_apply and
// IsIncidentApply are both tested on (test_incident_context.py reads it too).
var applyCasesPath = filepath.Join("..", "..", "agents", "platform", "plugins", "incident_context", "testdata", "apply_cases.json")

type applyCases struct {
	Reports map[string]string `json:"reports"`
	Cases   []struct {
		Text    string `json:"text"`
		Report  string `json:"report"`
		Hook    bool   `json:"hook"`
		Gateway *bool  `json:"gateway"`
	} `json:"cases"`
}

func readApplyCases(t *testing.T) applyCases {
	t.Helper()
	raw, err := os.ReadFile(applyCasesPath)
	if err != nil {
		t.Fatal(err)
	}
	var cases applyCases
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases.Cases) == 0 {
		t.Fatalf("%s: no cases; the reader is not reading it", applyCasesPath)
	}
	return cases
}

// Every case answers as the hook does, except where the table gives this
// gateway an answer of its own: an option led by its label.
func TestIsIncidentApply(t *testing.T) {
	t.Parallel()
	table := readApplyCases(t)
	for _, c := range table.Cases {
		report, ok := table.Reports[c.Report]
		if !ok {
			t.Fatalf("case %q names report %q, which the table does not hold", c.Text, c.Report)
		}
		want := c.Hook
		if c.Gateway != nil {
			want = *c.Gateway
		}
		if got := IsIncidentApply(c.Text, report); got != want {
			t.Errorf("IsIncidentApply(%q) on the %s report = %v, want %v (the hook answers %v)", c.Text, c.Report, got, want, c.Hook)
		}
	}
}

// MayBeIncidentApply holds for every reply IsIncidentApply takes as an apply
// under any of the table's reports, so a caller that asks it first never skips
// an apply. It is false for a reply no report takes.
func TestMayBeIncidentApplyHoldsForEveryApply(t *testing.T) {
	t.Parallel()
	table := readApplyCases(t)
	for _, c := range table.Cases {
		applies := false
		for _, report := range table.Reports {
			applies = applies || IsIncidentApply(c.Text, report)
		}
		if applies && !MayBeIncidentApply(c.Text) {
			t.Errorf("MayBeIncidentApply(%q) = false, but IsIncidentApply takes it as an apply under some report", c.Text)
		}
	}
	for _, text := range []string{"what does this mean?", "thanks", "why did it restart?"} {
		if MayBeIncidentApply(text) {
			t.Errorf("MayBeIncidentApply(%q) = true, want false", text)
		}
	}
}

// A question the report itself asks is still a question (the hook's
// test_a_question_is_not_an_apply_even_when_the_report_asks_it_too).
func TestIsIncidentApplyRefusesAQuestionTheReportAsks(t *testing.T) {
	t.Parallel()
	report := readApplyCases(t).Reports["options"] + "\nWill it restart the pods?\n"
	if IsIncidentApply("apply B: will it restart the pods?", report) {
		t.Error("a question the report asks was read as an apply")
	}
}

// The option that an apply names: its letter as a capital, "" for a bare
// apply, and none for a reply that is no apply or that names its option by
// text alone.
func TestIncidentApplyOption(t *testing.T) {
	t.Parallel()
	reports := readApplyCases(t).Reports
	for _, c := range []struct {
		text, report, letter string
		ok                   bool
	}{
		{"apply", "buttons", "", true},
		{"Apply.", "buttons", "", true},
		{"please apply", "buttons", "", true},
		{"apply please", "buttons", "", true},
		{"apply ty", "buttons", "", true},
		{"apply Option B", "buttons", "B", true},
		{"yes, apply Option B", "buttons", "B", true},
		{"ok apply b, thanks", "buttons", "B", true},
		{"apply option c thanks", "buttons", "C", true},
		{"~not that one~ apply Option B", "buttons", "B", true},
		// Text behind a letter: the letter names the option.
		{"apply Option B: Restore the secret", "buttons", "B", true},
		{"apply b: restore  the *secret*.", "buttons", "B", true},
		// Text behind a bare apply names the option, and no letter does.
		{"apply: Restore the secret", "buttons", "", false},
		// The letters that the pattern takes for a letter in any case.
		{"apply ı", "buttons", "I", true},
		{"apply İ", "buttons", "I", true},
		{"apply K", "buttons", "K", true},
		{"apply ſ", "buttons", "S", true},
		// An option led by its label.
		{"Restore the secret — apply Option B", "buttons", "B", true},
		{"Restore the secret — apply", "proposed_fix", "", true},
		// No apply.
		{"apply the change", "buttons", "", false},
		{"apply B: will it restart the pods?", "buttons", "", false},
		{"apply B: text that the report does not have", "buttons", "", false},
		{"what does Option B do?", "buttons", "", false},
	} {
		report, ok := reports[c.report]
		if !ok {
			t.Fatalf("case %q names report %q, which the table does not hold", c.text, c.report)
		}
		if letter, ok := IncidentApplyOption(c.text, report); letter != c.letter || ok != c.ok {
			t.Errorf("IncidentApplyOption(%q) on the %s report = %q, %v; want %q, %v", c.text, c.report, letter, ok, c.letter, c.ok)
		}
	}
}

// On each reply of the shared table, a reply that is no apply names no
// option, and a named letter is one capital A to Z.
func TestIncidentApplyOptionOnTheSharedTable(t *testing.T) {
	t.Parallel()
	table := readApplyCases(t)
	named := 0
	for _, c := range table.Cases {
		report := table.Reports[c.Report]
		letter, ok := IncidentApplyOption(c.Text, report)
		if !IsIncidentApply(c.Text, report) {
			if ok {
				t.Errorf("IncidentApplyOption(%q) on the %s report names an option, and the reply is no apply", c.Text, c.Report)
			}
			continue
		}
		if !ok {
			continue
		}
		named++
		if letter != "" && (len(letter) != 1 || letter[0] < 'A' || letter[0] > 'Z') {
			t.Errorf("IncidentApplyOption(%q) on the %s report = %q, want one capital letter", c.Text, c.Report, letter)
		}
	}
	if named == 0 {
		t.Fatal("no reply of the table names an option; the test read nothing")
	}
}

// pythonSpace is every character Python's `\s` matches in a str pattern,
// read from CPython 3.13 (Unicode 15.1) over the whole code space.
var pythonSpace = []rune{
	0x9, 0xa, 0xb, 0xc, 0xd, 0x1c, 0x1d, 0x1e, 0x1f, 0x20, 0x85, 0xa0, 0x1680,
	0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200a,
	0x2028, 0x2029, 0x202f, 0x205f, 0x3000,
}

// The space class the patterns use and the function the scanner and the
// option text use are each exactly Python's `\s`.
func TestPySpaceIsPythonsSpace(t *testing.T) {
	t.Parallel()
	want := map[rune]bool{}
	for _, r := range pythonSpace {
		want[r] = true
	}
	class := regexp.MustCompile(`^[` + pySpace + `]$`)
	for r := rune(0); r <= unicode.MaxRune; r++ {
		if r >= 0xd800 && r < 0xe000 {
			continue
		}
		if got := class.MatchString(string(r)); got != want[r] {
			t.Errorf("pySpace matches %U: %v, want %v", r, got, want[r])
		}
		if got := isPySpace(r); got != want[r] {
			t.Errorf("isPySpace(%U) = %v, want %v", r, got, want[r])
		}
	}
}

// Option text folds case as Python's casefold does, Cherokee included,
// which x/text's Fold alone swaps rather than folds.
func TestIncidentOptionTextFoldsAsCasefold(t *testing.T) {
	t.Parallel()
	for in, want := range map[string]string{
		"Restore THE Secret": "restore the secret",
		"Straße":             "strasse",
		"ꭰꮝꭶꮿ":               "ᎠᏍᎦᏯ",
		"ᎠᏍᎦᏯ":               "ᎠᏍᎦᏯ",
		"ᏸᏹᏽ":                "ᏰᏱᏵ",
		"ᏰᏱᏵ":                "ᏰᏱᏵ",
	} {
		if got := incidentOptionText(in); got != want {
			t.Errorf("incidentOptionText(%q) = %q, want %q", in, got, want)
		}
	}
}

// The struck-through rule is the one RE2 cannot express, so it is a scanner;
// these pin the boundaries the hook's lookarounds draw.
func TestStripStruck(t *testing.T) {
	t.Parallel()
	for in, want := range map[string]string{
		"~not that one~ apply":    " apply",
		"~apply~":                 "",
		"a~b~ apply":              "a~b~ apply", // opens after a word character
		"~ not struck~ apply":     "~ not struck~ apply",
		"~not struck ~ apply":     "~not struck ~ apply",
		"~a~b apply":              "~a~b apply", // closes before a word character
		"~~double~~ apply":        "~~double~~ apply",
		"~line\nbreak~ apply":     "~line\nbreak~ apply",
		"x ~one~ and ~two~ apply": "x  and  apply",
		"~unclosed apply":         "~unclosed apply",
		"~~x~ apply":              "~~x~ apply", // a tilde is never the first character inside
	} {
		if got := stripStruck(in); got != want {
			t.Errorf("stripStruck(%q) = %q, want %q", in, got, want)
		}
	}
}

// The port follows these lines of incident_context; a change to one of them
// turns this red, so the two copies move together.
func TestIncidentApplyMirrorsTheHook(t *testing.T) {
	t.Parallel()
	src, err := os.ReadFile(filepath.Join("..", "..", "agents", "platform", "plugins", "incident_context", "__init__.py"))
	if err != nil {
		t.Skipf("incident_context source not beside this module: %v", err)
	}
	text := string(src)
	for _, line := range []string{
		`_APPLY_STRUCK = re.compile(r"(?<![\w~])~(?=\S)[^~\n]+?(?<=\S)~(?![\w~])")`,
		`_APPLY_MARKUP = str.maketrans("", "", "*_~` + "`" + `'\"‘’“”")`,
		`    r"^(?:\s+|<@[UWB][A-Z0-9]+>|@\S+|&gt;|:[\w+-]+:|[^\w\s]|(?:yes|ok|okay|sure|please)\b)*",`,
		`    r"apply(?:\s+(?:option\s+)?[A-Z]\b)?"`,
		`    r"(?::(.*)|[,.!]*(?:\s*(?:please|thanks|thank\s+you|ty)[.!]*)?\s*)",`,
		`_APPLY_ESCAPES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))`,
		`_APPLY_TEXT_END = ".! "`,
		`_APPLY_RECOMMENDED_SUFFIX = " (recommended)"`,
		`_APPLY_QUESTION_END = "?"`,
		`APPLY_PATH = "/v1/incidents/apply"`,
	} {
		if !strings.Contains(text, line) {
			t.Errorf("incident_context no longer carries %s; update IsIncidentApply to match", line)
		}
	}
	msg, err := os.ReadFile(filepath.Join("..", "..", "agents", "platform", "scripts", "chat_message.py"))
	if err != nil {
		t.Skipf("chat_message source not beside this module: %v", err)
	}
	for _, line := range []string{
		`FIXED_OPTION_REPLY = re.compile(r"apply(?: Option [A-Z])?")`,
		`TRIAGE_OFFER = "{label} — {reply}"`,
	} {
		if !strings.Contains(string(msg), line) {
			t.Errorf("chat_message no longer carries %s; update triageButton to match", line)
		}
	}
	incident, err := os.ReadFile(filepath.Join("..", "..", "deploy", "docker", "patches", "slack_ux_incident.py"))
	if err != nil {
		t.Skipf("slack_ux_incident source not beside this module: %v", err)
	}
	for _, line := range []string{
		`TITLE = r"\(((?:[^()\n]|\([^()\n]*\))+)\)"`,
		`OPTION_LINE = re.compile(r"^\s*[-*]\s+[*_]*Option ([A-Z])\s*" + TITLE)`,
		`PROPOSED_FIX_LINE = re.compile(r"^\s*[-*]\s+[*_]*Proposed fix\s*" + TITLE)`,
		`RECOMMENDED_SUFFIX = " (recommended)"`,
		`HEADING = re.compile(r"^ {0,3}#{1,6} +(.+?)[ #]*$")`,
		`WHAT_TO_DO = re.compile(r"what to do", re.IGNORECASE)`,
		`            choices.append((SINGLE_LABEL.format(title=title), SINGLE_REPLY, True))`,
		`label = _presenter._clip(label, _presenter.BUTTON_TEXT_MAX - len(RECOMMENDED_SUFFIX)) + RECOMMENDED_SUFFIX`,
	} {
		if !strings.Contains(string(incident), line) {
			t.Errorf("slack_ux_incident no longer carries %s; update triageTitles, triageOptionLine, triageProposedFixLine, triageTitleText or buttonClipMin to match", line)
		}
	}
	presenter, err := os.ReadFile(filepath.Join("..", "..", "agents", "platform", "scripts", "slack_presenter.py"))
	if err != nil {
		t.Skipf("slack_presenter source not beside this module: %v", err)
	}
	for _, line := range []string{
		"FENCE = re.compile(r\"^ {0,3}(`{3,}|~{3,})\")",
		`BUTTON_TEXT_MAX = 75`,
		`ELLIPSIS = "…"`,
		`CLIP_MIN_SHARE = 2`,
		`    if len(cut) * CLIP_MIN_SHARE < len(hard):`,
	} {
		if !strings.Contains(string(presenter), line) {
			t.Errorf("slack_presenter no longer carries %s; update nextFence or buttonClipMin to match", line)
		}
	}
}
