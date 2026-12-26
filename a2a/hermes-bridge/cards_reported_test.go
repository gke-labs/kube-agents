package hermesbridge

import (
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A session's delegated child whose card wait answers with its settled
// cards' reports alone says so with the handoff artifact's cards-reported
// part, on a recorded route only: the kanban notifier posts those reports
// into the conversation too, and the gateway leaves the child's answer to
// them (#10338). Every other end publishes no such part: a route that was
// not recorded (no notifier post), a turn that is not a delegated child, a
// delegated child on the console (whose relay posts no deliverable), an
// answer other than the reports joined (the turn's own text, a synthesis), a
// card that ended other than
// completed with a result (the notifier does not post it, or can hold it for
// a wake), and a card still running, which keeps the cards-pending part.
func TestAPI_ADelegatedChildSaysItsCardsReportedOnlyWhenItsAnswerIsTheirs(t *testing.T) {
	via := map[string]any{"taskId": "task-parent", "session": "session-abc", "waitCards": true}
	done := []kanbanCardRow{{ID: "t_done", Title: "count pods", Status: "done", Result: "3 pods"}}
	running := []kanbanCardRow{{ID: "t_run", Title: "count pods", Status: "running"}}
	// A prompt the stub's answer ("answer to <prompt>") makes substantive,
	// so the turn's own text stands in for its card (answersWithAck).
	substantive := strings.Repeat("check every node pool on the fleet ", 20)
	for _, tc := range []struct {
		name, conversation, prompt string
		storeStatus                int
		via                        map[string]any
		files                      []int
		cards                      func(poll int) ([]kanbanCardRow, error)
		want                       string // the handoff part, "" for none
		wantResult                 string // "" skips the check
	}{
		{"delegated child, card answered, route recorded", "slack:C1/1.2", "check the fleet", http.StatusOK, via, []int{1},
			func(int) ([]kanbanCardRow, error) { return done, nil }, lib.HandoffCardsReported, "3 pods"},
		{"google chat child", "gchat:spaces/A/threads/B", "check the fleet", http.StatusOK, via, []int{1},
			func(int) ([]kanbanCardRow, error) { return done, nil }, lib.HandoffCardsReported, "3 pods"},
		{"route not recorded", "slack:C1/1.3", "check the fleet", http.StatusInternalServerError, via, []int{1},
			func(int) ([]kanbanCardRow, error) { return done, nil }, "", "3 pods"},
		// The platform route: a chat turn with no via ends at its
		// acknowledgement and hands off, and its card's report is the
		// one answer, as before.
		{"platform route chat turn", "slack:C1/1.8", "check the fleet", http.StatusOK, nil, []int{1},
			func(int) ([]kanbanCardRow, error) { return done, nil }, lib.HandoffCards, "answer to check the fleet"},
		{"console turn", "console:tab-reported", "check the fleet", http.StatusOK, nil, []int{1},
			func(int) ([]kanbanCardRow, error) { return done, nil }, "", "3 pods"},
		// The console's relay posts no deliverable, so a delegated child
		// there publishes nothing new.
		{"console delegated child", "console:tab-child", "check the fleet", http.StatusOK, via, []int{1},
			func(int) ([]kanbanCardRow, error) { return done, nil }, "", "3 pods"},
		{"no card filed", "slack:C1/1.4", "check the fleet", http.StatusOK, via, nil,
			func(int) ([]kanbanCardRow, error) { return nil, nil }, "", "answer to check the fleet"},
		{"no board", "slack:C1/1.5", "check the fleet", http.StatusOK, via, nil,
			func(int) ([]kanbanCardRow, error) { return nil, errKanbanNoBoard }, "", "answer to check the fleet"},
		{"the turn's own answer stands in", "slack:C1/1.6", substantive, http.StatusOK, via, []int{1},
			func(int) ([]kanbanCardRow, error) { return done, nil }, "", ""},
		// Only a completed card's report is one the notifier posts: any
		// other settled end leaves the child's answer to the relay.
		{"archived card with no result", "slack:C1/1.9", "check the fleet", http.StatusOK, via, []int{1},
			oneCard("archived", ""), "", "finished with status `archived`"},
		{"archived card with a result", "slack:C1/1.10", "check the fleet", http.StatusOK, via, []int{1},
			oneCard("archived", "3 pods"), "", "3 pods"},
		{"canceled card", "slack:C1/1.11", "check the fleet", http.StatusOK, via, []int{1},
			oneCard("canceled", ""), "", "finished with status `canceled`"},
		{"failed card", "slack:C1/1.12", "check the fleet", http.StatusOK, via, []int{1},
			oneCard("failed", ""), "", "finished with status `failed`"},
		{"gave-up card", "slack:C1/1.13", "check the fleet", http.StatusOK, via, []int{1},
			oneCard("gave_up", ""), "", "finished with status `gave_up`"},
		{"blocked card", "slack:C1/1.14", "check the fleet", http.StatusOK, via, []int{1},
			func(int) ([]kanbanCardRow, error) {
				return []kanbanCardRow{{ID: "t_b", Title: "count pods", Status: "blocked", BlockPayload: `{"question":"Which cluster?"}`}}, nil
			}, "", "Which cluster?"},
		{"done card with no result", "slack:C1/1.15", "check the fleet", http.StatusOK, via, []int{1},
			oneCard("done", ""), "", "finished with status `done`"},
		{"completed card", "slack:C1/1.16", "check the fleet", http.StatusOK, via, []int{1},
			oneCard("completed", "3 pods"), lib.HandoffCardsReported, "3 pods"},
		// Several completed cards: the synthesis turn's answer (the stub's
		// "answer to <prompt>") is new text no card's post carries, so it
		// keeps its post (TestAPI_ASilentSynthesisLeavesTheJoinedReports
		// has the fallback to the joined reports).
		{"two completed cards", "slack:C1/1.17", "check the fleet", http.StatusOK, via, []int{1},
			func(poll int) ([]kanbanCardRow, error) {
				if poll == 1 {
					return []kanbanCardRow{{ID: "t_a", Title: "prod-a", Status: "running"}, {ID: "t_b", Title: "prod-b", Status: "running"}}, nil
				}
				return []kanbanCardRow{{ID: "t_a", Title: "prod-a", Status: "done", Result: "prod-a: 3 pods"}, {ID: "t_b", Title: "prod-b", Status: "done", Result: "prod-b: 4 pods"}}, nil
			}, "", "answer to "},
		{"a completed card beside a failed one", "slack:C1/1.18", "check the fleet", http.StatusOK, via, []int{1},
			func(poll int) ([]kanbanCardRow, error) {
				if poll == 1 {
					return []kanbanCardRow{{ID: "t_a", Title: "prod-a", Status: "running"}, {ID: "t_b", Title: "prod-b", Status: "running"}}, nil
				}
				return []kanbanCardRow{{ID: "t_a", Title: "prod-a", Status: "done", Result: "prod-a: 3 pods"}, {ID: "t_b", Title: "prod-b", Status: "failed"}}, nil
			}, "", ""},
		// A wait that gives up on the board with the card running keeps the
		// cards-pending part: the card's report is still to come.
		{"card still running when the board goes", "slack:C1/1.7", "check the fleet", http.StatusOK, via, []int{1},
			func(poll int) ([]kanbanCardRow, error) {
				if poll == 1 {
					return running, nil
				}
				return nil, errKanbanNoBoard
			}, lib.HandoffCards, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fastCardPolls(t)
			_, url := startServer(t)
			var b *Bridge
			startCardRouteBridge(t, url, &b, tc.storeStatus, nil, tc.files...)
			readCardsWith(t, tc.cards)
			c := gatewayClient(t, url)

			taskID := "task-reported-" + strings.NewReplacer(" ", "-", ",", "", "'", "").Replace(tc.name)
			submitFromVia(t, c, taskID, "ctx-"+taskID, tc.conversation, tc.prompt, tc.via)
			task := waitTerminal(t, c, taskID)
			if task.State != lib.StateCompleted {
				t.Fatalf("state = %s, want completed", task.State)
			}
			got := ""
			if art := task.Artifact(lib.ArtifactHandoff); art != nil {
				if len(art.Parts) != 1 {
					t.Fatalf("handoff artifact = %+v, want one part", art)
				}
				got = art.Parts[0].Text
			}
			if got != tc.want {
				t.Fatalf("handoff part = %q, want %q", got, tc.want)
			}
			if tc.wantResult != "" {
				if res := task.Artifact(lib.ArtifactResult); res == nil || !strings.Contains(res.Parts[0].Text, tc.wantResult) {
					t.Fatalf("result = %+v, want it to hold %q", res, tc.wantResult)
				}
			}
		})
	}
}

