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
// button or colon form, no apply under judgeNoFix), and the option it names.
var judgeForms = []struct {
	text        string
	apply       bool
	namesOption bool
	option      string
}{
	{"apply", true, false, ""},
	{"Apply", true, false, ""},
	{"APPLY", true, false, ""},
	{"  apply  ", true, false, ""},
	{"apply.", true, false, ""},
	{"apply please", true, false, ""},
	{"yes, apply", true, false, ""},
	{"apply Option B", true, false, ""},
	{"apply option b", true, false, ""},
	{"APPLY OPTION B", true, false, ""},
	{"apply  Option\tB", true, false, ""},
	{"apply B", true, false, ""},
	{"apply B: roll back", true, true, "roll back"},
	{"apply B:   Roll   BACK.", true, true, "roll back"},
	{"apply: Raise the limit", true, true, "raise the limit"},
	{"Roll back — apply Option B", true, true, "roll back"},
	{"Raise the limit — apply Option A", true, true, "raise the limit"},
	{"Raise the limit (recommended) — apply Option A", true, true, "raise the limit"},
	{"  Roll back  —  apply Option B ", true, true, "roll back"},
	// A label that is no option's title is read as typed.
	{"yes — apply", true, false, ""},
	{"Roll back — apply Option A", false, false, ""},
	{"apply B: delete the cluster", false, false, ""},
	{"apply?", false, false, ""},
	{"apply B: roll back?", false, false, ""},
	{"don't apply", false, false, ""},
	{"which option is cheaper?", false, false, ""},
	{"thanks", false, false, ""},
	{"", false, false, ""},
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
func wantVerdict(text string, apply, namesOption bool, option string, listed bool, report string) ApplyVerdict {
	offers := report == judgeOffers
	if !apply || (namesOption && !offers) {
		return ApplyVerdict{Kind: ApplyNotApply}
	}
	if !listed || !offers {
		return ApplyVerdict{Kind: ApplyRefusedNoFix, Reply: IncidentApplyRefusedReply(text)}
	}
	return ApplyVerdict{Kind: ApplyAccepted, Option: option}
}

func TestJudgeIncidentApply(t *testing.T) {
	t.Parallel()
	for _, f := range judgeForms {
		for _, r := range judgeReports {
			for _, text := range []string{judgeOffers, judgeNoFix} {
				report := r.report
				report.Text = text
				want := wantVerdict(f.text, f.apply, f.namesOption, f.option, r.listed, text)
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
