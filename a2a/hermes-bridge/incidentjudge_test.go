package hermesbridge

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The bridge acts on lib.JudgeIncidentApply's verdict, relayed report or
// stored row: a reply that is no apply gets the report, an accepted apply
// gets it and is recorded once at the home thread, and a refused one gets
// the verdict's reply, nothing recorded.
func TestAttachPushedReportAgreesWithTheJudge(t *testing.T) {
	const home = "slack:C0HOME/1712.0001"
	homeKey := [2]string{"C0HOME", "1712.0001"}
	const noFix = "## What's wrong\nOOMKilled at 64Mi.\n\n## What to do\n- Wait for the rollout.\n"
	replies := []string{
		"apply", "  APPLY please ", "yes, apply Option B", "apply b", "apply B: restore the secret",
		"apply: Raise the memory limit to 128Mi", "Restore the secret — apply Option B",
		"Restore the secret — apply Option A", "apply B: delete the cluster", "apply?", "which option is cheaper?",
	}
	sources := []string{lib.IncidentSourceKanbanTriage, "", lib.IncidentSourceAlert, lib.ScheduleDeliveryThreadSource}
	authority, err := json.Marshal(map[string]any{"audience": map[string]string{"conversation": home}})
	if err != nil {
		t.Fatal(err)
	}
	for _, reply := range replies {
		for _, source := range sources {
			for _, text := range []string{incidentApplyReport, noFix} {
				for _, relayed := range []bool{true, false} {
					var verdict lib.ApplyVerdict
					var parts []lib.Part
					store := newIncidentStore(t, map[[2]string]string{homeKey: text})
					if relayed {
						pushed := lib.PushedReport{Text: text}
						if source == lib.IncidentSourceKanbanTriage {
							pushed.CardSource = source
						} else {
							pushed.IncidentSource = source
						}
						part, err := lib.PushedReportPart(pushed)
						if err != nil {
							t.Fatal(err)
						}
						parts = []lib.Part{part}
						verdict = lib.JudgeIncidentApply(reply, pushed)
					} else {
						store.sources = map[[2]string]string{homeKey: source}
						verdict = lib.JudgeIncidentApplyTo(reply, source, text)
					}
					b := &Bridge{
						cfg:         Config{RouteURL: store.srv.URL, RouteKey: "kv-key", Logger: slog.New(slog.NewTextHandler(io.Discard, nil))},
						routeClient: store.srv.Client(),
					}
					got := b.attachPushedReport(context.Background(), "", &lib.Envelope{TaskID: "task-j", Authority: authority}, parts, reply)
					want, wantApplies := incidentReply(text, reply), 0
					switch verdict.Kind {
					case lib.ApplyAccepted:
						wantApplies = 1
					case lib.ApplyRefusedNoFix:
						want = verdict.Reply
					}
					if got != want || len(store.applied()) != wantApplies {
						t.Errorf("reply %q, source %q, offers=%v, relayed=%v: verdict %v, prompt %q, %d applies; want %q, %d",
							reply, source, text == incidentApplyReport, relayed, verdict.Kind, got, len(store.applied()), want, wantApplies)
					}
				}
			}
		}
	}
}