// oneCard reads one settled card with status and result on every poll.
func oneCard(status, result string) func(int) ([]kanbanCardRow, error) {
	return func(int) ([]kanbanCardRow, error) {
		return []kanbanCardRow{{ID: "t_one", Title: "count pods", Status: status, Result: result}}, nil
	}
}

// cardsReportPosted holds for completed cards with a result alone: the one
// end whose report the kanban notifier always posts.
func TestCardsReportPosted(t *testing.T) {
	card := func(status, result string) kanbanCardRow {
		return kanbanCardRow{ID: "t", Status: status, Result: result}
	}
	for _, tc := range []struct {
		name  string
		cards []kanbanCardRow
		want  bool
	}{
		{"none", nil, false},
		{"done with a result", []kanbanCardRow{card("done", "3 pods")}, true},
		{"completed with a result", []kanbanCardRow{card(" Completed ", "3 pods")}, true},
		{"done with no result", []kanbanCardRow{card("done", "  ")}, false},
		{"archived with a result", []kanbanCardRow{card("archived", "3 pods")}, false},
		{"archived", []kanbanCardRow{card("archived", "")}, false},
		{"canceled", []kanbanCardRow{card("canceled", "")}, false},
		{"cancelled", []kanbanCardRow{card("cancelled", "")}, false},
		{"failed", []kanbanCardRow{card("failed", "")}, false},
		{"gave up", []kanbanCardRow{card("gave_up", "")}, false},
		{"blocked", []kanbanCardRow{card("blocked", "")}, false},
		{"two done", []kanbanCardRow{card("done", "a"), card("done", "b")}, true},
		{"done beside archived", []kanbanCardRow{card("done", "a"), card("archived", "")}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := cardsReportPosted(tc.cards); got != tc.want {
				t.Fatalf("cardsReportPosted = %v, want %v", got, tc.want)
			}
		})
	}
}

