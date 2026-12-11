package gateway

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// childStateOf reads a child link as its folded stream stands: the record's
// id and addressee always, then the state, the result artifact's text, the
// terminal message's, and the question of a child paused input-required. A
// stream with no events yet is the ids alone.
func TestChildStateOfReadsTheChildsStream(t *testing.T) {
	link := TaskRef{ID: "kid-1", Addressee: "platform", Role: taskRoleChild, RootTaskID: "root"}
	text := func(s string) *lib.Message {
		return &lib.Message{Role: "agent", MessageID: "m", Parts: []lib.Part{{Kind: "text", Text: s}}}
	}
	result := []lib.Artifact{{ArtifactID: "a-r", Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "fleet is green"}}}}
	for _, tc := range []struct {
		name    string
		folded  *lib.Task
		subject string
		want    ChildState
	}{
		{"no events", nil, "", ChildState{TaskID: "kid-1", Addressee: "platform"}},
		{"working", &lib.Task{State: lib.StateWorking}, "",
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateWorking}},
		{"completed", &lib.Task{State: lib.StateCompleted, Final: true, Artifacts: result, FinalMessage: text("done")}, lib.TaskEventsSubject("platform", "kid-1"),
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateCompleted, Final: true, Result: "fleet is green", Reason: "done", TerminalSource: TerminalFromExecutor}},
		{"failed", &lib.Task{State: lib.StateFailed, Final: true, FinalMessage: text("reason: oom")}, lib.TaskEventsSubject("platform", "kid-1"),
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateFailed, Final: true, Reason: "reason: oom", TerminalSource: TerminalFromExecutor}},
		// The supervisor's word, on either supervisor subject: an executor
		// that died, a lease that expired. Not the executor's account.
		{"supervisor ended", &lib.Task{State: lib.StateFailed, Final: true, FinalMessage: text("reason: lease-expired")}, lib.TaskSupervisorSubject("platform", "kid-1"),
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateFailed, Final: true, Reason: "reason: lease-expired", TerminalSource: TerminalFromSupervisor}},
		{"profile supervisor ended", &lib.Task{State: lib.StateCanceled, Final: true}, lib.ProfileSupervisorSubject("platform", "kid-1"),
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateCanceled, Final: true, TerminalSource: TerminalFromSupervisor}},
		// Another task's supervisor subject is not this child's.
		{"another task's supervisor", &lib.Task{State: lib.StateCompleted, Final: true}, lib.TaskSupervisorSubject("platform", "kid-2"),
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateCompleted, Final: true, TerminalSource: TerminalFromExecutor}},
		{"paused", &lib.Task{State: lib.StateInputRequired, AskMessage: text("east or west?")}, "",
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateInputRequired, Question: "east or west?"}},
		// The fold clears the ask when the task moves on; a stale one on a
		// task no longer paused is not reported as a question.
		{"moved on", &lib.Task{State: lib.StateWorking, AskMessage: text("east or west?")}, "",
			ChildState{TaskID: "kid-1", Addressee: "platform", State: lib.StateWorking}},
	} {
		if got := childStateOf(link, tc.folded, tc.subject); got != tc.want {
			t.Errorf("%s: childStateOf = %+v, want %+v", tc.name, got, tc.want)
		}
	}
}

