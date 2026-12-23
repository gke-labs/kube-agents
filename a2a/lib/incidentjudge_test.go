package lib

import "testing"

// judgeOffers offers two lettered fixes, so a button or colon form can name
// one; judgeNoFix has the heading and no option, so it offers nothing and
// names no option.
const (
	judgeOffers = "## What's wrong\nOOMKilled at 64Mi.\n\n## What to do\n" +
		"- **Option A (Raise the limit):** edit the limit.\n" +
		"- **Option B (Roll back):** revert the change.\n"
	judgeNoFix = "## What's wrong\nOOMKilled at 64Mi.\n\n## What to do\n- Wait for the rollout.\n"
)

// judgeForms are replies, each with whether it is an apply under
// judgeOffers, whether that depends on the report naming its option (a
// button or colon form, no apply under judgeNoFix), and the option text and
// letter it names.
var judgeForms = []struct {
	text        string
	apply       bool
	namesOption bool
	option      string
	letter      string
}{
	{"apply", true, false, "", ""},
	{"Apply", true, false, "", ""},
	{"APPLY", true, false, "", ""},
	{"  apply  ", true, false, "", ""},
	{"apply.", true, false, "", ""},
	{"apply please", true, false, "", ""},
	{"yes, apply", true, false, "", ""},
	{"apply Option B", true, false, "", "B"},
	{"apply option b", true, false, "", "B"},
	{"APPLY OPTION B", true, false, "", "B"},
	{"apply  Option\tB", true, false, "", "B"},
	{"apply B", true, false, "", "B"},
	{"apply B: roll back", true, true, "roll back", "B"},
	{"apply B:   Roll   BACK.", true, true, "roll back", "B"},
	{"apply: Raise the limit", true, true, "raise the limit", ""},
	{"Roll back — apply Option B", true, true, "roll back", "B"},
	{"Raise the limit — apply Option A", true, true, "raise the limit", "A"},
	{"Raise the limit (recommended) — apply Option A", true, true, "raise the limit", "A"},
	{"  Roll back  —  apply Option B ", true, true, "roll back", "B"},
	// A label that is no option's title is read as typed.
	{"yes — apply", true, false, "", ""},
	{"Roll back — apply Option A", false, false, "", ""},
	{"apply B: delete the cluster", false, false, "", ""},
	{"apply?", false, false, "", ""},
	{"apply B: roll back?", false, false, "", ""},
	{"don't apply", false, false, "", ""},
	{"which option is cheaper?", false, false, "", ""},
	{"thanks", false, false, "", ""},
	{"", false, false, "", ""},
}

// judgeReports are pushed reports on and off the apply list, the card
// relay's source among them (PushedReport.Source).
var judgeReports = []struct {
	name   string
	report PushedReport
	listed bool
}{
	{"card relay's kanban-triage", PushedReport{CardSource: IncidentSourceKanbanTriage}, true},
	{"incident source kanban-triage", PushedReport{IncidentSource: IncidentSourceKanbanTriage}, true},
	{"no source", PushedReport{}, false},
	{"alert", PushedReport{IncidentSource: IncidentSourceAlert}, false},
	{"schedule", PushedReport{IncidentSource: IncidentSourceSchedule}, false},
	{"thread delivery", PushedReport{IncidentSource: ScheduleDeliveryThreadSource}, false},
}

// wantVerdict is the verdict of form under report with text.
func wantVerdict(text string, apply, namesOption bool, option, letter string, listed bool, report string) ApplyVerdict {
	offers := report == judgeOffers
	if !apply || (namesOption && !offers) {
		return ApplyVerdict{Kind: ApplyNotApply}
	}
	if !listed || !offers {
		return ApplyVerdict{Kind: ApplyRefusedNoFix, Reply: IncidentApplyRefusedReply(text)}
	}
	return ApplyVerdict{Kind: ApplyAccepted, Option: option, Letter: letter}
}