// answerIsTheReports holds for the cards' reports joined, and for nothing
// else: a synthesis, the turn's own text, or a truncated join.
func TestAnswerIsTheReports(t *testing.T) {
	two := []string{"prod-a: 3 pods", "prod-b: 4 pods"}
	for _, tc := range []struct {
		name, answer string
		parts        []string
		want         bool
	}{
		{"one card's report", "3 pods", []string{"3 pods"}, true},
		{"one card's report, padded", "\n3 pods \n", []string{"3 pods"}, true},
		{"two cards' reports joined", "prod-a: 3 pods\n\nprod-b: 4 pods", two, true},
		{"a synthesis", "Both pools are healthy.\n| pool | pods |", two, false},
		{"the turn's text before the report", "Here is what I found.\n\n3 pods", []string{"3 pods"}, false},
		{"the turn's text standing in", "A long answer of the turn's own.", []string{"3 pods"}, false},
		{"a truncated join", "prod-a: 3 pods\n\nprod-b: 4", two, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := answerIsTheReports(tc.answer, tc.parts); got != tc.want {
				t.Fatalf("answerIsTheReports(%q, %q) = %v, want %v", tc.answer, tc.parts, got, tc.want)
			}
		})
	}
}

// A synthesis turn that answers silent leaves the cards' reports joined as
// the child's answer, which is what the notifier posts card by card, so
// the part is set.
func TestAPI_ASilentSynthesisLeavesTheJoinedReports(t *testing.T) {
	fastCardPolls(t)
	_, url := startServer(t)
	var b *Bridge
	store := newRouteStore(t, http.StatusOK)
	stub := newAPIStub(t, func(w http.ResponseWriter, _ *http.Request, c apiCall) {
		taskID, rest, _ := strings.Cut(c.idempotency, "/")
		if strings.HasPrefix(rest, "synth-") {
			writeCompletion(w, c.sessionID, silentSentinel)
			return
		}
		b.mu.Lock()
		run := b.tasks[taskID]
		b.mu.Unlock()
		run.act.Load().cardsFiled.Store(true)
		writeCompletion(w, c.sessionID, "Filed two cards.")
	})
	b = startAPIBridge(t, url, stub, func(cfg *Config) {
		cfg.RouteURL, cfg.RouteKey = store.srv.URL, "kv-key"
		cfg.ActivityListen = "127.0.0.1:0"
		cfg.ActivitySecret = "pod-wide-activity-key"
	})
	readCardsWith(t, func(poll int) ([]kanbanCardRow, error) {
		if poll == 1 {
			return []kanbanCardRow{{ID: "t_a", Title: "prod-a", Status: "running"}, {ID: "t_b", Title: "prod-b", Status: "running"}}, nil
		}
		return []kanbanCardRow{{ID: "t_a", Title: "prod-a", Status: "done", Result: "prod-a: 3 pods"}, {ID: "t_b", Title: "prod-b", Status: "done", Result: "prod-b: 4 pods"}}, nil
	})
	c := gatewayClient(t, url)
	via := map[string]any{"taskId": "task-parent", "session": "session-abc", "waitCards": true}
	submitFromVia(t, c, "task-silent-synth", "ctx-silent-synth", "slack:C1/2.1", "check the fleet", via)
	task := waitTerminal(t, c, "task-silent-synth")
	if task.State != lib.StateCompleted {
		t.Fatalf("state = %s, want completed", task.State)
	}
	if got := task.Artifact(lib.ArtifactResult).Parts[0].Text; got != "prod-a: 3 pods\n\nprod-b: 4 pods" {
		t.Fatalf("result = %q, want the joined reports", got)
	}
	art := task.Artifact(lib.ArtifactHandoff)
	if art == nil || len(art.Parts) != 1 || art.Parts[0].Text != lib.HandoffCardsReported {
		t.Fatalf("handoff artifact = %+v, want %q", art, lib.HandoffCardsReported)
	}
}

// A wait resets cardsAnswered at its start, so a later turn's wait that
// answers with its own text does not inherit an earlier turn's mark.
func TestACardWaitResetsCardsAnswered(t *testing.T) {
	b, _ := storeBridge(refusingURL(t), refusingURL(t)+"/v1/chat/completions")
	readCardsWith(t, func(int) ([]kanbanCardRow, error) { return nil, errKanbanNoBoard })
	run := &taskRun{origin: &lib.Envelope{TaskID: "task-reset"}, state: stateRunning}
	run.cardsAnswered.Store(true)
	act := newSessionActivityState("a2a-ctx-reset", false)
	close(act.done)
	run.act.Store(act)
	text, _, ok := b.waitForKanbanCards(run, t.Context(), act, "a2a-ctx-reset", time.Now().Unix(), 2, "own answer")
	if !ok || text != "own answer" {
		t.Fatalf("wait = (%q, %v), want the turn's own answer", text, ok)
	}
	if run.cardsAnswered.Load() {
		t.Fatal("cardsAnswered survived into a wait that answered with the turn's own text")
	}
}