// A child whose stream the read could not reach is still listed, by the
// record's id and addressee, marked Unread, and the usage is partial: the
// harness learns that the gateway could not look, never that the child
// returned nothing. A child or a wake read as itself is no chain's root and
// lists no children.
func TestChainUsageListsAnUnreadableChildAsUnread(t *testing.T) {
	r := startRig(t)
	rec := &SessionRecord{Key: "inject:eval/unread", Tasks: []TaskRef{
		{ID: "root", Addressee: "pod-a"},
		{ID: "kid-1", Addressee: "platform", Role: taskRoleChild, ParentTaskID: "root", RootTaskID: "root"},
		{ID: "wake-1", Addressee: "pod-a", Role: taskRoleWake, ParentTaskID: "root", RootTaskID: "root"},
	}}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, _, partial, kids := r.g.chainUsage(ctx, rec, "root", "root", nil, "")
	want := []ChildState{{TaskID: "kid-1", Addressee: "platform", Unread: true}}
	if !partial || !slices.Equal(kids, want) {
		t.Fatalf("chainUsage on unreachable streams: partial %v, children %+v; want partial and %+v", partial, kids, want)
	}
	// A root that delegated nothing lists [] (the field present, empty),
	// not nil, which a harness would read as a door older than the field.
	alone := &SessionRecord{Key: "inject:eval/alone", Tasks: []TaskRef{{ID: "root", Addressee: "pod-a"}}}
	if _, _, _, kids := r.g.chainUsage(ctx, alone, "root", "root", nil, ""); kids == nil || len(kids) != 0 {
		t.Errorf("chainUsage of a root with no children lists %#v; want an empty, non-nil list", kids)
	}
	// The link the probe already folded (read) is not read again: its fold
	// is the child's, so a chain read that follows to a child (the active
	// task, or a chain that ended on one) lists it from that fold, though
	// every other stream is out of reach here.
	childFold := &lib.Task{State: lib.StateCompleted, Final: true,
		Artifacts: []lib.Artifact{{ArtifactID: "a-r", Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "fleet is green"}}}}}
	_, _, _, kids = r.g.chainUsage(ctx, rec, "root", "kid-1", childFold, lib.TaskSupervisorSubject("platform", "kid-1"))
	wantRead := []ChildState{{TaskID: "kid-1", Addressee: "platform", State: lib.StateCompleted, Final: true, Result: "fleet is green", TerminalSource: TerminalFromSupervisor}}
	if !slices.Equal(kids, wantRead) {
		t.Errorf("chainUsage reading the child as the probe's own fold lists %+v; want %+v", kids, wantRead)
	}
	for _, id := range []string{"kid-1", "wake-1"} {
		if _, _, _, kids := r.g.chainUsage(ctx, rec, id, id, nil, ""); kids != nil {
			t.Errorf("chainUsage read as %s lists children %+v; want none", id, kids)
		}
	}
}

// The inject door's probe carries the children only on a read that asked for
// the chain (the per-poll probe reads no child streams): absent otherwise, []
// for a chain that delegated nothing, and each child under the wire's names
// with its texts bounded like the root's result.
func TestInjectProbeCarriesTheChildrenOnlyOnAChainRead(t *testing.T) {
	door, err := NewInjectAdapter("127.0.0.1:0", injectTestToken, injectTestGrace, nil)
	if err != nil {
		t.Fatal(err)
	}
	long := strings.Repeat("x", injectMaxEntryBytes+100)
	wire := func(kids []ChildState) map[string]json.RawMessage {
		t.Helper()
		door.SetProbe(func(context.Context, string, string) (ConversationState, error) {
			return ConversationState{TaskID: "task-1", Children: kids}, nil
		})
		data, err := json.Marshal(door.runProbe(context.Background(), injectKeyPrefix+"delegated", "task-1", true))
		if err != nil {
			t.Fatal(err)
		}
		var out map[string]json.RawMessage
		if err := json.Unmarshal(data, &out); err != nil {
			t.Fatal(err)
		}
		return out
	}
	if got, ok := wire(nil)["children"]; ok {
		t.Fatalf("children = %s on a read with none; want the key absent", got)
	}
	if got := string(wire([]ChildState{})["children"]); got != "[]" {
		t.Fatalf("children = %s for a chain that delegated nothing; want []", got)
	}
	raw := wire([]ChildState{
		{TaskID: "kid-1", Addressee: "platform", State: lib.StateCompleted, Final: true, Result: long, Reason: "done", TerminalSource: TerminalFromSupervisor},
		{TaskID: "kid-2", Addressee: "platform", State: lib.StateInputRequired, Question: "east or west?"},
		{TaskID: "kid-3", Addressee: "triage", Unread: true},
	})["children"]
	var got []map[string]any
	if err := json.Unmarshal(raw, &got); err != nil {
		t.Fatal(err)
	}
	if len(got) != 3 {
		t.Fatalf("children = %s; want three", raw)
	}
	if got[0]["taskId"] != "kid-1" || got[0]["addressee"] != "platform" || got[0]["executorState"] != "completed" ||
		got[0]["final"] != true || got[0]["reason"] != "done" || got[0]["terminalSource"] != "supervisor" {
		t.Errorf("first child = %v", got[0])
	}
	if r, _ := got[0]["result"].(string); r != truncateRunes(long, injectMaxEntryBytes) || len(r) >= len(long) {
		t.Errorf("first child's result is %d bytes; want it bounded like an entry", len(r))
	}
	if got[1]["question"] != "east or west?" || got[1]["executorState"] != "input-required" || got[1]["terminalSource"] != nil {
		t.Errorf("second child = %v", got[1])
	}
	if got[2]["unread"] != true || got[2]["executorState"] != nil {
		t.Errorf("third child = %v; want unread with no state", got[2])
	}
}

