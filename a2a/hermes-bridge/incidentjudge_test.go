package hermesbridge

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// judgeOutcome is what attachPushedReport does with a reply: attach the
// report, attach it and record the apply once at the home thread, or refuse
// the apply with lib.IncidentApplyRefusedReply, recording nothing.
type judgeOutcome int

const (
	attached judgeOutcome = iota
	recorded
	refused
)

func (o judgeOutcome) String() string {
	return [...]string{"attached", "recorded", "refused"}[o]
}

// judgeBridge is a Bridge whose route store is store.
func judgeBridge(store *incidentStore) *Bridge {
	return &Bridge{
		cfg:         Config{RouteURL: store.srv.URL, RouteKey: "kv-key", Logger: slog.New(slog.NewTextHandler(io.Discard, nil))},
		routeClient: store.srv.Client(),
	}
}

// judgeAuthority is an envelope authority whose audience is conversation.
func judgeAuthority(t *testing.T, conversation string) json.RawMessage {
	t.Helper()
	authority, err := json.Marshal(map[string]any{"audience": map[string]string{"conversation": conversation}})
	if err != nil {
		t.Fatal(err)
	}
	return authority
}

// An `apply` is acted on only under a report that offers a fix, relayed or
// stored, whatever form names it: each reply's outcome under
// incidentApplyReport on the apply list (kanban-triage), under it off the
// list, and under a report with no option, written out by hand.
func TestAttachPushedReportActsOnTheVerdict(t *testing.T) {
	const home = "slack:C0HOME/1712.0001"
	homeKey := [2]string{"C0HOME", "1712.0001"}
	const noFix = "## What's wrong\nOOMKilled at 64Mi.\n\n## What to do\n- Wait for the rollout.\n"
	cases := []struct {
		reply string
		// listed is the outcome under incidentApplyReport from
		// kanban-triage, unlisted under it from a source off the apply
		// list, and noFix under the report with no option, from any source.
		listed, unlisted, noFix judgeOutcome
	}{
		{"apply", recorded, refused, refused},
		{"  APPLY please ", recorded, refused, refused},
		{"yes, apply Option B", recorded, refused, refused},
		{"apply b", recorded, refused, refused},
		// The colon and button forms are an apply only under the report
		// whose option they name.
		{"apply B: restore the secret", recorded, refused, attached},
		{"apply: Raise the memory limit to 128Mi", recorded, refused, attached},
		{"Restore the secret — apply Option B", recorded, refused, attached},
		{"Restore the secret — apply Option A", attached, attached, attached},
		{"apply B: delete the cluster", attached, attached, attached},
		{"apply?", attached, attached, attached},
		{"which option is cheaper?", attached, attached, attached},
	}
	unlisted := []string{"", lib.IncidentSourceAlert, lib.ScheduleDeliveryThreadSource}
	authority := judgeAuthority(t, home)
	for _, c := range cases {
		type run struct {
			source, report string
			want           judgeOutcome
		}
		runs := []run{
			{lib.IncidentSourceKanbanTriage, incidentApplyReport, c.listed},
			{lib.IncidentSourceKanbanTriage, noFix, c.noFix},
		}
		for _, source := range unlisted {
			runs = append(runs, run{source, incidentApplyReport, c.unlisted}, run{source, noFix, c.noFix})
		}
		for _, r := range runs {
			for _, relayed := range []bool{true, false} {
				store := newIncidentStore(t, map[[2]string]string{homeKey: r.report})
				var parts []lib.Part
				if relayed {
					pushed := lib.PushedReport{Text: r.report}
					if r.source == lib.IncidentSourceKanbanTriage {
						pushed.CardSource = r.source
					} else {
						pushed.IncidentSource = r.source
					}
					part, err := lib.PushedReportPart(pushed)
					if err != nil {
						t.Fatal(err)
					}
					parts = []lib.Part{part}
				} else {
					store.sources = map[[2]string]string{homeKey: r.source}
				}
				got := judgeBridge(store).attachPushedReport(context.Background(), "", &lib.Envelope{TaskID: "task-j", Authority: authority}, parts, c.reply)
				want, wantApplies := incidentReply(r.report, c.reply), 0
				switch r.want {
				case recorded:
					wantApplies = 1
				case refused:
					want = lib.IncidentApplyRefusedReply(c.reply)
				}
				applies := store.applied()
				if got != want || len(applies) != wantApplies {
					t.Errorf("reply %q, source %q, offers=%v, relayed=%v: prompt %q, %d applies; want %v",
						c.reply, r.source, r.report == incidentApplyReport, relayed, got, len(applies), r.want)
					continue
				}
				if wantApplies == 1 && (applies[0]["chat_id"] != "C0HOME" || applies[0]["thread_id"] != "1712.0001") {
					t.Errorf("reply %q, relayed=%v: apply recorded at %s/%s, want C0HOME/1712.0001",
						c.reply, relayed, applies[0]["chat_id"], applies[0]["thread_id"])
				}
			}
		}
	}
}

// When the first stored row offers no fix, an apply acts on the first row
// at the remaining addresses that does: the reply gets that row's report,
// not the first one's, and the apply is recorded at the home thread.
func TestAttachPushedReportScansPastARowWithNoFix(t *testing.T) {
	const home = "slack:C0HOME/1712.0001"
	const session, replyTo = "sess-j", "task-card"
	homeKey := [2]string{"C0HOME", "1712.0001"}
	// The reply-to row is the first address looked up, ahead of home.
	replyKey := [2]string{session, home + incidentReplyTaskSep + replyTo}
	const noFix = "## What's wrong\nDisk at 91%.\n\n## What to do\n- Wait for the compaction.\n"
	for _, first := range []struct {
		name, report, source string
	}{
		{"no option", noFix, lib.IncidentSourceKanbanTriage},
		{"off the apply list", incidentApplyReport, lib.IncidentSourceAlert},
	} {
		for _, reply := range []string{"apply Option B", "Restore the secret — apply Option B", "apply: Raise the memory limit to 128Mi"} {
			store := newIncidentStore(t, map[[2]string]string{replyKey: first.report, homeKey: incidentApplyReport})
			store.sources = map[[2]string]string{replyKey: first.source, homeKey: lib.IncidentSourceKanbanTriage}
			part, err := lib.ReplyToPart(lib.ReplyTo{TaskID: replyTo})
			if err != nil {
				t.Fatal(err)
			}
			env := &lib.Envelope{TaskID: "task-j", Authority: judgeAuthority(t, home)}
			got := judgeBridge(store).attachPushedReport(context.Background(), session, env, []lib.Part{part}, reply)
			if want := incidentReply(incidentApplyReport, reply); got != want {
				t.Errorf("first row %s, reply %q: prompt %q, want the home row's report %q", first.name, reply, got, want)
			}
			applies := store.applied()
			if len(applies) != 1 || applies[0]["chat_id"] != "C0HOME" || applies[0]["thread_id"] != "1712.0001" {
				t.Errorf("first row %s, reply %q: applies %v, want one at C0HOME/1712.0001", first.name, reply, applies)
			}
			if gets := store.seen(); len(gets) < 2 || gets[0].chatID != replyKey[0] || gets[0].threadID != replyKey[1] {
				t.Errorf("first row %s, reply %q: lookups %v, want the reply-to row first, then home", first.name, reply, gets)
			}
		}
	}
}
