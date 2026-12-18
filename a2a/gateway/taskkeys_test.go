package gateway

import (
	"context"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// lineKeys reads one JSON log line and returns its keys with their values.
// It fails the test when the line holds a key two times: encoding/json keeps
// the last value of a repeated key, so a plain Unmarshal cannot see one.
func lineKeys(t *testing.T, line string) map[string]any {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(line))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		t.Fatalf("not a JSON object: %q", line)
	}
	keys := map[string]any{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			t.Fatalf("read a key of %q: %v", line, err)
		}
		key := tok.(string)
		var value any
		if err := dec.Decode(&value); err != nil {
			t.Fatalf("read the value of %q in %q: %v", key, line, err)
		}
		if _, twice := keys[key]; twice {
			t.Errorf("the key %q is on the line two times: %s", key, line)
		}
		keys[key] = value
	}
	return keys
}

// taskLines reads each line of the JSON log with lineKeys, so a key that is
// on any line two times fails the test, and returns the lines whose task key
// is taskID, by message.
func taskLines(t *testing.T, logs *syncBuffer, taskID string) map[string][]map[string]any {
	t.Helper()
	out := map[string][]map[string]any{}
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		if line == "" {
			continue
		}
		keys := lineKeys(t, line)
		if keys[lib.LogKeyTask] != taskID {
			continue
		}
		msg, _ := keys["msg"].(string)
		out[msg] = append(out[msg], keys)
	}
	return out
}

// The ingress line and the terminal line of a task carry the task id and
// the correlation id that the gateway holds for it, each one time, and for a
// task that goes to a profile the profile and the tier. No line of the task
// carries another correlation id.
func TestTheIngressAndTheTerminalLineOfATaskCarryTheTaskKeysOneTime(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name                  string
		profile               bool
		addressee             string
		wantProfile, wantTier any // nil: the line has no such key
	}{
		{name: "a task to the platform agent", addressee: "platform"},
		{name: "a task to a profile", profile: true, addressee: "prod-east", wantProfile: "prod-east", wantTier: "read"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := &syncBuffer{}
			scope := filepath.Join(t.TempDir(), "scope.json")
			if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
				t.Fatal(err)
			}
			r := startRigWithLogger(t, func(c *Config) { c.ScopeFile = scope; c.Namespace = "kubeagents-system" },
				slog.New(slog.NewJSONHandler(logs, nil)))
			conv := "discord:g1/thread-task-keys"
			var origin *lib.Envelope
			if tc.profile {
				r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams, YieldToPinned: true})
				r.g.profiles.put("prod-east", &lib.AgentCard{Name: "prod-east", Parameters: clusterParams,
					ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
				r.adapter.inbox <- profileTurn(conv, "cluster", targetParams("p1", "us-east1", "prod"))
				waitFor(t, "the profile task's submission", func() bool {
					got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"prod-east.>")
					if len(got) == 1 {
						origin = got[0].env
					}
					return origin != nil
				})
			} else {
				r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "tk-1", Text: "start"}
				origin = r.awaitTask(t, tc.addressee)
			}
			exec := r.execFor(t, origin, tc.addressee)
			if err := exec.PublishStatus(context.Background(), lib.StateSubmitted, false); err != nil {
				t.Fatal(err)
			}
			if err := exec.PublishArtifact(context.Background(), lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "done"}}}); err != nil {
				t.Fatal(err)
			}
			publishTerminal(t, r, origin, lib.Party{Session: tc.addressee}, lib.TaskEventsSubject(tc.addressee, origin.TaskID), lib.StateCompleted, "")
			waitFor(t, "the terminal log line", func() bool { return len(logRecords(t, logs, "task terminal")) > 0 })

			// The correlation id that the gateway holds: its record's.
			rec := waitForRecord(t, r, conv, "the task on record", func(rec *SessionRecord) bool {
				_, ok := rec.TaskRefFor(origin.TaskID)
				return ok
			})
			ref, _ := rec.TaskRefFor(origin.TaskID)
			if ref.CorrelationID == "" {
				t.Fatalf("the record holds no correlation id for the task: %+v", ref)
			}

			lines := taskLines(t, logs, origin.TaskID)
			for _, msg := range []string{"ingress", "task terminal"} {
				if len(lines[msg]) != 1 {
					t.Fatalf("%d %q lines of the task, want one", len(lines[msg]), msg)
				}
				line := lines[msg][0]
				for key, want := range map[string]any{
					lib.LogKeyCorrelationID: ref.CorrelationID, lib.LogKeyProfile: tc.wantProfile, lib.LogKeyTier: tc.wantTier,
				} {
					if line[key] != want {
						t.Errorf("%q: %s = %v, want %v (line %v)", msg, key, line[key], want, line)
					}
				}
			}
			for msg, of := range lines {
				for _, line := range of {
					if got, has := line[lib.LogKeyCorrelationID]; has && got != ref.CorrelationID {
						t.Errorf("%q: %s = %v, want the task's %q", msg, lib.LogKeyCorrelationID, got, ref.CorrelationID)
					}
				}
			}
		})
	}
}

