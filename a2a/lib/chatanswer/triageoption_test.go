package chatanswer

import (
	"strings"
	"testing"
)

// The option texts of the shared triage reports, by case and by the letter
// that a reply names ("" is a bare apply). A case that is not here fails the
// test, so a new shared report gets its rows.
var sharedOptionTexts = map[string]map[string]TriageOption{
	"incident-lettered-options": {
		"A": {Letter: "A", Text: "- **Option A (Roll back to 14:02):** Revert the Deployment to revision 7."},
		"B": {Letter: "B", Text: "- **Option B (Restore the secret):** Recreate payments-db-creds from the GitOps repo."},
		"":  {Letter: "B", Text: "- **Option B (Restore the secret):** Recreate payments-db-creds from the GitOps repo."},
	},
	"incident-indented-block": {
		"A": {Letter: "A", Text: "- **Option A (Roll back to 14:02):** Revert the Deployment to revision 7."},
		"B": {Letter: "B", Text: "- **Option B (Restore the secret):** Recreate payments-db-creds from the GitOps repo."},
		"":  {Letter: "B", Text: "- **Option B (Restore the secret):** Recreate payments-db-creds from the GitOps repo."},
	},
	"incident-single-fix": {
		"": {Letter: "", Text: "- **Proposed fix (Lower the node pool max):** Set max nodes to 4 in the GitOps repo."},
	},
}

// Each choice of the card of a shared report has its text, and a letter with
// no choice has none. The reply of a choice names the letter, so the test
// reads the letters from the card: a choice with no row here fails.
func TestTriageOptionOfReadsEachOptionOfTheSharedReports(t *testing.T) {
	t.Parallel()
	cases := sharedTriageCases(t)
	if len(cases) < len(sharedOptionTexts) {
		t.Fatalf("%d shared cases hold a triage report, want %d at least", len(cases), len(sharedOptionTexts))
	}
	for _, c := range cases {
		want, ok := sharedOptionTexts[c.Name]
		if !ok {
			t.Errorf("%s: no option texts for this shared report", c.Name)
			continue
		}
		report := pyStrip(*c.Input.Report)
		card, _, ok := FromTriage(report)
		if !ok {
			t.Fatalf("%s: no card", c.Name)
		}
		for _, choice := range card.Choices {
			reply := choice.Reply
			if reply == "" {
				reply = choice.Text
			}
			letter := strings.TrimPrefix(strings.TrimPrefix(reply, triageOptionReply), triageSingleReply)
			if _, ok := want[letter]; !ok {
				t.Errorf("%s: the choice %q has no option text here", c.Name, reply)
			}
		}
		for letter, option := range want {
			got, ok := TriageOptionOf(report, letter)
			if !ok || got != option {
				t.Errorf("%s: TriageOptionOf(%q) = %+v, %v; want %+v", c.Name, letter, got, ok, option)
			}
		}
		if got, ok := TriageOptionOf(report, "Z"); ok {
			t.Errorf("%s: TriageOptionOf(\"Z\") = %+v, want none", c.Name, got)
		}
	}
}