// TestTheReadRouteSaysAChildEndedOnTheSupervisorsWord: a child whose end
// the supervisor wrote reads terminalSource supervisor on the root's chain
// read, whether the probe reached it as a chain link (a wake followed it,
// so the probe folded the wake) or as the link it folded itself (a stopped
// child wakes nothing, so the chain ends on it).
func TestTheReadRouteSaysAChildEndedOnTheSupervisorsWord(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name   string
		conv   string
		noWake bool
	}{
		{"a wake followed", "discord:g1/t-child-source-wake", false},
		{"the chain ends on the child", "discord:g1/t-child-source-end", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			r, spawn := startRigWithSpawner(t)
			ctx := context.Background()
			conv := tc.conv
			origin, _, child := delegated(t, r, spawn, conv, "")
			end, note := lib.StateFailed, "executor died"
			if tc.noWake {
				// The requester's stop, completed by the supervisor: a
				// canceled child that ends wakes nothing.
				putRecord(t, r, conv, func(rec *SessionRecord) { rec.MarkCanceled(child.TaskID) })
				end, note = lib.StateCanceled, "the requester's stop, completed by the supervisor"
			}
			if err := r.g.publishSupervisorTerminal(ctx, targetPlatform, child.TaskID, child.ContextID, child.CorrelationID, end, note); err != nil {
				t.Fatal(err)
			}
			woken := func() bool {
				rec, _ := r.g.reg.Get(ctx, conv)
				for _, ref := range rec.Tasks {
					if ref.Role == taskRoleWake && ref.ParentTaskID == child.TaskID {
						return true
					}
				}
				return false
			}
			if !tc.noWake {
				// The wake on the record, so the probe folds the wake and
				// reaches the child as a chain link.
				waitFor(t, "the wake on the record", woken)
			}
			waitFor(t, "the child's end on the read route", func() bool {
				st, err := r.g.probeConversation(withChainUsage(ctx), conv, origin.TaskID)
				return err == nil && len(st.Children) == 1 && st.Children[0].Final
			})
			if tc.noWake && woken() {
				t.Fatal("a wake followed the stopped child; the probe would not fold the child itself")
			}
			st, err := r.g.probeConversation(withChainUsage(ctx), conv, origin.TaskID)
			if err != nil {
				t.Fatal(err)
			}
			if len(st.Children) != 1 || st.Children[0].TaskID != child.TaskID ||
				!st.Children[0].Final || st.Children[0].TerminalSource != TerminalFromSupervisor {
				t.Fatalf("children = %+v; want %s final on the supervisor's word", st.Children, child.TaskID)
			}
		})
	}
}