// The start line of a trigger run carries the task id, the trigger's name
// and origin, the profile, the tier and the run's correlation id, each one
// time.
func TestTheStartLineOfATriggerRunCarriesTheTaskKeysOneTime(t *testing.T) {
	logs := &syncBuffer{}
	tr := startTriggerRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	s := goodScheduleSubmit()
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	rec, err := tr.g.reg.Get(context.Background(), "trigger:schedule/kubeagents-system/compliance-audit")
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 || rec.TriggerRuns[0].CorrelationID == "" {
		t.Fatalf("the run's record: %+v, %v", rec, err)
	}
	const started = "trigger task started"
	waitFor(t, "the start line", func() bool { return len(logRecords(t, logs, started)) > 0 })
	lines := taskLines(t, logs, reply.TaskID)[started]
	if len(lines) != 1 {
		t.Fatalf("%d %q lines of the task, want one", len(lines), started)
	}
	for key, want := range map[string]any{
		lib.LogKeyTrigger:       s.Trigger.Name,
		lib.LogKeyTriggerOrigin: lib.TriggerOriginBuiltin,
		lib.LogKeyProfile:       "fleet-audit",
		lib.LogKeyTier:          "unattended",
		lib.LogKeyCorrelationID: rec.TriggerRuns[0].CorrelationID,
	} {
		if lines[0][key] != want {
			t.Errorf("%s = %v, want %v (line %v)", key, lines[0][key], want, lines[0])
		}
	}
}

// The terminal line of a trigger run carries the trigger's origin and name
// beside the task keys.
func TestTheTerminalLineOfATriggerRunCarriesTheTriggerKeys(t *testing.T) {
	logs := &syncBuffer{}
	tr := startTriggerRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	s := goodScheduleSubmit()
	reply := tr.submit(t, "schedule", s)
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	completeTask(t, tr.execFor(t, &origin, "fleet-audit"), "No findings.")
	const terminal = "task terminal"
	waitFor(t, "the terminal log line", func() bool { return len(logRecords(t, logs, terminal)) > 0 })
	rec, err := tr.g.reg.Get(context.Background(), "trigger:schedule/kubeagents-system/compliance-audit")
	if err != nil || rec == nil || len(rec.TriggerRuns) != 1 || rec.TriggerRuns[0].CorrelationID == "" {
		t.Fatalf("the run's record: %+v, %v", rec, err)
	}
	lines := taskLines(t, logs, reply.TaskID)[terminal]
	if len(lines) != 1 {
		t.Fatalf("%d %q lines of the task, want one", len(lines), terminal)
	}
	for key, want := range map[string]any{
		lib.LogKeyTrigger:       s.Trigger.Name,
		lib.LogKeyTriggerOrigin: lib.TriggerOriginBuiltin,
		lib.LogKeyProfile:       "fleet-audit",
		lib.LogKeyTier:          "unattended",
		lib.LogKeyCorrelationID: rec.TriggerRuns[0].CorrelationID,
	} {
		if lines[0][key] != want {
			t.Errorf("%s = %v, want %v (line %v)", key, lines[0][key], want, lines[0])
		}
	}
}

// A rating line names a rated task under the task key, with the correlation
// id that the record holds for it, and a rated post of the agent's own under
// a key of its own, with no task key and no correlationId.
func TestARatingLineNamesATaskAndAPostUnderTheirOwnKeys(t *testing.T) {
	t.Parallel()
	post := feedbackPostReportPrefix + "0123456789abcdef"
	for id, want := range map[string]string{"task-0123456789abcdef": lib.LogKeyTask, post: logKeyPost, feedbackPostAlertPrefix + "a1": logKeyPost} {
		if got := ratedLogKey(id); got != want {
			t.Errorf("ratedLogKey(%q) = %q, want %q", id, got, want)
		}
	}

	logs := &syncBuffer{}
	r := startRigWithLogger(t, withFeedbackBucket(t, 24*time.Hour), slog.New(slog.NewJSONHandler(logs, nil)))
	waitFor(t, "feedback on", func() bool { return r.g.feedback.Load() != nil })
	desk := r.g.feedback.Load()
	conv := "discord:g1/thread-rating-keys"
	origin := completeTurn(t, r, conv, "rk-1", "it is OOMKilled")
	rec := waitForRecord(t, r, conv, "the task on record", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && ref.CorrelationID != ""
	})
	ref, _ := rec.TaskRefFor(origin.TaskID)
	for _, id := range []string{origin.TaskID, post} {
		if _, err := desk.Rate(FeedbackRating{Platform: platformSlack, Backend: "discord", Rater: "1001", Conversation: conv,
			MessageID: "m-" + id, TaskID: id, Rating: FeedbackUp, Answer: "it is OOMKilled"}); err != nil {
			t.Fatal(err)
		}
	}

	var answer, rated map[string]any
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		switch keys := lineKeys(t, line); keys["msg"] {
		case "answer rated":
			answer = keys
		case "post rated":
			rated = keys
		}
	}
	if answer == nil || rated == nil {
		t.Fatalf("the rating lines: answer %v, post %v", answer, rated)
	}
	if answer[lib.LogKeyTask] != origin.TaskID || answer[lib.LogKeyCorrelationID] != ref.CorrelationID || answer[logKeyPost] != nil {
		t.Errorf("the rated answer's line = %v, want the task %s with the correlation id %s and no %s", answer, origin.TaskID, ref.CorrelationID, logKeyPost)
	}
	_, hasTask := rated[lib.LogKeyTask]
	_, hasCorrelation := rated[lib.LogKeyCorrelationID]
	if rated[logKeyPost] != post || hasTask || hasCorrelation {
		t.Errorf("the rated post's line = %v, want %s = %s with no %s and no %s", rated, logKeyPost, post, lib.LogKeyTask, lib.LogKeyCorrelationID)
	}
}