// Each class of report and reply that the reader acts on: where the text of
// an option starts and ends, which option a bare apply picks, and the reports
// and letters that give no text.
func TestTriageOptionOfReadsEachClass(t *testing.T) {
	t.Parallel()
	const (
		optionA      = "- **Option A (Roll back):** Revert the Deployment."
		optionB      = "- **Option B (Restore the secret):** Recreate it."
		authorize    = "- **To authorize:** reply **'apply'** to open a GitOps Pull Request.\n"
		longOptionB  = "- **Option B (Restore the secret):** Recreate it\n  from the GitOps repository:\n\n  - the Secret `db-creds`\n  - its ExternalSecret\n\n  ```\n  - **Option A (Quoted):** a fenced line is no bullet.\n  - **To authorize:** nor an end.\n  ```\n  Then restart the pods."
		openedClause = "- **To authorize:** nothing; the Pull Request for the recommended fix is being opened automatically.\n"
	)
	none := TriageOption{}
	cases := []struct {
		name, report, letter string
		want                 TriageOption
		ok                   bool
	}{
		{"an option ends at the next option bullet",
			triageReport(triageOptionA + triageOptionB), "A", TriageOption{"A", optionA}, true},
		{"the last option ends at the end of the part",
			triageReport(triageOptionA + triageOptionB + "\n## Notes\n\nNothing else.\n"), "B", TriageOption{"B", optionB}, true},
		{"the last option ends at the recommendation line",
			triageReport(triageOptionA + triageOptionB + triageRecommendsB + authorize), "B", TriageOption{"B", optionB}, true},
		{"the last option ends at the To authorize line",
			triageReport(triageOptionA + triageOptionB + authorize + "\n🔗 [Logs](https://example.com/logs)\n"), "B", TriageOption{"B", optionB}, true},
		{"an option keeps its own lines, its list and its fenced block",
			triageReport(triageOptionA + longOptionB + "\n" + triageRecommendsB), "B", TriageOption{"B", longOptionB}, true},
		{"the last option ends at a thematic break",
			triageReport(triageOptionA + triageOptionB + "\n---\n\n🔗 [Logs](https://example.com/logs)\n"), "B", TriageOption{"B", optionB}, true},
		{"the last option ends at a paragraph of the part behind a blank line",
			triageReport(triageOptionA + triageOptionB + "\nNone of these options changes the data.\n"), "B", TriageOption{"B", optionB}, true},
		{"the last option ends at a bullet that is no option",
			triageReport(triageOptionA + triageOptionB + "- **Rollback:** revert the change.\n"), "B", TriageOption{"B", optionB}, true},
		{"a line directly under the bullet continues it",
			triageReport(triageOptionA + triageOptionB + "from the backup of last night.\n\nNone of these options changes the data.\n"), "B",
			TriageOption{"B", optionB + "\nfrom the backup of last night."}, true},
		{"the one proposed fix ends at a paragraph of the part behind a blank line",
			triageReport(triageFix + "\nNothing else changes.\n"), "", TriageOption{"", strings.TrimSuffix(triageFix, "\n")}, true},
		{"a second bullet with the same letter ends the first",
			triageReport(triageOptionA + "- **Option A (Again):** Another text.\n" + triageOptionB), "A", TriageOption{"A", optionA}, true},
		{"a bare apply picks the recommended option",
			triageReport(triageOptionA + triageOptionB + triageRecommendsB), "", TriageOption{"B", optionB}, true},
		{"a bare apply picks the one proposed fix",
			triageReport(triageFix + authorize), "", TriageOption{"", strings.TrimSuffix(triageFix, "\n")}, true},
		{"a bare apply under several options and no recommendation picks none",
			triageReport(triageOptionA + triageOptionB), "", none, false},
		{"a letter with no option",
			triageReport(triageOptionA + triageOptionB), "C", none, false},
		{"a letter under a report with one proposed fix",
			triageReport(triageFix), "A", none, false},
		{"a small letter is no letter of an option",
			triageReport(triageOptionA + triageOptionB), "a", none, false},
		{"a report with more options than the cap",
			triageReport(lettered(triageOptionsMax + 1)), "A", none, false},
		{"an option bullet behind the next heading",
			triageReport(triageOptionA + triageOptionB + "\n## Notes\n\n- **Option C (Late):** No button.\n"), "A", none, false},
		{"two What to do parts",
			triageReport(triageOptionA+triageOptionB) + "\n## What to do\n\n" + triageOptionA, "A", none, false},
		{"no What to do part",
			triageWrong + "## Notes\n\n" + triageOptionA, "A", none, false},
		{"the recommended option of a report that opens its pull request without a reply",
			triageReport(triageOptionA + triageOptionB + triageRecommendsB + openedClause), "B", none, false},
		{"a bare apply under such a report",
			triageReport(triageOptionA + triageOptionB + triageRecommendsB + openedClause), "", none, false},
		{"the other option of such a report",
			triageReport(triageOptionA + triageOptionB + triageRecommendsB + openedClause), "A", TriageOption{"A", optionA}, true},
	}
	for _, c := range cases {
		got, ok := TriageOptionOf(c.report, c.letter)
		if ok != c.ok || got != c.want {
			t.Errorf("%s: TriageOptionOf(%q) = %+v, %v; want %+v, %v", c.name, c.letter, got, ok, c.want, c.ok)
		}
	}
}

// The answer that the persona gives a reply that picks an option
// (agents/chat/SOUL.md): the ask as one bold first sentence, the text of the
// option, and a yes-or-no question as the last line of its own. The headline
// holds the ask, and a list in the text of the option makes no button,
// because the question asks for no choice. With a question that asks for a
// choice, the same list is a row of buttons: the form of the last line is
// what keeps the items of an option from being buttons.
func TestTheRestateOfAnOptionHasTheAskFirstAndNoButton(t *testing.T) {
	t.Parallel()
	const (
		ask    = "To open the pull request for Option B, reply yes."
		option = "- **Option B (Restore the secret):** Recreate two objects from the GitOps repository:\n\n- the Secret db-creds\n- its ExternalSecret"
	)
	msg, ok := FromAnswer("**" + ask + "**\n\n" + option + "\n\nShall I open that pull request?")
	if !ok || plainLine(msg.Headline) != ask || len(msg.Choices) != 0 {
		t.Errorf("the restate = %+v, %v; want the headline %q and no choice", msg, ok, ask)
	}
	if !strings.Contains(msg.Detail, "its ExternalSecret") || !strings.HasSuffix(msg.Detail, "Shall I open that pull request?") {
		t.Errorf("the detail %q does not hold the text of the option and end with the question", msg.Detail)
	}
	offered, ok := FromAnswer("**" + ask + "**\n\n" + option + "\n\nWhich of these should I open, or another option?")
	if !ok || len(offered.Choices) == 0 {
		t.Errorf("the same answer with a question for a choice = %+v, %v; want buttons, or this test shows nothing", offered, ok)
	}
}