func TestJudgeIncidentApply(t *testing.T) {
	t.Parallel()
	for _, f := range judgeForms {
		for _, r := range judgeReports {
			for _, text := range []string{judgeOffers, judgeNoFix} {
				report := r.report
				report.Text = text
				want := wantVerdict(f.text, f.apply, f.namesOption, f.option, f.letter, r.listed, text)
				if got := JudgeIncidentApply(f.text, report); got != want {
					t.Errorf("JudgeIncidentApply(%q, %s, offers=%v) = %+v, want %+v", f.text, r.name, text == judgeOffers, got, want)
				}
				// The stored-row form is the same judgement.
				if got := JudgeIncidentApplyTo(f.text, report.Source(), text); got != want {
					t.Errorf("JudgeIncidentApplyTo(%q, %q, offers=%v) = %+v, want %+v", f.text, report.Source(), text == judgeOffers, got, want)
				}
			}
		}
	}
}

// The verdict agrees with the two checks it is made of, IsIncidentApply and
// IncidentOffersFix, on every row.
func TestJudgeIncidentApplyAgreesWithItsParts(t *testing.T) {
	t.Parallel()
	for _, f := range judgeForms {
		for _, r := range judgeReports {
			for _, text := range []string{judgeOffers, judgeNoFix} {
				source := r.report.Source()
				got := JudgeIncidentApplyTo(f.text, source, text).Kind
				apply := IsIncidentApply(f.text, text)
				want := ApplyNotApply
				switch {
				case apply && IncidentOffersFix(source, text):
					want = ApplyAccepted
				case apply:
					want = ApplyRefusedNoFix
				}
				if got != want {
					t.Errorf("JudgeIncidentApplyTo(%q, %q, offers=%v).Kind = %v, want %v", f.text, source, text == judgeOffers, got, want)
				}
			}
		}
	}
}

// Refused is false for the two kinds that act as any reply does and true
// for every other, a kind no caller knows yet among them.
func TestApplyVerdictRefused(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		kind ApplyVerdictKind
		want bool
	}{
		{ApplyNotApply, false},
		{ApplyAccepted, false},
		{ApplyRefusedNoFix, true},
		{ApplyRefusedNoFix + 1, true},
		{ApplyVerdictKind(-1), true},
		{ApplyVerdictKind(99), true},
	} {
		if got := (ApplyVerdict{Kind: c.kind}).Refused(); got != c.want {
			t.Errorf("ApplyVerdict{Kind: %v}.Refused() = %v, want %v", c.kind, got, c.want)
		}
	}
}

func TestApplyVerdictKindString(t *testing.T) {
	t.Parallel()
	for kind, want := range map[ApplyVerdictKind]string{
		ApplyNotApply:        "not-apply",
		ApplyAccepted:        "accepted",
		ApplyRefusedNoFix:    "refused-no-fix",
		ApplyVerdictKind(99): "ApplyVerdictKind(99)",
		ApplyVerdictKind(-1): "ApplyVerdictKind(-1)",
	} {
		if got := kind.String(); got != want {
			t.Errorf("ApplyVerdictKind(%d).String() = %q, want %q", int(kind), got, want)
		}
	}
}

// A letter the pattern's case folding lets in that has no ASCII upper case
// names no letter; one that has names its upper case.
func TestJudgeIncidentApplyFoldedLetter(t *testing.T) {
	t.Parallel()
	report := PushedReport{IncidentSource: IncidentSourceKanbanTriage, Text: judgeOffers}
	for text, want := range map[string]string{
		"apply \u0131":        "I", // dotless small i
		"apply \u0130":        "",  // dotted capital I
		"apply \u212a":        "",  // Kelvin sign
		"apply option \u017f": "S", // long s
	} {
		got := JudgeIncidentApply(text, report)
		if got.Kind != ApplyAccepted || got.Letter != want {
			t.Errorf("JudgeIncidentApply(%q) = %+v, want accepted with letter %q", text, got, want)
		}
	}
}

// The hermes-bridge skips its scan of stored rows when MayBeIncidentApply
// turns a reply down, so it has to hold of every reply IsIncidentApply
// takes as an apply under some report.
func TestMayBeIncidentApplyCoversIsIncidentApply(t *testing.T) {
	t.Parallel()
	for _, f := range judgeForms {
		for _, report := range []string{judgeOffers, judgeNoFix} {
			if IsIncidentApply(f.text, report) && !MayBeIncidentApply(f.text) {
				t.Errorf("IsIncidentApply(%q, offers=%v) but not MayBeIncidentApply", f.text, report == judgeOffers)
			}
		}
		if f.apply && !MayBeIncidentApply(f.text) {
			t.Errorf("%q is an apply under judgeOffers but not MayBeIncidentApply", f.text)
		}
	}
}