// correlationFor and correlationIn give each task of a record its own id,
// and the empty value for a task the record does not hold or whose entry has
// none. A line that takes its id through correlationAttr then has the task's
// own id, and no correlationId key at all for the empty value.
func TestTheRecordsCorrelationLookupGivesEachTaskItsOwnID(t *testing.T) {
	rec := &SessionRecord{
		Key:        "discord:g1/thread-lookup",
		ActiveTask: &ActiveTask{TaskID: "task-active", CorrelationID: "corr-active"},
		CardStop:   &CardStopRun{TaskID: "task-stop", CorrelationID: "corr-stop"},
		Tasks: []TaskRef{
			{ID: "task-one", CorrelationID: "corr-one"},
			{ID: "task-two", CorrelationID: "corr-two"},
			{ID: "task-old"}, // an entry from before the id was recorded
		},
	}
	for id, want := range map[string]string{
		"task-one": "corr-one", "task-two": "corr-two", "task-active": "corr-active", "task-stop": "corr-stop",
		"task-old": "", "task-unknown": "",
	} {
		if got := rec.correlationFor(id); got != want {
			t.Errorf("correlationFor(%s) = %q, want %q", id, got, want)
		}
	}
	for id, want := range map[string]string{"task-one": "corr-one", "task-two": "corr-two", "task-old": "", "task-active": "", "task-unknown": ""} {
		if got := correlationIn(rec.Tasks, id); got != want {
			t.Errorf("correlationIn(%s) = %q, want %q", id, got, want)
		}
	}

	// The terminal line takes the entry's id through correlationAttr.
	for id, want := range map[string]any{"task-one": "corr-one", "task-two": "corr-two", "task-old": nil, "task-unknown": nil} {
		logs := &syncBuffer{}
		g := &Gateway{log: slog.New(slog.NewJSONHandler(logs, nil))}
		g.logTaskTerminal(rec, "platform", id, lib.StateCompleted, TerminalFromExecutor, "")
		line := lineKeys(t, strings.TrimSpace(logs.String()))
		got, has := line[lib.LogKeyCorrelationID]
		if line[lib.LogKeyTask] != id || got != want || has != (want != nil) {
			t.Errorf("the terminal line of %s = %v, want %s %v (nil: no key)", id, line, lib.LogKeyCorrelationID, want)
		}
	}
}

// A new turn that trims the history publishes the turn end of an entry it
// drops, and that line carries the correlation id that the record held for
// the entry before the trim: the trimmed record no longer lists the entry.
func TestTheTurnEndLineOfATrimmedEntryCarriesItsCorrelationID(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	const conv, dropped, correlation = "discord:g1/thread-trim-keys", "task-trim-keys-0", "corr-trim-keys-0"
	rec := &SessionRecord{Key: conv, ContextID: "ctx-trim-keys", Addressee: "platform", Kind: "group", LastActivity: time.Now().UTC()}
	rec.Tasks = append(rec.Tasks, TaskRef{ID: dropped, Addressee: "platform", CorrelationID: correlation,
		SessionCredential: &SessionCredentialRef{ID: "jti-trim-keys", Expires: time.Now().Add(time.Hour).Unix()}})
	for i := 1; i < taskHistoryCap; i++ {
		rec.Tasks = append(rec.Tasks, TaskRef{ID: "task-trim-keys-" + strconv.Itoa(i), Addressee: "platform"})
	}
	if err := r.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "trim-keys-1", Text: "one more"}
	const published = "trimmed session turn end published"
	waitFor(t, "the trimmed entry's turn end line", func() bool { return len(logRecords(t, logs, published)) > 0 })
	lines := taskLines(t, logs, dropped)[published]
	if len(lines) != 1 || lines[0][lib.LogKeyCorrelationID] != correlation {
		t.Errorf("the %q lines of %s = %v, want one with %s = %s", published, dropped, lines, lib.LogKeyCorrelationID, correlation)
	}
}

// The id of a task that is not the task of the line is on the line under
// its own key, and an empty id leaves the key off the line.
func TestTheIDOfAnotherTaskHasItsOwnKeyAndAnEmptyIDHasNone(t *testing.T) {
	for id, want := range map[string]any{"task-other": "task-other", "": nil} {
		logs := &syncBuffer{}
		slog.New(slog.NewJSONHandler(logs, nil)).Info("a line", "conversation", "c-1", otherTaskAttr(id), "after", true)
		line := lineKeys(t, strings.TrimSpace(logs.String()))
		got, has := line[logKeyOtherTask]
		if got != want || has != (want != nil) || line["conversation"] != "c-1" || line["after"] != true || line[lib.LogKeyTask] != nil {
			t.Errorf("the line of id %q = %v, want %s %v (nil: no key) between its other keys", id, line, logKeyOtherTask, want)
		}
	}
}

