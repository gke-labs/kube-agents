package chatanswer

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// sharedChatCasesDir is the shared chat cases of the tree. Some hold a
// triage report of the Python parser's tests, with the card that the Python
// side gives it.
const sharedChatCasesDir = "../../../tests/conformance/chat"

// sharedTriageCase is one shared case, as far as the triage form reads it: a
// case whose input is a report.
type sharedTriageCase struct {
	Name  string `json:"name"`
	Input struct {
		Report *string `json:"report"`
	} `json:"input"`
	Expected []struct {
		Chat json.RawMessage `json:"chat"`
	} `json:"expected"`
}

// sharedTriageCases is each shared case whose input is a triage report.
func sharedTriageCases(t *testing.T) []sharedTriageCase {
	t.Helper()
	paths, err := filepath.Glob(filepath.Join(sharedChatCasesDir, "*.json"))
	if err != nil || len(paths) == 0 {
		t.Fatalf("no shared chat case in %s: %v", sharedChatCasesDir, err)
	}
	var out []sharedTriageCase
	for _, path := range paths {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var c sharedTriageCase
		if err := json.Unmarshal(raw, &c); err != nil {
			t.Fatalf("%s: %v", path, err)
		}
		if c.Input.Report != nil {
			out = append(out, c)
		}
	}
	return out
}