// A line on a child's event carries the child's id as the task of the line,
// with the correlation id of the child's entry, each one time, beside the
// keys child and parent. A line that has no child task to name, and a line
// on the parent's own event, carry the parent's id and correlation id.
func TestTheLinesOfAChildTaskCarryTheTaskKeysOneTime(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, func(c *Config) { c.AskTTL = time.Minute }, slog.New(slog.NewJSONHandler(logs, nil)))
	ctx := context.Background()
	const conv, addressee = "discord:g1/thread-child-lines", "prod-east"
	parent := TaskRef{ID: "task-parent", CorrelationID: "corr-parent", Tier: "read", Addressee: addressee, Attribution: []byte(`{}`)}
	// kid is a child of the parent with its own id and correlation id.
	kid := func(name string, entry int) TaskRef {
		return TaskRef{ID: "task-" + name, CorrelationID: "corr-" + name, Role: taskRoleChild, ParentTaskID: parent.ID, BatchIndex: entry}
	}
	child, withdrawn, unsent := kid("child", 1), kid("withdrawn", 4), kid("unsent", 5)
	entry := TaskRef{BatchIndex: 2} // a batch entry that never became a task
	rec := &SessionRecord{Key: conv, Tasks: []TaskRef{parent, child}}

	// The logger of a fan-out child's end.
	recorded := child
	recorded.BatchEnd = &BatchEnd{State: lib.StateCompleted}
	r.g.batchChildEnded(ctx, rec, recorded, BatchEnd{State: lib.StateCompleted}, "")
	// The logger of a single child's wake.
	stopped := child
	stopped.Canceled = true
	r.g.wakeSession(ctx, rec, stopped, lib.StateCanceled, nil, "", "", false, false)
	// A result that a parent no longer reads: with a child, and with none.
	unread := parent
	unread.endedUnread = true
	r.g.profileParentListens(ctx, &unread, child)
	r.g.profileParentListens(ctx, &unread, TaskRef{})
	canceled := parent
	canceled.Canceled = true
	r.g.profileParentListens(ctx, &canceled, child)
	r.g.profileParentListens(ctx, &canceled, TaskRef{})
	// A result that could not be sent: of a child, of an entry with no task,
	// and the end of a withdrawn batch after its retries.
	r.g.childResultFails = func() bool { return true }
	r.g.sendChildResult(ctx, rec, parent, child, lib.StateCompleted, "done", "")
	r.g.sendChildResult(ctx, rec, parent, entry, lib.StateFailed, "", "withdrawn")
	r.g.sendWithdrawnEnd(ctx, rec, parent, withdrawn, lib.StateFailed, "", "withdrawn")
	// An ended profile task whose attribution is unreadable.
	orphaned := parent
	orphaned.Attribution = nil
	orphaned.Children = []string{"task-gone"}
	r.g.cancelOrphanedChildren(ctx, &SessionRecord{Key: conv, Tasks: []TaskRef{orphaned}}, parent.ID)
	// A parent whose index entry cannot be read.
	gone, cancel := context.WithCancel(ctx)
	cancel()
	r.g.parentEnded(gone, parent)
	// A batch child's end that was never sent, past the ask bound.
	unsent.StartedAt = time.Now().Add(-time.Hour)
	unsent.BatchEnd = &BatchEnd{State: lib.StateFailed, Unsent: true}
	stored := &SessionRecord{Key: conv + "-unsent", Tasks: []TaskRef{parent, unsent}}
	if err := r.g.reg.Put(ctx, stored); err != nil {
		t.Fatal(err)
	}
	r.g.boundAskCopyAt(ctx, stored, time.Now())
	// A refusal for a profile parent that still reads: sent or not, the line is the parent's.
	if err := r.g.reg.IndexTask(ctx, parent.ID, conv); err != nil {
		t.Fatal(err)
	}
	r.g.tellProfileParentNoChild(ctx, rec, addressee, parent.ID, "refused", 1, false, false)

	const (
		alreadyRecorded = "fan-out child's end was already recorded"
		noWake          = "no wake: the child was stopped by its requester"
		parentEnded     = "child result not delivered: the parent has ended (its terminal is on the stream, not yet handled)"
		parentCanceled  = "child result not delivered: the parent is cancelled or has ended"
		notDelivered    = "child result not delivered"
		endNotDelivered = "a withdrawn batch's end was not delivered after retries; the parent's deadline bounds its wait"
		noAttribution   = "an ended profile task's attribution is unreadable; its children's cancels carry no authority, their stop records still go"
		indexUnreadable = "parent task index unreadable"
		endDropped      = "a batch child's end was never sent to its profile parent and is dropped at the ask bound; the parent's deadline bounds its wait"
		refusalSent     = "delegation refusal delivered to its parent"
		refusalNotSent  = "delegation refusal not delivered to its parent"
	)
	// Each line of the task with this message has the task's own correlation
	// id, and the count of such lines is the wanted one.
	for _, want := range []struct {
		of    TaskRef
		msg   string
		lines int
	}{
		{child, alreadyRecorded, 1}, {child, noWake, 1}, {child, parentEnded, 1}, {child, parentCanceled, 1}, {child, notDelivered, 1},
		{withdrawn, notDelivered, kvRetryAttempts}, {withdrawn, endNotDelivered, 1}, {unsent, endDropped, 1},
		{parent, parentEnded, 1}, {parent, parentCanceled, 1}, {parent, notDelivered, 1}, {parent, noAttribution, 1}, {parent, indexUnreadable, 1},
	} {
		lines := taskLines(t, logs, want.of.ID)[want.msg]
		if len(lines) != want.lines {
			t.Errorf("%d lines %q of %s, want %d: %v", len(lines), want.msg, want.of.ID, want.lines, lines)
		}
		for _, line := range lines {
			if line[lib.LogKeyCorrelationID] != want.of.CorrelationID {
				t.Errorf("%q of %s: correlationId = %v, want %s (line %v)", want.msg, want.of.ID, line[lib.LogKeyCorrelationID], want.of.CorrelationID, line)
			}
			// The relation keys stay: a child's line names the child under
			// child too, and a line with no child task has that key with no id.
			if wantChild := map[bool]string{true: want.of.ID, false: ""}[want.of.Role == taskRoleChild]; line["child"] != nil && line["child"] != wantChild {
				t.Errorf("%q of %s: child = %v, want %q (line %v)", want.msg, want.of.ID, line["child"], wantChild, line)
			}
		}
	}
	ofParent := taskLines(t, logs, parent.ID)
	refusal := append(ofParent[refusalSent], ofParent[refusalNotSent]...)
	if len(refusal) != 1 || refusal[0][lib.LogKeyCorrelationID] != parent.CorrelationID || refusal[0]["parent"] != parent.ID {
		t.Errorf("the refusal's line of the parent: %v, want one with the parent's keys", refusal)
	}
}

// The line of an acknowledgement edit that does not land carries the id of
// the task whose line it is and the correlation id that its caller holds for
// the task, each one time.
func TestTheLineOfAFailedAcknowledgementEditCarriesTheTaskKeysOneTime(t *testing.T) {
	t.Parallel()
	logs := &syncBuffer{}
	r := startRigWithLogger(t, nil, slog.New(slog.NewJSONHandler(logs, nil)))
	const conv, taskID, correlation = "discord:g1/thread-ack-keys", "task-ack-keys", "corr-ack-keys"
	r.adapter.mu.Lock()
	r.adapter.failEdits = 1
	r.adapter.mu.Unlock()
	if r.g.answerOnLine(conv, "line-1", OutMessage{Text: "acknowledged"}, taskID, correlation) {
		t.Fatal("the edit landed; the test needs one that fails")
	}
	const failed = "editing the acknowledgement onto the task's line failed; posting it"
	lines := taskLines(t, logs, taskID)[failed]
	if len(lines) != 1 || lines[0][lib.LogKeyCorrelationID] != correlation || lines[0]["conversation"] != conv {
		t.Errorf("the %q lines of %s = %v, want one with %s = %s", failed, taskID, lines, lib.LogKeyCorrelationID, correlation)
	}
}

// logCall is one place of the package's source that passes log keys: a line
// (Info, Warn, Error, Debug, Log), a logger made with With, a []any list of
// keys and values, or an append to such a list.
type logCall struct {
	fn     string   // the function that holds the call, also for a call in a closure of it
	name   string   // "<file>: <function>: <message>", or With, list, append for the message
	onLog  bool     // a line on a variable named log: a logger handed down
	spread bool     // a line that takes its keys as a list: keys...
	keys   []string // as the source names them: lib.LogKeyTask, ratedLogKey(), correlationAttr(), otherTaskAttr(), or a literal with its quotes
	// The source of the value of each correlationAttr of the call: the
	// function of a call, the root identifier of a field, the name of a
	// variable, or a literal with its quotes.
	correlations []string
	pos          string
}

// has reports whether the call passes key.
func (c logCall) has(key string) bool { return slices.Contains(c.keys, key) }