func encoded(t *testing.T, m chatmsg.Message) string {
	t.Helper()
	raw, err := chatmsg.Encode(m)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// The Go side gives each shared triage report the card that the Python side
// gives it, less the link buttons, which the card of an alert run does not
// have. A case set with no report, or a report with no card, would pass an
// empty loop, so the test counts what it compared.
func TestFromTriageGivesTheCardOfEachSharedReport(t *testing.T) {
	t.Parallel()
	cases := sharedTriageCases(t)
	if len(cases) < 2 {
		t.Fatalf("%d shared cases hold a triage report, want the lettered options and the single fix at least", len(cases))
	}
	for _, c := range cases {
		if len(c.Expected) != 1 {
			t.Fatalf("%s: %d expected messages, want 1", c.Name, len(c.Expected))
		}
		want, err := chatmsg.Parse(c.Expected[0].Chat)
		if err != nil {
			t.Fatalf("%s: %v", c.Name, err)
		}
		want.Links = nil
		// The Python side reads the case's report without the white space
		// at its ends (test_chat_conformance.py).
		report := pyStrip(*c.Input.Report)
		got, text, ok := FromTriage(report)
		if !ok {
			t.Errorf("%s: no card, want %s", c.Name, encoded(t, want))
			continue
		}
		if g, w := encoded(t, got), encoded(t, want); g != w {
			t.Errorf("%s: the card differs\n got %s\nwant %s", c.Name, g, w)
		}
		if !strings.HasSuffix(text, "\n\n"+report) || !strings.HasPrefix(text, want.Headline+"\n") {
			t.Errorf("%s: the text fallback %q does not open with the headline and end with the report", c.Name, text)
		}
		for _, choice := range want.Choices {
			if line := choice.Text + " — " + choice.Reply; !strings.Contains(text, "\n"+line+"\n") {
				t.Errorf("%s: the text fallback %q has no line %q", c.Name, text, line)
			}
		}
	}
}

// The parts of the reports below. triageHeadlineOfTests is the headline that
// triageWrong gives.
const (
	triageWrong           = "## What's wrong\n\nThe checkout service is down. Nothing else changed.\n\n"
	triageHeadlineOfTests = "The checkout service is down."
	triageOptionA         = "- **Option A (Roll back):** Revert the Deployment.\n"
	triageOptionB         = "- **Option B (Restore the secret):** Recreate it.\n"
	triageRecommendsB     = "- ✅ **Recommended: Option B** — it fixes the cause.\n"
	triageFix             = "- **Proposed fix (Lower the max):** Set max nodes to 4.\n"
)

// triageReport is a report with todo as its "What to do" part.
func triageReport(todo string) string { return triageWrong + "## What to do\n\n" + todo }

var (
	triageChoiceA      = chatmsg.Choice{Text: "Roll back", Reply: "apply Option A"}
	triageChoiceB      = chatmsg.Choice{Text: "Restore the secret", Reply: "apply Option B"}
	triageChoiceBFirst = chatmsg.Choice{Text: "Restore the secret", Reply: "apply Option B", Primary: true}
	triageChoiceFix    = chatmsg.Choice{Text: "Lower the max", Reply: "apply", Primary: true}
)

// lettered is n option bullets, A onwards.
func lettered(n int) string {
	var b strings.Builder
	for i := 0; i < n; i++ {
		b.WriteString("- **Option " + string(rune('A'+i)) + " (Title " + string(rune('a'+i)) + "):** Do it.\n")
	}
	return b.String()
}

// Each class of report that the parser acts on, with the choices of its card,
// or no card. A report with no card posts as text, so a wrong "no card" hides
// the buttons and a wrong card shows a button that the report does not offer.
func TestFromTriageReadsEachClassOfReport(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name    string
		report  string
		card    bool
		choices []chatmsg.Choice
		title   string
	}{
		// The form of the built-in alerts.
		{"lettered options, one recommended", triageReport(triageOptionA + triageOptionB + triageRecommendsB), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"lettered options, none recommended", triageReport(triageOptionA + triageOptionB), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"one proposed fix", triageReport(triageFix), true, []chatmsg.Choice{triageChoiceFix}, triageFoldTitleSingle},
		{"an option bullet two times is one button", triageReport(triageOptionA + triageOptionB + triageOptionA), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a title with markup is plain text", triageReport("- **Option A (**Roll** `back`):** Revert.\n" + triageOptionB), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a title with nested parentheses", triageReport("- **Option A (Scale to 4 (from 2)):** Scale.\n" + triageOptionB), true,
			[]chatmsg.Choice{{Text: "Scale to 4 (from 2)", Reply: "apply Option A"}, triageChoiceB}, triageFoldTitleOptions},
		{"a title's own recommended suffix goes", triageReport("- **Option A (Roll back (recommended)):** Revert.\n" + triageOptionB), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},

		{"the recommended title's own suffix goes too", triageReport(triageOptionA + "- **Option B (Restore the secret (recommended)):** Recreate it.\n" + triageRecommendsB), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},

		// The recommendation line.
		// The third bound: the recommendation and the "To authorize" clause
		// are those of the "What to do" part. Text behind the next heading
		// chooses no primary choice and takes no choice away.
		{"a recommendation behind the next heading", triageReport(triageOptionA + triageOptionB + "\n## Alert text\n\nRecommended: Option B\n"), false, nil, ""},
		{"a recommendation behind the next heading, beside the part's own", triageReport(triageOptionA + triageOptionB + triageRecommendsB + "\n## Alert text\n\nRecommended: Option A\n"), false, nil, ""},
		{"a recommendation that wraps over the next heading", triageReport(triageOptionA + triageOptionB + "- ✅ **Recommended:**\n\n## Notes\n\n**Option B**\n"), false, nil, ""},
		{"a recommendation in a fenced block behind the next heading", triageReport(triageOptionA + triageOptionB + triageRecommendsB + "\n## Alert text\n\n```\nRecommended: Option A\n```\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"an \"opened automatically\" clause behind the next heading", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"\n## Alert text\n\nTo authorize: it is being opened automatically.\n"), false, nil, ""},
		{"an \"opened automatically\" clause behind the next heading, beside the part's own", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: it is being opened automatically.\n\n## Alert text\n\nTo authorize: it is being opened automatically.\n"), false, nil, ""},
		{"a clause of the part that says it behind the next heading", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait,\n## Notes\nit is being opened automatically.\n"), false, nil, ""},
		{"an \"opened automatically\" clause in a fenced block behind the next heading", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"\n## Alert text\n\n```\nTo authorize: it is being opened automatically.\n```\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"a \"To authorize\" line with other words behind the next heading", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"\n## Notes\n\nTo authorize: reply 'apply'.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"the letter on the next line", triageReport(triageOptionA + triageOptionB + "- ✅ **Recommended:**\n**Option B**\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"emphasis marks between the word and its colon", triageReport(triageOptionA + triageOptionB + "- **Recommended**: Option B\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"\"Not Recommended\" recommends nothing", triageReport(triageOptionA + triageOptionB + "Not Recommended: Option B\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a letter inside a longer word recommends nothing", triageReport(triageOptionA + triageOptionB + "Recommended: Option Bx\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a letter with an accented letter behind it recommends nothing", triageReport(triageOptionA + triageOptionB + "Recommended: Option Bé\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a lower-case letter recommends nothing, and the next line can", triageReport(triageOptionA + triageOptionB + "Recommended: Option b\n" + triageRecommendsB), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"a recommendation in a fenced block recommends nothing", triageReport(triageOptionA + triageOptionB + "```\nRecommended: Option B\n```\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},

		// The first bound: an option is a bullet of the "What to do" part.
		{"an option bullet behind the next heading", triageReport(triageOptionA + triageOptionB + "\n## Notes\n\n" + triageOptionA), false, nil, ""},
		{"a new option bullet behind the next heading", triageReport(triageOptionA + triageOptionB + "\n## Notes\n\n- **Option C (Drain):** Drain.\n"), false, nil, ""},
		{"the one proposed fix behind the next heading", triageReport("See below.\n\n## Notes\n\n" + triageFix), false, nil, ""},
		{"an option bullet in a fenced block behind the next heading", triageReport(triageOptionA + triageOptionB + "\n## Notes\n\n```\n" + triageOptionA + "```\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a heading in a fenced block ends no part", triageReport(triageOptionA + "```\n## Notes\n```\n" + triageOptionB), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},

		// The second bound: the cap.
		{"five options", triageReport(lettered(triageOptionsMax)), true, []chatmsg.Choice{
			{Text: "Title a", Reply: "apply Option A"}, {Text: "Title b", Reply: "apply Option B"}, {Text: "Title c", Reply: "apply Option C"},
			{Text: "Title d", Reply: "apply Option D"}, {Text: "Title e", Reply: "apply Option E"}}, triageFoldTitleOptions},
		{"six options", triageReport(lettered(triageOptionsMax + 1)), false, nil, ""},

		// A report that a row of buttons would misstate.
		{"no \"What to do\" part", triageWrong + "## Notes\n\n" + triageOptionA, false, nil, ""},
		{"two \"What to do\" parts", triageReport(triageOptionA) + "\n## What to do next\n\n" + triageOptionB, false, nil, ""},
		{"no option", triageReport("Wait for the next sync.\n"), false, nil, ""},
		{"an option that no bullet has", triageReport(triageOptionA + triageOptionB + "Option C is possible too.\n"), false, nil, ""},
		{"an option bullet with no title", triageReport(triageOptionA + "- **Option B:** Recreate it.\n"), false, nil, ""},
		{"an option that only a fenced block has", triageReport(triageOptionA + triageOptionB + "```\n- **Option C (Drain):** Drain.\n```\n"), false, nil, ""},
		{"an option that only a later heading names", triageReport(triageOptionA+triageOptionB) + "\n## Why not Option C\n\nIt is slow.\n", false, nil, ""},
		{"an option that a fenced block quotes is a button once", triageReport(triageOptionA + triageOptionB + "```\n" + triageOptionB + "```\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a word that ends in \"Option\" names none", triageReport(triageOptionA + triageOptionB + "The preOption C is no word.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"an accented letter in front of \"Option\" names none", triageReport(triageOptionA + triageOptionB + "éOption C is no word.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a lower-case letter names no option", triageReport(triageOptionA + triageOptionB + "See Option c for more.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"a letter in front of more letters names no option", triageReport(triageOptionA + triageOptionB + "Option Cx is no option.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"\"unproposed fix\" names no second fix", triageReport(triageFix + "An unproposed fix exists.\n"), true,
			[]chatmsg.Choice{triageChoiceFix}, triageFoldTitleSingle},
		{"a proposed fix with a dotless i is a proposed fix, as on the Python side", triageReport(triageOptionA + triageOptionB + "The proposed fıx above is safe.\n"), false, nil, ""},
		{"lettered options beside a proposed fix", triageReport(triageOptionA + triageOptionB + triageFix), false, nil, ""},
		{"lettered options and a proposed fix in words", triageReport(triageOptionA + triageOptionB + "The PROPOSED FIX above is safe.\n"), false, nil, ""},
		{"two proposed fixes", triageReport(triageFix + "- **Proposed fix (Raise the quota):** Ask for more.\n"), false, nil, ""},
		{"a proposed fix and a second one in words", triageReport(triageFix + "Another proposed fix is to wait.\n"), false, nil, ""},
		{"\"proposed fixes\" names no second fix", triageReport(triageFix + "Other proposed fixes do not exist.\n"), true,
			[]chatmsg.Choice{triageChoiceFix}, triageFoldTitleSingle},

		// The headline.
		{"no \"What's wrong\" part", "## What to do\n\n" + triageOptionA + triageOptionB, false, nil, ""},
		{"a \"What's wrong\" part that opens on a fenced block", "## What's wrong\n\n```\nlog\n```\n\n## What to do\n\n" + triageOptionA + triageOptionB, false, nil, ""},
		{"a dotless i reads as an i, as on the Python side", "## What ıs wrong\n\nThe checkout service is down.\n\n## What to do\n\n" + triageOptionA + triageOptionB +
			triageRecommendsB + "To authorıze: it ıs beıng opened automatıcally.\n", true,
			[]chatmsg.Choice{triageChoiceA}, triageFoldTitleOptions},
		{"a dotted capital I reads as an i, as on the Python side", "## WHAT İS WRONG\n\nThe checkout service is down.\n\n## What to do\n\n" + triageOptionA + triageOptionB, true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},
		{"\"What is wrong\" is the same part", "## What is wrong\n\nThe checkout service is down.\n\n## What to do\n\n" + triageOptionA + triageOptionB, true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceB}, triageFoldTitleOptions},

		// A pull request that is opened with no reply: no button for the
		// recommended fix.
		{"the recommended fix is opened automatically", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"- **To authorize:** nothing is needed: a Pull Request is being opened automatically.\n"), true,
			[]chatmsg.Choice{triageChoiceA}, triageFoldTitleOptions},
		{"the marker words wrap onto the next line", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"__To authorize__: the pull request\n  **is being opened automatically**\n"), true,
			[]chatmsg.Choice{triageChoiceA}, triageFoldTitleOptions},
		{"the marker words wrap inside themselves", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: it is\nbeing opened automatically.\n"), true,
			[]chatmsg.Choice{triageChoiceA}, triageFoldTitleOptions},
		{"the one fix is opened automatically", triageReport(triageFix + "- **To authorize:** it is being opened automatically.\n"), true,
			nil, triageFoldTitleSingle},
		{"a list line ends the clause", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait.\n- It is being opened automatically\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"a blank line ends the clause", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait.\n\nIt is being opened automatically\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		// Five blanks in front: a break for the clause, and none for the fold.
		{"a thematic break of underscores ends the clause", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait.\n     _ _ _\nIt is being opened automatically\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		// Five blanks in front: a "#" line for the clause, and no heading.
		{"an indented \"#\" line ends the clause", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait.\n     # It is being opened automatically\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"an indented list mark and a blank end the clause", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait.\n  - It is being opened automatically\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"a line that opens with a mark and no blank ends the clause", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait.\n*It* is being opened automatically\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"an indented line of plus signs continues the clause", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: wait.\n  +++\nIt is being opened automatically\n"), true,
			[]chatmsg.Choice{triageChoiceA}, triageFoldTitleOptions},
		{"the marker words inside a longer word", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"To authorize: it is being opened automaticallyx.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"a clause with another label", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"Note: it is being opened automatically.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},
		{"a pull request that a reply opens", triageReport(triageOptionA + triageOptionB + triageRecommendsB +
			"- **To authorize:** reply **'apply'** and a Pull Request is being opened for review.\n"), true,
			[]chatmsg.Choice{triageChoiceA, triageChoiceBFirst}, triageFoldTitleOptions},

		// A label that can be no button.
		{"a title that the gateway reads as a command", triageReport("- **Option A (stop):** Stop.\n" + triageOptionB), false, nil, ""},
		{"a title that reads as the answer of a confirm card", triageReport("- **Option A (cancel proposal 1):** Cancel.\n" + triageOptionB), false, nil, ""},
	}
	for _, c := range cases {
		got, text, ok := FromTriage(c.report)
		if ok != c.card {
			t.Errorf("%s: a card is %v, want %v", c.name, ok, c.card)
			continue
		}
		if !ok {
			if text != "" || got.Schema != "" {
				t.Errorf("%s: no card, but a message %+v and a text %q", c.name, got, text)
			}
			continue
		}
		want := chatmsg.Message{Schema: chatmsg.Schema, Headline: triageHeadlineOfTests,
			Fold: &chatmsg.Fold{Title: c.title, Text: c.report}, Choices: c.choices}
		if g, w := encoded(t, got), encoded(t, want); g != w {
			t.Errorf("%s: the card differs\n got %s\nwant %s", c.name, g, w)
		}
	}
}

// The text fallback is the headline, each option with the reply that asks
// for it, then the whole report: what a place with no button shows.
func TestFromTriageTextListsEachOptionWithItsReply(t *testing.T) {
	t.Parallel()
	report := triageReport(triageOptionA + triageOptionB + triageRecommendsB)
	_, text, ok := FromTriage(report)
	want := triageHeadlineOfTests + "\nRoll back — apply Option A\nRestore the secret — apply Option B\n\n" + report
	if !ok || text != want {
		t.Errorf("text = %q (card %v), want %q", text, ok, want)
	}
}

// The fold ends in front of the first thematic break, and the text fallback
// keeps the whole report. A break that cuts an option off the fold gives no
// card: the buttons would offer what the fold does not show.
func TestFromTriageFoldsTheReportUpToItsFirstBreak(t *testing.T) {
	t.Parallel()
	shown := triageReport(triageOptionA + triageOptionB + triageRecommendsB)
	for _, footer := range []string{"\n---\n\nSent by the watcher.", "\n * * *\nSent by the watcher.", "\n___\n"} {
		report := shown + footer
		got, text, ok := FromTriage(report)
		if !ok || got.Fold == nil || got.Fold.Text != pyStrip(shown) || !strings.HasSuffix(text, "\n\n"+report) {
			t.Errorf("footer %q: card %v, fold %+v, text %q; want the fold to end in front of the break and the text to hold the report", footer, ok, got.Fold, text)
		}
	}
	for name, report := range map[string]string{
		"a break in front of an option":          triageReport(triageOptionA + "\n---\n\n" + triageOptionB),
		"a break in front of the options":        triageWrong + "---\n\n## What to do\n\n" + triageOptionA + triageOptionB,
		"a break in front of the recommendation": triageReport(triageOptionA + triageOptionB + "\n---\n\n" + triageRecommendsB),
	} {
		if _, _, ok := FromTriage(report); ok {
			t.Errorf("%s: a card, want none", name)
		}
	}
	// A break inside a fence of the Slack plugin's kind is no break, and
	// neither is a line with too few marks or with a mark of another kind.
	for name, report := range map[string]string{
		"a break in a fenced block": shown + "\n```\n---\n```\n",
		// The Slack plugin opens a fence behind any indent; the parser's
		// fence rule would read this one as no fence, and its break as one.
		"a break in a fenced block behind four blanks, in front of the options": triageWrong + "## Why\n\n    ```\n---\n    ```\n\n## What to do\n\n" +
			triageOptionA + triageOptionB + triageRecommendsB,
		// The Slack plugin opens a fence on a line that starts with the
		// backticks of a code span.
		"a break behind a line that starts with a code span": shown + "\n```kubectl get pods``` printed:\n---\n```\n",
		"two marks":            shown + "\n--\n",
		"marks of two kinds":   shown + "\n-*-\n",
		"four blanks in front": shown + "\n    ---\n",
	} {
		if got, _, ok := FromTriage(report); !ok || got.Fold.Text != report {
			t.Errorf("%s: card %v with the fold %+v, want the whole report under the fold", name, ok, got.Fold)
		}
	}
}

// sharedPlainTriageCase is the shared case that holds the plain report of the
// Python parser's tests (REPORT of test_slack_ux_incident.py).
const sharedPlainTriageCase = "incident-lettered-options"

// sharedPlainTriageReport is that report, so the tests below read the same
// report texts as the Python tests of the same rule.
func sharedPlainTriageReport(t *testing.T) string {
	t.Helper()
	for _, c := range sharedTriageCases(t) {
		if c.Name == sharedPlainTriageCase {
			return *c.Input.Report
		}
	}
	t.Fatalf("no shared case %s", sharedPlainTriageCase)
	return ""
}

// A marker behind four or more spaces, or behind a tab or another blank that
// is no space, is a fence line for blockKitFence and none for fenceLine. A
// report with such a line from the option part on gives no card. Each report
// is the plain report of the shared case with one such block.
func TestFromTriageGivesNoCardForAnIndentedFenceLineInTheOptionPart(t *testing.T) {
	t.Parallel()
	plain := sharedPlainTriageReport(t)
	if _, _, ok := FromTriage(plain); !ok {
		t.Fatal("the plain report gives no card")
	}
	for _, lead := range []string{"    ", "\t", "     ", "\u00a0"} {
		block := lead + "```\n" + lead + "kubectl -n payments get pods\n" + lead + "```\n"
		for place, report := range map[string]string{
			"first in the part":             strings.Replace(plain, "## What to do\n\n", "## What to do\n\n"+block, 1),
			"behind a line of the part":     strings.Replace(plain, "## What to do\n\n", "## What to do\n\nThe options:\n"+block, 1),
			"behind the last option":        strings.Replace(plain, "- ✅ **Recommended", block+"- ✅ **Recommended", 1),
			"first in a later part":         plain + "\n## Notes\n\n" + block,
			"one line with no closing line": plain + "\n" + lead + "~~~\n",
		} {
			if report == plain {
				t.Fatalf("lead %q, %s: the report is the plain report", lead, place)
			}
			if _, _, ok := FromTriage(report); ok {
				t.Errorf("lead %q, %s: a card, want none", lead, place)
			}
		}
	}
}

// A report gives a card only when the lines outside a fenced block by
// nextFence and the lines outside one by nextBlockKitFence give the same
// result. The first check fails when the second reading refuses a report that
// both rules read alike. Each report of the loop has a line that is code for
// one rule and prose for the other: the one with only a links line fails when
// the links of the two readings are not compared, the one with only a
// recommendation line fails when their choices are not, the one whose link
// has parentheses in its address fails when triageLink does not read such an
// address, and the one with a code-span line in front of the first heading
// fails when the second reading starts at the first heading. The report
// behind the loop keeps its card: its link mark is behind a word, so the line
// is no links line (linksLine).
func TestFromTriageGivesNoCardWhenTheTwoFenceRulesGiveTwoResults(t *testing.T) {
	t.Parallel()
	plain := sharedPlainTriageReport(t)
	alike := strings.Replace(plain, "- ✅ **Recommended", "```\nkubectl -n payments get pods\n```\n- ✅ **Recommended", 1)
	if _, _, ok := FromTriage(alike); !ok || alike == plain {
		t.Fatal("a report with a block that both rules read alike gives no card")
	}
	options := triageReport(triageOptionA + triageOptionB + triageRecommendsB)
	if _, _, ok := FromTriage(options); !ok {
		t.Fatal("the report with two options gives no card")
	}
	span := "```kubectl get pods``` shows it.\n"
	link := "🔗 [Runbook](https://example.com/runbook)\n"
	for name, report := range map[string]string{
		"only a links line behind a code-span line":          plain + "\n" + span + link + "```\n",
		"only a link with parentheses in its address":        plain + "\n" + span + "🔗 [Logs](https://example.com/logs_(prod))\n" + "```\n",
		"only a recommendation line behind a code-span line": triageReport(triageOptionA + triageOptionB + span + triageRecommendsB),
		"a line that starts with the opener inside a block":  strings.Replace(plain, "- ✅ **Recommended", "```\nkubectl get pods\n```text\nmore output\n```\n"+link+"```\n- ✅ **Recommended", 1),
		"a code-span line in front of the first heading":     "```x``` intro\n" + plain,
	} {
		if report == plain {
			t.Fatalf("%s: the report is the plain report", name)
		}
		if _, _, ok := FromTriage(report); ok {
			t.Errorf("%s: a card, want none", name)
		}
	}
	inProse := plain + "\n" + span + "See the " + link + "```\n"
	if _, _, ok := FromTriage(inProse); !ok {
		t.Error("a link mark behind a word, behind a code-span line: no card, want the card")
	}
	// A report with a code-span line in its first part gives no card. With a
	// second such line in "Why" its two readings give the same result, and it
	// has its card, with the sentence of the first line as its headline.
	first := strings.Replace(plain, "## What's wrong\n", "## What's wrong\n```payments-api``` is crashlooping on OOM.\n\n", 1)
	if _, _, ok := FromTriage(first); ok || first == plain {
		t.Error("a code-span line in the first part: a card, want none")
	}
	second := strings.Replace(first, "## Why\n", "## Why\n```kubectl logs``` shows the exit.\n", 1)
	if got, _, ok := FromTriage(second); !ok || second == first || got.Headline != "payments-api is crashlooping on OOM." {
		t.Errorf("a second code-span line in \"Why\": ok %v, headline %q, want the card of the first line's sentence", ok, got.Headline)
	}
}

// The choices are read from the "What to do" heading on. A marker behind at
// most three spaces is a fence by both rules. The report with a block behind
// four spaces is that of the shared case incident-indented-block.
func TestFromTriageReadsTheChoicesFromTheOptionPartOn(t *testing.T) {
	t.Parallel()
	plain := sharedPlainTriageReport(t)
	want, _, ok := FromTriage(plain)
	if !ok {
		t.Fatal("the plain report gives no card")
	}
	block := func(lead string) string {
		return lead + "```\n" + lead + "- **Option A (<Action Title>):** <what it does>\n" + lead + "```\n"
	}
	for name, report := range map[string]string{
		"a block behind four spaces":  strings.Replace(plain, "## Why\n\n", "## Why\n\n"+block("    "), 1),
		"a block behind a tab":        strings.Replace(plain, "## What to do", block("\t")+"\n## What to do", 1),
		"a block behind three spaces": strings.Replace(plain, "## What to do\n\n", "## What to do\n\n"+block("   "), 1),
	} {
		if report == plain {
			t.Fatalf("%s: the report is the plain report", name)
		}
		got, _, ok := FromTriage(report)
		if !ok {
			t.Errorf("%s: no card, want the choices of the plain report", name)
			continue
		}
		if !reflect.DeepEqual(got.Choices, want.Choices) {
			t.Errorf("%s: the choices are %+v, want %+v", name, got.Choices, want.Choices)
		}
	}
}

// The prose of a section is its body without the fenced lines, each line as
// the pass over the whole report read it.
func TestTriageSectionsGiveTheProseOfEachPart(t *testing.T) {
	t.Parallel()
	report := "## One\n\n  first\n```\ninside\n    ```\n```\nlast  \n\n## Two\n\n## Three\n    ```\nkept\n"
	want := []triageSection{
		// The body has no blank line at its ends, no lead of its first line
		// and no tail of its last. The prose is the same lines without the
		// fence and what it holds; an indented marker inside a fence is none
		// of them. The rows are each line of the body, with whether it is
		// prose.
		{heading: "One", body: "first\n```\ninside\n    ```\n```\nlast", prose: []string{"first", "last"},
			rows: []triageRow{{"first", true}, {"```", false}, {"inside", false}, {"    ```", false}, {"```", false}, {"last", true}}},
		// A part with no line has one empty line of prose and no row.
		{heading: "Two", prose: []string{""}},
		// A marker behind four spaces opens no fence: the two lines are
		// prose, and the part is marked.
		{heading: "Three", body: "```\nkept", prose: []string{"```", "kept"}, indented: true,
			rows: []triageRow{{"```", true}, {"kept", true}}},
	}
	if got := triageSections(report); !reflect.DeepEqual(got, want) {
		t.Errorf("triageSections = %+v, want %+v", got, want)
	}
}

// The fold holds a report of at most chatFoldTextMax characters. A longer
// report gives no card and posts as text.
func TestFromTriageGivesNoCardPastTheFoldCap(t *testing.T) {
	t.Parallel()
	head, tail := triageWrong+"## Why\n\n", "\n\n## What to do\n\n"+triageOptionA+triageOptionB
	atCap := head + strings.Repeat("x", chatFoldTextMax-len(head)-len(tail)) + tail
	if got, _, ok := FromTriage(atCap); !ok || got.Fold.Text != atCap {
		t.Errorf("a report of %d characters: card %v, want a card with the report under its fold", runeLen(atCap), ok)
	}
	if _, _, ok := FromTriage(head + "x" + atCap[len(head):]); ok {
		t.Errorf("a report of %d characters gives a card, want none", runeLen(atCap)+1)
	}
}

// A label is the option's title on one line, clipped to a button's width; the
// recommended one is clipped shorter, as the Python side clips it in front of
// its suffix. A reply never holds a word of the title.
func TestFromTriageClipsALongTitle(t *testing.T) {
	t.Parallel()
	long := strings.Repeat("word ", 30)
	report := triageReport("- **Option A (" + long + "):** Do.\n- **Option B (" + long + "):** Do.\n" + triageRecommendsB)
	got, _, ok := FromTriage(report)
	if !ok || len(got.Choices) != 2 {
		t.Fatalf("card %v with %d choices, want 2", ok, len(got.Choices))
	}
	for i, limit := range []int{buttonTextMax, buttonTextMax - runeLen(triageRecommendedSuffix)} {
		choice := got.Choices[i]
		if n := runeLen(choice.Text); n > limit || !strings.HasSuffix(choice.Text, chatEllipsis) || !strings.HasPrefix(long, strings.TrimSuffix(choice.Text, chatEllipsis)) {
			t.Errorf("choice %d: the label %q has %d characters, want a clip of the title of at most %d", i, choice.Text, n, limit)
		}
		if choice.Reply != "apply Option "+string(rune('A'+i)) {
			t.Errorf("choice %d: the reply is %q, want the option's letter alone", i, choice.Reply)
		}
	}
}

// A button's text holds no Unicode format character, and the text fallback
// names each option by its button's text.
func TestFromTriageNamesAnOptionByItsButtonText(t *testing.T) {
	t.Parallel()
	report := triageReport("- **Option A (Roll \u200b back\u202e):** Revert the Deployment.\n" + triageOptionB)
	got, text, ok := FromTriage(report)
	if !ok || len(got.Choices) != 2 {
		t.Fatalf("card %v with %d choices, want 2", ok, len(got.Choices))
	}
	if got.Choices[0] != triageChoiceA {
		t.Errorf("the first choice has the text %+q and the reply %+q, want %+v", got.Choices[0].Text, got.Choices[0].Reply, triageChoiceA)
	}
	head, _, _ := strings.Cut(text, "\n\n")
	if want := triageHeadlineOfTests + "\n" + triageChoiceA.Text + triageOfferJoin + triageChoiceA.Reply + "\n" +
		triageChoiceB.Text + triageOfferJoin + triageChoiceB.Reply; head != want {
		t.Errorf("the head of the text fallback is %+q, want %+q", head, want)
	}
}

// The headline line of the text fallback is on one line and holds no Unicode
// format character; the option lines follow it. A headline that is empty
// then gives no line. The limit of the headline counts the characters that
// the line keeps.
func TestFromTriageTextHeadlineHasNoFormatCharacter(t *testing.T) {
	t.Parallel()
	report := strings.Replace(triageReport(triageOptionA+triageOptionB), triageHeadlineOfTests, "The checkout \u200b service is \u202edown.", 1)
	_, text, ok := FromTriage(report)
	if !ok {
		t.Fatal("the report gives no card")
	}
	head, _, _ := strings.Cut(text, "\n\n")
	if want := triageHeadlineOfTests + "\n" + triageChoiceA.Text + triageOfferJoin + triageChoiceA.Reply + "\n" +
		triageChoiceB.Text + triageOfferJoin + triageChoiceB.Reply; head != want {
		t.Errorf("the head of the text fallback is %+q, want %+q", head, want)
	}
	parsed := triage{headline: "\u202e", choices: []triageChoice{{label: triageChoiceA.Text, reply: triageChoiceA.Reply}}}
	if got, want := triageText(parsed, report), triageChoiceA.Text+triageOfferJoin+triageChoiceA.Reply+"\n\n"+report; got != want {
		t.Errorf("the text fallback with no headline line is %+q, want %+q", got, want)
	}
	parsed.headline = strings.Repeat("\u200b", chatHeadlineMax) + "Checkout is down."
	if got, want := triageText(parsed, report), "Checkout is down.\n"+triageChoiceA.Text+triageOfferJoin+triageChoiceA.Reply+"\n\n"+report; got != want {
		t.Errorf("the text fallback of a long headline is %+q, want %+q", got, want)
	}
}

// The search for the "To authorize" clause reads the report once: a report of
// many label lines, or of many marker words outside a clause, costs time in
// proportion to its length. The test has no time limit of its own; the limit
// of the test run is the backstop for a search that reads the rest of the
// report from each line.
func TestOpensPullRequestStaysLinear(t *testing.T) {
	t.Parallel()
	const lines = 200000
	for _, text := range []string{
		strings.Repeat("To authorize: wait for the sync\n", lines),
		// Marker words exist, so the search runs; each label's clause reaches
		// the end of the text, and no marker is inside one.
		"it is being opened automatically\n\n" + strings.Repeat("To authorize: wait for the sync\n", lines),
		// Each label's clause ends at the one blank line, in front of the
		// marker words.
		strings.Repeat("To authorize: wait for the sync\n", lines) + "\nit is being opened automatically",
		strings.Repeat("To authorize: wait\n\nit is being opened automatically\n\n", lines/4),
		strings.Repeat("- To authorize: x\n", lines) + "- it is being opened automatically",
		strings.Repeat("is being opened automatically ", lines/2),
	} {
		if opensPullRequest(text) {
			t.Errorf("a clause of %q... says that the pull request is opened automatically, want none", text[:40])
		}
	}
	if text := strings.Repeat("To authorize: wait\n", lines) + "for it: it is being opened automatically"; !opensPullRequest(text) {
		t.Error("the last clause says that the pull request is opened automatically, and the search did not find it")
	}
}