// logCalls reads the package's non-test source and returns its logCalls,
// and the position of each use of lib.LogKeyCorrelationID outside
// correlationAttr. A call of correlationAttr or of otherTaskAttr among keys
// and values is one argument, the attribute, named by its function.
func logCalls(t *testing.T) (calls []logCall, plain []string) {
	t.Helper()
	entries, err := os.ReadDir(".")
	if err != nil {
		t.Fatal(err)
	}
	// called is the name of the function that expr calls, or "".
	called := func(expr ast.Expr) string {
		call, ok := expr.(*ast.CallExpr)
		if !ok {
			return ""
		}
		switch fn := call.Fun.(type) {
		case *ast.Ident:
			return fn.Name
		case *ast.SelectorExpr:
			return fn.Sel.Name
		}
		return ""
	}
	name := func(arg ast.Expr) string {
		switch k := arg.(type) {
		case *ast.BasicLit:
			return k.Value
		case *ast.Ident:
			return k.Name
		case *ast.SelectorExpr:
			if pkg, ok := k.X.(*ast.Ident); ok {
				return pkg.Name + "." + k.Sel.Name
			}
		case *ast.CallExpr:
			if fn := called(k); fn != "" {
				return fn + "()"
			}
		}
		return ""
	}
	// source is where a correlationId value comes from.
	source := func(value ast.Expr) string {
		for {
			switch v := value.(type) {
			case *ast.BasicLit:
				return v.Value
			case *ast.Ident:
				return v.Name
			case *ast.CallExpr:
				return called(v) + "()"
			case *ast.SelectorExpr:
				value = v.X
			case *ast.IndexExpr:
				value = v.X
			default:
				return ""
			}
		}
	}
	// pairs reads args from first on as keys and values into c.
	pairs := func(c *logCall, args []ast.Expr, first int) {
		for i := first; i < len(args); i += 2 {
			c.keys = append(c.keys, name(args[i]))
			switch called(args[i]) {
			case "correlationAttr":
				c.correlations = append(c.correlations, source(args[i].(*ast.CallExpr).Args[0]))
				i-- // an attribute is one argument, not a key and a value
			case "otherTaskAttr":
				i--
			}
		}
	}
	fset := token.NewFileSet()
	for _, entry := range entries {
		file := entry.Name()
		if !strings.HasSuffix(file, ".go") || strings.HasSuffix(file, "_test.go") {
			continue
		}
		parsed, err := parser.ParseFile(fset, file, nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		for _, decl := range parsed.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok || fn.Name.Name != "correlationAttr" {
				ast.Inspect(decl, func(n ast.Node) bool {
					if sel, ok := n.(*ast.SelectorExpr); ok && name(sel) == "lib.LogKeyCorrelationID" {
						plain = append(plain, fset.Position(sel.Pos()).String())
					}
					return true
				})
			}
			if !ok {
				continue
			}
			in := file + ": " + fn.Name.Name + ": "
			ast.Inspect(fn, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.CompositeLit:
					if list, ok := x.Type.(*ast.ArrayType); ok && name(list.Elt) == "any" {
						c := logCall{fn: fn.Name.Name, name: in + "list", pos: fset.Position(x.Pos()).String()}
						pairs(&c, x.Elts, 0)
						calls = append(calls, c)
					}
				case *ast.CallExpr:
					c := logCall{fn: fn.Name.Name, pos: fset.Position(x.Pos()).String()}
					if name(x.Fun) == "append" {
						c.name = in + "append"
						pairs(&c, x.Args, 1)
						calls = append(calls, c)
						return true
					}
					sel, ok := x.Fun.(*ast.SelectorExpr)
					if !ok {
						return true
					}
					msgAt := 0
					switch sel.Sel.Name {
					case "Info", "Warn", "Error", "Debug":
					case "Log": // Log(ctx, level, msg, keys...)
						msgAt = 2
					case "With":
						c.name = in + "With"
						pairs(&c, x.Args, 0)
						calls = append(calls, c)
						return true
					default:
						return true
					}
					if len(x.Args) <= msgAt {
						return true
					}
					pairs(&c, x.Args, msgAt+1)
					if recv, ok := sel.X.(*ast.Ident); ok && recv.Name == "log" {
						c.onLog = true
					}
					c.spread = x.Ellipsis.IsValid()
					// A line is named by its message: a string literal, or the constant that holds it.
					msg := name(x.Args[msgAt])
					if lit, ok := x.Args[msgAt].(*ast.BasicLit); ok && lit.Kind == token.STRING {
						msg, _ = strconv.Unquote(lit.Value)
					}
					if msg != "" {
						c.name = in + msg
					}
					calls = append(calls, c)
				}
				return true
			})
		}
	}
	return calls, plain
}

// The task keys of the gateway's log lines have one name each, the lines of
// a task that carry no correlationId are a closed list, and so are the
// sources of a correlationId value:
//
//   - no line, logger or list names the task id or the correlationId by a
//     string literal (the old key "taskId" too), so the lists below see each
//     one;
//   - the correlationId reaches a line through correlationAttr alone, which
//     leaves the key off when the gateway holds no id: no line, logger or
//     list passes lib.LogKeyCorrelationID itself, and the constant has no
//     use outside correlationAttr;
//   - a line on a logger handed down (a variable named log, made with With
//     for the task that delegates or for a child) passes neither the task
//     key nor a correlationAttr: the JSON handler would write a key of the
//     logger a second time;
//   - each line, logger and list that passes the task id has a
//     correlationAttr among its arguments, but for the closed list of lines.
//     The task id is lib.LogKeyTask, or a call of ratedLogKey, which gives
//     that key for a rated task (and a key of its own for a rated post). A
//     new line of a task gets the id from the record, the run or its caller;
//     a line that cannot is added here with its reason;
//   - the argument of a correlationAttr comes from the gateway's own
//     records: the closed list of sources. The rule reads names: it sees a
//     new source (an envelope, a request body) by its identifier or its
//     function, and a literal; it does not follow a parameter to its callers;
//   - each line, logger and list that names a child or a parent of a task
//     (the keys "child" and "parent") passes the task id too, but for the
//     closed list of lists. The rule reads the keys of each line, of each
//     With and of each list by itself. It does not see a line on a logger
//     handed down (a variable named log), also when the With of that logger
//     names no task, and it does not see a pair that a helper function
//     gets as its arguments;
//   - each line of the functions that the test names (each one works on one
//     task: it delegates for it, starts, steers, cancels, stops, heals or
//     wakes it, or writes a notice on its line) passes the task id, but for
//     the closed list of lines, and each logger that such a function makes
//     with With passes it too. A line of such a function with a message
//     that is no string literal and no constant, which the closed list
//     cannot name, fails the test when it passes no task id. The rule does
//     not read a line on a logger handed down (a variable named log), and a
//     line that takes its keys as a list (keys...). The names are a list of
//     this test, not each function of the package that holds a task id;
//   - the lines of other functions that the design lists with no task id
//     are in the source under their names, and pass no task id. The test
//     does not see a new line of those functions.
func TestTheTaskKeysOfTheGatewaysLinesAreNamedAndTheLinesWithNoCorrelationIDAreAClosedList(t *testing.T) {
	const task, rated, correlation = "lib.LogKeyTask", "ratedLogKey()", "correlationAttr()"
	wantSources := []string{
		// The id that the function minted for the task (startTaskWith, a
		// card stop), or a parameter that each caller fills from a source of
		// this list.
		"correlationID",
		// handleTriggerStop: the entry's id, and the run's when the entry has none.
		"correlation",
		// An entry of the conversation's record (TaskRef), also rec.Tasks[i].
		"ref", "parent", "kid", "k", "fresh", "child", "rec",
		// The record's active task (ActiveTask).
		"active", "cur",
		// A trigger run or a card-stop run of the record.
		"run",
		// A task that a dead session pod may owe a terminal for (sweptTask):
		// the record's active task, or the annotation that the gateway
		// wrote on the pod at spawn.
		"t",
		// The record's lookups (registry.go).
		"correlationFor()", "correlationIn()",
	}
	wantLines := []string{
		// The read of the conversation's record failed, so no record says the id.
		"cardstop.go: cardStopTimedOut: card stop timeout: session record unavailable",
		"session_credential_fetch.go: handleSessionCredentialAsk: session credential ask refused: the conversation could not be read",
		// The lookup of the task's conversation failed, so no record is read.
		"relay.go: relayItemIn: task index lookup failed",
		"relay.go: sessionForTask: task index lookup failed",
		// The conversation's record is gone (retired past its TTL).
		"relay.go: relayBatch: relay: task index cleanup failed",
		// The site holds one inbound event and no record. The correlation id
		// of an inbound envelope is the sender's word and is never logged as
		// the task's.
		"relay.go: giveBackAfter: relay: give-back failed",
		"relay.go: settle: relay: ack failed; left for the stop's give-back",
		"relay.go: settle: relay: ack failed; trying again",
		// A note on a rating: the site reads no session record, and the kept
		// rating holds no correlation id.
		"feedback.go: Note: answer feedback note kept",
		// A proposal: Propose gets the task id and the conversation's key
		// from its caller and reads no session record.
		"confirm.go: Propose: proposal recorded",
		// A trigger run's mint loop: the run's correlation id is minted with
		// the run, after its grant.
		"trigger_ingress.go: handleTriggerSubmit: trigger attempt write failed",
		"trigger_ingress.go: handleTriggerSubmit: trigger attempt write failed",
		"trigger_ingress.go: handleTriggerSubmit: trigger task capability mint failed",
		"trigger_ingress.go: handleTriggerSubmit: trigger task grant already minted by an unrecorded attempt; minting the next",
		// The doors' own loggers: an adapter reads the gateway's records only
		// through the calls the gateway hands it, and none returns the id.
		"door_recovery.go: recoverTask: the A2A door could not look up a task it doesn't hold",
		"door_recovery.go: recoverTask: the A2A door could not read a task it doesn't hold",
		"inject.go: answerDuplicate: inject: duplicate message id answered from the first submission",
		"inject_recovery.go: recoverConversation: inject: could not read a task of a conversation the door doesn't hold",
		// The chat adapters' rating lines (their key is ratedLogKey's): a
		// rating comes after its task's end, from a button that carries the
		// rated id alone, and the adapter holds no record.
		"gchat_feedback.go: askForNote: gchat: posting the note card failed; the 👎 is kept without a note",
		"gchat_feedback.go: askForNote: gchat: the rater has no user name; no note card is posted",
		"gchat_feedback.go: feedbackClick: gchat: recording a rating failed",
		"gchat_feedback.go: feedbackClick: gchatRatingSuperseded",
		"gchat_feedback.go: feedbackNoteClick: gchat: a note Send carried no inputs; the 👎 is kept without a note",
		"gchat_feedback.go: feedbackNoteClick: gchat: keeping a feedback note failed; the card stays",
		"slack_feedback.go: feedbackClick: slack: recording a rating failed",
		"slack_feedback.go: feedbackNote: slack: keeping a feedback note failed",
		"teams_feedback.go: rate: teams answer rating note was not kept",
		"teams_feedback.go: rate: teams answer rating was not kept",
	}

	// A line, a logger or a list that names a child or a parent of a task
	// and passes no task id. Each one is a list of a line on the logger of
	// the task that delegates, which has the task id.
	wantRelationOnly := []string{
		"delegation.go: handleDelegateRequest: append",
		"delegation.go: handleDelegateRequest: list",
		"delegation.go: mintBatch: list",
	}

	// Functions that work on one task and hold its id. The list is the
	// functions that a read of the gateway's lines for a task found; it is
	// not each such function of the package.
	taskFuncs := []string{
		// A delegation of the task, and the mint and the withdrawal of its batch.
		"handleDelegateRequest", "mintBatch", "withdrawCutShortBatch",
		// The start, the steer and the cancel of a task.
		"startTaskWith", "steerTask", "cancelTaskVoiced",
		// The start and the end of a card stop's control task.
		"stopCardsAs", "cardStopTimedOut", "expireCardStop",
		// The heal of the task that holds the conversation, and of its batch.
		"healActiveTask", "healFanOut", "healProfileBatch", "healBatchChild",
		// The end of a child, and the wake that it starts.
		"batchChildEnded", "wakeBatch", "wakeSession", "wakeParent", "startWake",
		// A write on the task's line in the chat, and the count for its
		// busy notice.
		"answerOnLine", "noticeChildWaiting", "noticeProfileFull", "noticeNoFirstEvent", "tellRefusedOnLine", "fixedRouteAhead",
	}
	// The lines of those functions that pass no task id.
	wantNoTask := []string{
		// The turn is refused before the gateway records or publishes its
		// task.
		"gateway.go: startTaskWith: session turn refused: the thread's authors are at different tiers",
		// The write after the heal of the tasks that a stop cancelled: it
		// is for each of them, before the task that holds the conversation
		// is read.
		"gateway.go: healActiveTask: healed record write failed",
	}
	// The lines of other functions that the design lists with no task id
	// (docs/designs/profile-pod-telemetry.md, "The task keys").
	wantOfNoOneTask := []string{
		// A turn is refused before a task exists for it.
		"gateway.go: refused: session turn refused: the thread's authors are at different tiers",
		"gateway.go: routeTurn: profile task refused",
		// A board press of a chat adapter is for each task of its row: the
		// ids are under the key "tasks".
		"gchat_board.go: runBoardTap: gchat: board tap",
		"slack_board.go: runBoardTap: slack: board tap",
		"teams_board.go: runBoardPress: teams: board press",
		// The relay's lines for a batch of events of one conversation,
		// which can hold events of more than one task: the key is "session".
		"relay.go: relayBatch: relay: record changed since the batch read it; the newer record kept, this batch's changes to it not stored",
		"relay.go: relayBatch: relay: record write fenced by a newer term; batch given back",
		"relay.go: relayBatch: relay: session record retired; dropping batch",
		"relay.go: relayBatch: relay: session record unavailable; giving the batch back",
		"relay.go: relayBatch: relay: session record write failed",
		"relay.go: relayBatch: relay: stop drain timed out; batch left for the next gateway",
		"relay.go: relayBatch: relay: stop drain timed out; batch left for the next gateway",
	}

	calls, plain := logCalls(t)
	for _, pos := range plain {
		t.Errorf("%s: lib.LogKeyCorrelationID is used outside correlationAttr; a line takes its correlationId through correlationAttr", pos)
	}
	var gotLines, gotSources, gotRelationOnly, gotNoTask, gotOfNoOneTask []string
	for _, c := range calls {
		// A name is "<file>: <function>: <message>"; With, list and append
		// in the place of the message are no line, and a line whose message
		// the reader cannot name has no name.
		if !c.has(task) && !c.has(rated) {
			inTaskFunc := slices.Contains(taskFuncs, c.fn)
			switch parts := strings.SplitN(c.name, ": ", 3); {
			case len(parts) == 3 && parts[2] == "With":
				if inTaskFunc {
					t.Errorf("%s: a logger of a function that works on one task has no task id", c.pos)
				}
			case len(parts) == 3 && (parts[2] == "list" || parts[2] == "append"):
			case c.name == "":
				if inTaskFunc && !c.onLog && !c.spread {
					t.Errorf("%s: a line of a function that works on one task passes no task id, and its message is no string literal and no constant; the closed list cannot name it", c.pos)
				}
			default:
				if inTaskFunc && !c.onLog && !c.spread {
					gotNoTask = append(gotNoTask, c.name)
				}
				if slices.Contains(wantOfNoOneTask, c.name) {
					gotOfNoOneTask = append(gotOfNoOneTask, c.name)
				}
			}
		}
		if (c.has(`"child"`) || c.has(`"parent"`)) && !c.onLog && !c.has(task) {
			gotRelationOnly = append(gotRelationOnly, c.name)
		}
		for _, literal := range []string{`"task"`, `"taskId"`, `"correlationId"`} {
			if c.has(literal) {
				t.Errorf("%s: the key %s is a string literal; use the constant of lib", c.pos, literal)
			}
		}
		ofTask := c.has(task) || c.has(rated)
		if c.onLog && (ofTask || c.has(correlation)) {
			t.Errorf("%s: a line on a logger handed down passes a task key, which the logger may have already", c.pos)
		}
		for _, from := range c.correlations {
			if strings.HasPrefix(from, `"`) || from == "" {
				t.Errorf("%s: the argument of correlationAttr is a literal or an expression the rule cannot name (%q); it comes from a record of the gateway", c.pos, from)
				continue
			}
			if !slices.Contains(gotSources, from) {
				gotSources = append(gotSources, from)
			}
		}
		if !ofTask || c.has(correlation) {
			continue
		}
		if c.name == "" {
			t.Errorf("%s: a line that passes the task id has a message that is no string literal and no constant; the closed list cannot name it", c.pos)
			continue
		}
		gotLines = append(gotLines, c.name)
	}
	slices.Sort(gotLines)
	slices.Sort(wantLines)
	if !slices.Equal(gotLines, wantLines) {
		t.Errorf("places that pass the task id with no correlationId:\n got %q\nwant %q", gotLines, wantLines)
	}
	slices.Sort(gotSources)
	slices.Sort(wantSources)
	if !slices.Equal(gotSources, wantSources) {
		t.Errorf("sources of a correlationId value:\n got %q\nwant %q", gotSources, wantSources)
	}
	slices.Sort(gotRelationOnly)
	slices.Sort(wantRelationOnly)
	if !slices.Equal(gotRelationOnly, wantRelationOnly) {
		t.Errorf("places that name a child or a parent and pass no task id:\n got %q\nwant %q", gotRelationOnly, wantRelationOnly)
	}
	slices.Sort(gotNoTask)
	slices.Sort(wantNoTask)
	if !slices.Equal(gotNoTask, wantNoTask) {
		t.Errorf("lines of a function that works on one task that pass no task id:\n got %q\nwant %q", gotNoTask, wantNoTask)
	}
	slices.Sort(gotOfNoOneTask)
	slices.Sort(wantOfNoOneTask)
	if !slices.Equal(gotOfNoOneTask, wantOfNoOneTask) {
		t.Errorf("lines that the design lists with no task id, as the source has them with no task id:\n got %q\nwant %q", gotOfNoOneTask, wantOfNoOneTask)
	}
}
