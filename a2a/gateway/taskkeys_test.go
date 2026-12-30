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

// A place that holds the task id of its line only on a condition passes it
// through taskAttr, and a rated id through ratedAttr: the id is on the line
// under the task key, or under the key of a post for a rated post, and an
// empty id leaves the key off the line.
func TestTheTaskAttributesLeaveTheKeyOffForAnEmptyID(t *testing.T) {
	post := feedbackPostReportPrefix + "0123456789abcdef"
	for _, tc := range []struct {
		attr      slog.Attr
		key, want string // want "": the line has no key more
	}{
		{taskAttr("task-1"), lib.LogKeyTask, "task-1"}, {taskAttr(""), lib.LogKeyTask, ""},
		{ratedAttr("task-1"), lib.LogKeyTask, "task-1"}, {ratedAttr(post), logKeyPost, post}, {ratedAttr(""), logKeyPost, ""},
	} {
		logs := &syncBuffer{}
		slog.New(slog.NewJSONHandler(logs, nil)).Info("a line", "conversation", "c-1", tc.attr, "after", true)
		line := lineKeys(t, strings.TrimSpace(logs.String()))
		// time, level, msg, conversation and after, and the key of the id.
		wantKeys := 5
		if tc.want != "" {
			wantKeys++
		}
		if got, has := line[tc.key]; has != (tc.want != "") || (has && got != tc.want) || len(line) != wantKeys || line["after"] != true {
			t.Errorf("the line of %v = %v, want %s %q (empty: no key) between its other keys", tc.attr, line, tc.key, tc.want)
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

// The line of a card stop answer whose edit does not land carries the id of
// the control task and the correlation id that the gateway minted for it,
// each one time, from each caller of answerCardStop: the control that cannot
// start, its terminal, and its bound.
func TestTheLineOfAFailedCardStopAnswerEditCarriesTheTaskKeysOneTime(t *testing.T) {
	t.Parallel()
	const started, failed = "card stop", "card stop answer edit failed; posting it"
	failNextEdit := func(r *rig) {
		r.adapter.mu.Lock()
		r.adapter.failEdits = 1
		r.adapter.mu.Unlock()
	}
	for _, tc := range []struct {
		name    string
		timeout time.Duration // the bound of the control; 0 is the default
		// stop sends the stop on conv and brings the answer whose edit fails.
		stop func(t *testing.T, r *rig, conv string)
	}{
		{name: "the control cannot start", stop: func(t *testing.T, r *rig, conv string) {
			deleteTasksStream(t, r.url)
			failNextEdit(r)
			sayStop(r, conv, "keys-stop")
		}},
		{name: "the terminal of the control", stop: func(t *testing.T, r *rig, conv string) {
			sayStop(r, conv, "keys-stop")
			control := awaitSubmission(t, r, "platform", 1)
			waitFor(t, "the placeholder", shown(r, cardStopPlaceholder))
			failNextEdit(r)
			answerControl(t, r, control, &lib.CardStopResult{Stopped: []lib.CardStopCard{{ID: "t_1", Title: "a"}}})
		}},
		{name: "the bound of the control", timeout: time.Second, stop: func(t *testing.T, r *rig, conv string) {
			failNextEdit(r)
			sayStop(r, conv, "keys-stop")
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			logs := &syncBuffer{}
			r := startRigWithLogger(t, func(c *Config) {
				c.CardStop = true
				c.CardStopTimeout = tc.timeout
			}, slog.New(slog.NewJSONHandler(logs, nil)))
			conv := "discord:g1/thread-cardstop-keys-" + strings.ReplaceAll(tc.name, " ", "-")
			ranATurn(t, r, conv)
			tc.stop(t, r, conv)
			waitFor(t, "the line of the failed edit", func() bool { return strings.Contains(logs.String(), failed) })
			byMsg := map[string][]map[string]any{}
			for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
				keys := lineKeys(t, line)
				msg, _ := keys["msg"].(string)
				byMsg[msg] = append(byMsg[msg], keys)
			}
			if len(byMsg[started]) != 1 || len(byMsg[failed]) != 1 {
				t.Fatalf("%d %q lines and %d %q lines, want one of each", len(byMsg[started]), started, len(byMsg[failed]), failed)
			}
			control, line := byMsg[started][0], byMsg[failed][0]
			for _, key := range []string{lib.LogKeyTask, lib.LogKeyCorrelationID} {
				if id, _ := control[key].(string); id == "" || line[key] != id {
					t.Errorf("%s of the %q line = %v, want the control's (%q)", key, failed, line[key], id)
				}
			}
			if line["conversation"] != conv {
				t.Errorf("conversation of the %q line = %v, want %s", failed, line["conversation"], conv)
			}
		})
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
	keys   []string // as the source names them: lib.LogKeyTask, ratedLogKey(), correlationAttr(), otherTaskAttr(), or a literal with its quotes; taskAttr() is lib.LogKeyTask, and ratedAttr() is ratedLogKey()
	// The function names a task id: its source has an identifier taskID, or a
	// field or a method TaskID (x.TaskID, or the key TaskID of a struct
	// literal).
	namesTaskID bool
	// The list of a line that takes its keys as a list passes the task id:
	// the list is a []any literal with the task id, a variable of the
	// function whose values are such literals and appends to itself, or an
	// append to one of them.
	listHasTask bool
	// The source of the value of each correlationAttr of the call: the
	// function of a call, the root identifier of a field, the name of a
	// variable, or a literal with its quotes.
	correlations []string
	pos          string
}

// has reports whether the call passes key.
func (c logCall) has(key string) bool { return slices.Contains(c.keys, key) }

// logCalls reads the non-test Go source of dir (the package's own is ".")
// and returns its logCalls, and the position of each use of
// lib.LogKeyCorrelationID outside correlationAttr. A call of correlationAttr
// or of otherTaskAttr among keys and values is one argument, the attribute,
// named by its function. A call of taskAttr or of ratedAttr is one argument
// too, named by its key: lib.LogKeyTask, ratedLogKey().
//
// faults is each place that the read finds where a logger in a variable
// named log, in a function that names a task id, can come from another
// source than a With that passes the task id: an assignment or a var
// declaration of log with another value or with none of its own (no value,
// or more names than values), a range clause or a parameter of a
// function literal with the name log, and a call that hands a parameter
// named log of such a function another value than a variable named log (of a
// function that names a task id, or one that the caller makes only with such
// a With). It is also each line of such a function in a form that the reader
// does not name as a line (InfoContext, WarnContext, ErrorContext,
// DebugContext, LogAttrs). The read is by name: a function is its name, with
// no receiver.
//
// held is the names of more functions that the read holds in the same way,
// with each of these faults: a function that works on one task under a name
// that is no taskID. A list parameter named logArgs is held for each function: each
// call hands it a list that has the task id (a []any literal with it, a
// variable of such literals, an append to one), or the caller's own
// parameter logArgs, and a call with another list is a fault.
func logCalls(t *testing.T, dir string, held []string) (calls []logCall, plain, faults []string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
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
			case "taskAttr":
				// The task id under lib.LogKeyTask, left off for an empty id.
				c.keys[len(c.keys)-1] = "lib.LogKeyTask"
				i--
			case "ratedAttr":
				// The rated id under the key of ratedLogKey, left off for an empty id.
				c.keys[len(c.keys)-1] = "ratedLogKey()"
				i--
			}
		}
	}
	isAnyList := func(lit *ast.CompositeLit) bool {
		list, ok := lit.Type.(*ast.ArrayType)
		return ok && name(list.Elt) == "any"
	}
	// litHasTask reports whether a []any literal of keys and values passes the task id.
	litHasTask := func(lit *ast.CompositeLit) bool {
		var c logCall
		pairs(&c, lit.Elts, 0)
		return c.has("lib.LogKeyTask") || c.has("ratedLogKey()")
	}
	fset := token.NewFileSet()
	sources := map[string]*ast.File{}
	// namesTaskID is the functions whose source has an identifier taskID, or
	// a field or a method TaskID. logParams is the place of the parameter
	// named log of each such function that has one, and of each function of
	// held; heldLog is those functions. listParams is the place of the
	// parameter named logArgs of each function that has one.
	namesTaskID := map[*ast.FuncDecl]bool{}
	logParams := map[string][]int{}
	heldLog := map[*ast.FuncDecl]bool{}
	listParams := map[string][]int{}
	for _, entry := range entries {
		file := entry.Name()
		if !strings.HasSuffix(file, ".go") || strings.HasSuffix(file, "_test.go") {
			continue
		}
		parsed, err := parser.ParseFile(fset, filepath.Join(dir, file), nil, 0)
		if err != nil {
			t.Fatal(err)
		}
		sources[file] = parsed
		for _, decl := range parsed.Decls {
			fn, ok := decl.(*ast.FuncDecl)
			if !ok {
				continue
			}
			ast.Inspect(fn, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.Ident:
					namesTaskID[fn] = namesTaskID[fn] || x.Name == "taskID"
				case *ast.SelectorExpr:
					namesTaskID[fn] = namesTaskID[fn] || x.Sel.Name == "TaskID"
				case *ast.KeyValueExpr:
					namesTaskID[fn] = namesTaskID[fn] || name(x.Key) == "TaskID"
				}
				return true
			})
			at := 0
			for _, field := range fn.Type.Params.List {
				for _, param := range field.Names {
					if param.Name == "log" && (namesTaskID[fn] || slices.Contains(held, fn.Name.Name)) {
						logParams[fn.Name.Name] = append(logParams[fn.Name.Name], at)
						heldLog[fn] = true
					}
					if param.Name == "logArgs" {
						listParams[fn.Name.Name] = append(listParams[fn.Name.Name], at)
					}
					at++
				}
				if len(field.Names) == 0 {
					at++
				}
			}
		}
	}
	files := make([]string, 0, len(sources))
	for file := range sources {
		files = append(files, file)
	}
	slices.Sort(files)
	for _, file := range files {
		parsed := sources[file]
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
			// The variables of the function whose values are []any literals
			// that pass the task id, and appends to the variable itself. A
			// variable is its name: the read does not know a second variable
			// of the same name in a closure. A name that gets a value that
			// the function does not write is no such variable: a parameter or
			// a result of the function or of a function literal, a range
			// variable, and a var declaration with no value of its own.
			taskLists := map[string]bool{}
			// Whether the function makes a logger in a variable named log,
			// and each value of that variable is a With that passes the task id.
			makesLog, logHasTask := false, true
			// Whether the function has a parameter named logArgs and gives
			// that name no other value than an append to itself: the list
			// that each call hands it has the task id. It is false when a
			// result, a range clause or a function literal has that name too.
			ownList := false
			// notFilled marks a name that gets a value that the function
			// does not write: it is no list with the task id, the name log
			// is no logger that the function makes only with such a With,
			// and the name logArgs is not the list of the function's callers.
			notFilled := func(v string) {
				taskLists[v] = false
				if v == "log" {
					logHasTask = false
				}
				if v == "logArgs" {
					ownList = false
				}
			}
			// declared marks each name of the parameters or of the results
			// of a signature.
			declared := func(fields *ast.FieldList) {
				if fields == nil {
					return
				}
				for _, field := range fields.List {
					for _, v := range field.Names {
						notFilled(v.Name)
					}
				}
			}
			declared(fn.Type.Params)
			for _, field := range fn.Type.Params.List {
				for _, param := range field.Names {
					ownList = ownList || param.Name == "logArgs"
				}
			}
			declared(fn.Type.Results)
			fault := func(at token.Pos, what string) {
				if namesTaskID[fn] || slices.Contains(held, fn.Name.Name) {
					faults = append(faults, fset.Position(at).String()+": "+what)
				}
			}
			// assign reads one value that the variable v of the function gets.
			assign := func(at token.Pos, v string, value ast.Expr) {
				if v == "log" {
					var with logCall
					if called(value) == "With" {
						pairs(&with, value.(*ast.CallExpr).Args, 0)
					}
					makesLog = true
					if !with.has("lib.LogKeyTask") && !with.has("ratedLogKey()") {
						logHasTask = false
						fault(at, "a variable named log gets a value that is no call of With with the task id; a line on it has the keys of its logger alone")
					}
				}
				lit, isLit := value.(*ast.CompositeLit)
				call, isCall := value.(*ast.CallExpr)
				switch all, seen := taskLists[v]; {
				case isLit && isAnyList(lit):
					taskLists[v] = litHasTask(lit) && (all || !seen)
				case isCall && name(call.Fun) == "append" && len(call.Args) > 0 && name(call.Args[0]) == v:
					// An append to the variable itself keeps its keys.
				default:
					taskLists[v] = false
				}
				if v == "logArgs" && !(isCall && name(call.Fun) == "append" && len(call.Args) > 0 && name(call.Args[0]) == v) {
					ownList = false
				}
			}
			ast.Inspect(fn, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.AssignStmt:
					for i, lhs := range x.Lhs {
						var value ast.Expr
						if len(x.Rhs) == len(x.Lhs) {
							value = x.Rhs[i]
						}
						if v, ok := lhs.(*ast.Ident); ok {
							assign(x.Pos(), v.Name, value)
						}
					}
				case *ast.ValueSpec:
					for i, v := range x.Names {
						var value ast.Expr
						if len(x.Values) == len(x.Names) {
							value = x.Values[i]
						}
						assign(v.Pos(), v.Name, value)
					}
				case *ast.RangeStmt:
					for _, bound := range []ast.Expr{x.Key, x.Value} {
						if v, ok := bound.(*ast.Ident); ok {
							notFilled(v.Name)
						}
					}
					if name(x.Key) == "log" || name(x.Value) == "log" {
						fault(x.Pos(), "a range clause makes a variable named log; the rule does not read its logger")
					}
				case *ast.FuncLit:
					declared(x.Type.Params)
					declared(x.Type.Results)
					for _, field := range x.Type.Params.List {
						for _, param := range field.Names {
							if param.Name == "log" {
								fault(param.Pos(), "a function literal has a parameter named log; the rule does not read its logger")
							}
						}
					}
				}
				return true
			})
			var listHasTask func(list ast.Expr) bool
			listHasTask = func(list ast.Expr) bool {
				switch l := list.(type) {
				case *ast.CompositeLit:
					return isAnyList(l) && litHasTask(l)
				case *ast.Ident:
					return taskLists[l.Name] || (l.Name == "logArgs" && ownList)
				case *ast.CallExpr:
					return name(l.Fun) == "append" && len(l.Args) > 0 && listHasTask(l.Args[0])
				}
				return false
			}
			ast.Inspect(fn, func(n ast.Node) bool {
				switch x := n.(type) {
				case *ast.CompositeLit:
					if isAnyList(x) {
						c := logCall{fn: fn.Name.Name, name: in + "list", pos: fset.Position(x.Pos()).String()}
						pairs(&c, x.Elts, 0)
						calls = append(calls, c)
					}
				case *ast.CallExpr:
					c := logCall{fn: fn.Name.Name, pos: fset.Position(x.Pos()).String(), namesTaskID: namesTaskID[fn]}
					for _, at := range logParams[called(x)] {
						if at >= len(x.Args) {
							continue
						}
						// The caller's own log is held when the caller names a
						// task id or is a function of held with that parameter;
						// another caller must make it with the task id.
						handed, ok := x.Args[at].(*ast.Ident)
						if !ok || handed.Name != "log" || !(namesTaskID[fn] || heldLog[fn] || (makesLog && logHasTask)) {
							faults = append(faults, c.pos+": a call hands a parameter named log of a function that names a task id a value that is no logger with the task id")
						}
					}
					for _, at := range listParams[called(x)] {
						if at < len(x.Args) && !listHasTask(x.Args[at]) {
							faults = append(faults, c.pos+": a call hands a parameter named logArgs a list that is no list with the task id")
						}
					}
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
					case "InfoContext", "WarnContext", "ErrorContext", "DebugContext", "LogAttrs":
						fault(x.Pos(), "a line of a function that names a task id, or of a function of the held list, is in a form that the reader does not name as a line")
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
					if c.spread = x.Ellipsis.IsValid(); c.spread {
						c.listHasTask = listHasTask(x.Args[len(x.Args)-1])
					}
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
	return calls, plain, faults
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
//     a line that cannot is added here with its reason. A place that holds
//     the id only on a condition passes it through taskAttr or ratedAttr,
//     which give the same keys and leave the key off for an empty id;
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
//     wakes it, writes a notice on its line, draws a mark on its ask, builds
//     its scope clusters page, or writes a line of its scheduled report)
//     passes the task id, but for the closed list of lines, and each logger
//     that such a function makes with With passes it too. A line of such a
//     function with a message that is no string literal and no constant,
//     which the closed list cannot name, fails the test when it passes no
//     task id. A line on a logger handed down (a variable named log) has the
//     keys of its logger: the test holds a parameter named log of a named
//     function as it holds the one of a function that names a task id. A
//     line that takes its keys as a list (keys...) passes the task id when
//     its list has it; a parameter named logArgs is such a list, because
//     each call hands it a list with the task id, or the caller's own
//     parameter logArgs. The names are a list of this test, not each
//     function of the package that holds a task id;
//   - the lines of other functions that the design lists with no task id
//     are in the source under their names, and pass no task id. Only the
//     next rule sees a new line of those functions, when the function names
//     a task id;
//   - each line of a function that names a task id (its source has an
//     identifier taskID, or a field or a method TaskID: x.TaskID, or the
//     key TaskID of a struct literal) passes the task id, but for a closed
//     list of lines by reason: the two lists above and the list of this
//     rule. A new line of such a function with no task id fails the test,
//     and so does one whose message is no string literal and no constant.
//     A line that takes its keys as a list (keys...) has the task id when
//     its list has it: a []any literal with the task id, a variable of the
//     function whose values are such literals and appends to itself, or an
//     append to one of them. A line on a logger handed down (a variable
//     named log) has the keys of its logger: in such a function, a variable
//     named log gets its value only from a With that passes the task id,
//     and a parameter named log gets from each call a variable named log,
//     of such a function or made by its caller with such a With; a range
//     variable and a parameter of a function literal with that name fail
//     the test. The rule reads names: it does not read a function that
//     holds a task id under another name only (the ID of a TaskRef), and a
//     variable is its name in the whole function. A line is a call of
//     Info, Warn, Error, Debug or Log; in such a function a call of a
//     Context form or of LogAttrs fails the test. The reader does not see
//     a logger method that is used as a value, a line whose message is the
//     word With, list or append, and a function literal at package level.
//     A parameter, a result, a range variable and a var declaration with no
//     value of its own are no list variable with the task id, also when a
//     branch gives the name such a literal;
//   - each line that passes the id of a task that is not the task of the
//     line (otherTaskAttr), or the key "tasks", among its own arguments is
//     in a closed list: the test fails when such a key leaves its line, and
//     a new line with one is added there. The rule does not see a key that
//     a helper function gets as its arguments: refuse and ignore of
//     handleDelegateRequest pass "tasks" with a count that way, on the
//     lines "delegation refused" and "delegation ignored".
func TestTheTaskKeysOfTheGatewaysLinesAreNamedAndTheLinesWithNoCorrelationIDAreAClosedList(t *testing.T) {
	const task, rated, correlation, otherTask = "lib.LogKeyTask", "ratedLogKey()", "correlationAttr()", "otherTaskAttr()"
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
		// A run's steps write (runStepsJob), its entry's id copied at the
		// terminal.
		"job",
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
		"feedback.go: ratedAsk: answer feedback: the session record could not be read; the rating is kept without its ask",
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
		// A schedule tool ask's lines, and a schedule proposal that failed:
		// the caller's task id comes from its verified credential, and the
		// ask reads no session record that holds a correlation id.
		"schedule_confirm.go: proposeScheduleWrite: schedule proposal failed",
		"schedule_confirm.go: proposeScheduleWrite: schedule list failed",
		"schedule_confirm.go: proposeScheduleWrite: schedule read failed",
		"schedule_writer.go: handleScheduleAsk: list",
		"schedule_writer.go: scheduleAction: schedule delete failed",
		"schedule_writer.go: scheduleAction: schedule list failed",
		"schedule_writer.go: scheduleAction: schedule read failed",
		"schedule_writer.go: scheduleAction: schedule run-now write failed",
		"schedule_writer.go: scheduleAction: schedule suspend write failed",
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
		"inject.go: runProbe: the read route could not probe a conversation",
		"inject_recovery.go: recoverConversation: inject: could not read a task of a conversation the door doesn't hold",
		// The chat adapters' rating lines (their key is ratedLogKey's): a
		// rating comes after its task's end, from a button that carries the
		// rated id alone, and the adapter holds no record.
		"gchat_feedback.go: askForNote: gchat: posting the note card failed; the 👎 is kept without a note",
		"gchat_feedback.go: askForNote: gchat: the rater has no user name; no note card is posted",
		"gchat_feedback.go: feedbackClick: gchat: filling the tapped rating button failed; the rating is kept",
		"gchat_feedback.go: feedbackClick: gchat: recording a rating failed",
		"gchat_feedback.go: feedbackClick: gchatRatingSuperseded",
		"gchat_feedback.go: feedbackNoteClick: gchat: a note Send carried no inputs; the 👎 is kept without a note",
		"gchat_feedback.go: feedbackNoteClick: gchat: keeping a feedback note failed; the card stays",
		"slack_feedback.go: feedbackClick: slack: opening the feedback note failed; the 👎 is kept without one",
		"slack_feedback.go: feedbackClick: slack: recording a rating failed",
		"slack_feedback.go: feedbackNote: slack: keeping a feedback note failed",
		"slack_feedback.go: feedbackNote: slack: thanking a rater failed",
		"teams_feedback.go: rate: teams answer rating note was not kept",
		"teams_feedback.go: rate: teams answer rating was not kept",
		"teams_feedback.go: rate: teams rated card was not redrawn",
		// More lines of a chat adapter with the id of a rated answer or of
		// the task of a Stop button: the adapter gets the id with the
		// message that it draws, and holds no record.
		"gchat.go: editLaidOut: gchat: a rated edit was refused; patching it without the rating buttons",
		"gchat.go: editLaidOut: gchat: the Stop button was refused; patching the text line without it",
		"gchat_feedback.go: askForNote: gchat: a private note card in the thread was refused; posting it at the top level",
		"gchat_stop.go: postStopLine: gchat: the Stop button was refused; posting the line without it",
		"slack.go: EditMessage: slack: a rated edit was refused; editing without the rating controls",
		// The answer to a proposal, and its write: the stored proposal holds
		// the id of the task that made it, and the site reads no session
		// record.
		"confirm.go: answerProposal: proposal answer refused: not a press on its card",
		"confirm.go: answerProposal: proposal answer refused: not the requester",
		"confirm.go: answerProposal: proposal cancelled",
		"confirm.go: answerProposal: proposal confirmed",
		"confirm.go: answerProposal: proposal refused: stored change does not match its hash",
		"confirm.go: putProposal: proposal write failed",
		"confirm.go: voidProposals: proposal void: write failed",
		// The notifier's lines for a post with the rated id of the ask that
		// it answers: the notifier gets the id with the request and reads no
		// session record.
		"notify.go: postConversation: notify posted",
		"notify.go: postRatedText: notify post failed",
		"notify.go: postRatedText: notify posted",
		"notify.go: postRatedText: notify: the rated post failed; posting it without rating controls",
		// The edit of the line of a running task, and the post of a rated
		// answer: the site gets the id as a field of the message, and no
		// record.
		"relay.go: editLine: rolling line edit failed",
		"relay_chat.go: postMessage: post failed",
		"relay_chat.go: postMessage: posting an answer's last chunk with its rating controls failed; posting it as text",
		"relay_chat.go: renderLine: rolling line edit failed",
		// The reply to a trigger submission: it names the task that the
		// submission minted, and no correlation id.
		"trigger_ingress.go: startTriggerIngress: trigger submission reply failed",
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
		// The start, the answer and the end of a card stop's control task,
		// and a Slack Stop that finds one running.
		"stopCardsAs", "answerCardStop", "cardStopTimedOut", "expireCardStop", "slackStop",
		// The heal of the task that holds the conversation, and of its batch.
		"healActiveTask", "healFanOut", "healProfileBatch", "healBatchChild",
		// The end of a child, and the wake that it starts.
		"batchChildEnded", "wakeBatch", "wakeSession", "wakeParent", "startWake",
		// A write on the task's line in the chat, and the count for its
		// busy notice.
		"answerOnLine", "noticeChildWaiting", "noticeProfileFull", "noticeNoFirstEvent", "tellRefusedOnLine", "fixedRouteAhead",
		// The draw of a mark on the ask of a task, and the scope clusters
		// page of a profile task.
		"drawMarkLanded", "profileScopeView",
		// The lines of a scheduled report on the key list that the caller
		// makes with the task id and hands down (a parameter named logArgs).
		"storedReportFor", "scheduleDestinationEntry", "reportRoute", "keepDayThread", "keepIncidentAs", "scheduledRecordFailed",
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

	// The lines of a function that names a task id that pass no task id,
	// beside the lines of the two lists above, by reason
	// (docs/designs/profile-pod-telemetry.md, "The task keys").
	wantOfATaskIDFunc := []string{
		// An inbound message for which the function holds no task id at that
		// place: the gateway or a door drops, refuses, queues or fails the
		// turn, answers it with no task, or has not minted its task yet. The
		// wait of a door gives it no id for a message that started nothing;
		// when the gateway minted a task and did not publish it, the note of
		// the door's line names that task in its text.
		"a2adoor.go: send: a2a: the caller went away before the turn answered; the turn runs on",
		"a2adoor.go: send: a2a: the door started nothing for a message/send",
		// A console cancel naming a turn that isn't running: there is no task
		// to name.
		"gateway.go: routeTurn: console cancel: the turn it names isn't running; nothing stopped",
		"gateway.go: routeTurn: dropping a press on a gateway prompt it can't answer",
		"gateway.go: routeTurn: dropping a press on a gateway prompt that is no longer open",
		"gateway.go: routeTurn: feedback notice",
		"gateway.go: routeTurn: option click refused: it would join another turn",
		"gateway.go: routeTurn: option click refused: its card is not the post of the thread's newest report",
		"gateway.go: routeTurn: option click refused: no report is kept for its message on the session route",
		"gateway.go: routeTurn: roster read failed; snapshotting requester only",
		"gateway.go: routeTurn: session lookup failed",
		"gateway.go: routeTurn: session mint failed",
		"gateway.go: routeTurn: session mint failed: session-state bucket is full (max bytes reached)",
		"inject.go: handleInject: inject: a POST was not handed over",
		"inject.go: handleInject: inject: the door started nothing for a POST",
		"session_cap_queue.go: routeParked: session cap: dropped a queued turn's retry: it has left the line",
		"session_cap_queue.go: routeParked: session cap: queued turn stopped",
		"trigger_ingress.go: handleTriggerSubmit: trigger run out of mint attempts",
		// A schedule tool ask whose credential doesn't verify: no task id is
		// known until it does.
		"schedule_writer.go: handleScheduleAsk: schedule ask refused: the credential doesn't verify",
		"trigger_ingress.go: startTriggerIngress: trigger status query dropped: no reply subject in the source's namespace",
		"trigger_ingress.go: startTriggerIngress: trigger status reply failed",
		"trigger_ingress.go: startTriggerIngress: trigger submission dropped: no reply subject in the source's namespace",
		// A stop, a cancel or a mark that changes no task: the gateway or a
		// door refuses or drops it, or it names a task that the record does
		// not hold. The id of that task, or of the turn that runs in its
		// place, is under the key of another task.
		"cardstop.go: followUpCardStop: card stop follow-up not sent",
		"chat_stop_press.go: chatStopStale: chat stop press on a task this conversation does not know",
		"gateway.go: routeTurn: stop press refused: not a requester in this conversation",
		"inject.go: handleCancel: inject: the door published no cancel for a cancel request",
		"mark.go: applyNotifyMark: notify: mark names no chain and a chain runs in the conversation; dropped",
		// A rating that is dropped before the gateway admits its sender or
		// reads its ids.
		"feedback.go: Rate: dropping an answer rating from an unverified sender",
		"slack_feedback.go: feedbackClick: slack: dropping a rating from an unverified sender",
		"slack_feedback.go: feedbackClick: slack: dropping a rating tap the gateway cannot read",
		"slack_feedback.go: feedbackClick: slack: dropping a rating tap with ids missing",
		"slack_feedback.go: feedbackClick: slack: ignoring a rating from another workspace's member",
		// A line of the conversation's record, of its session or of a pod,
		// which is not for one task. The line of the read route's probe is
		// here for a probe that is about no task, and for one whose read of
		// the conversation failed: no record says its task then, and the id
		// that the request names is the caller's word. Its other form has
		// the id.
		"gateway.go: routeTurn: session record write failed",
		"gateway.go: sessionCommand: session route off",
		"gateway.go: sessionCommand: session route on",
		"gateway.go: startFresh: fresh conversation",
		"gateway.go: startFresh: fresh conversation: door task index cleanup failed",
		"gateway.go: startFresh: fresh conversation: session record delete failed",
		"inject.go: runProbe: the read route could not probe a conversation",
		"inject_recovery.go: recoverConversation: inject: could not read the session record of a conversation the door doesn't hold",
		"inject_recovery.go: recoverConversation: inject: rebuilt a conversation the door didn't hold from its session record",
		"reap.go: boundAskCopyAt: ask bound: cleared copies past their TTL",
		"reap.go: boundAskCopyAt: ask bound: record write failed",
		"reap.go: reapSession: reap: door task index cleanup failed",
		"reap.go: reapSession: reap: pod delete failed",
		"reap.go: reapSession: reap: record write failed",
		"reap.go: reapSession: reap: session record delete failed",
		"reap.go: reapSession: reaped expired session record",
		"reap.go: reapSession: reaped idle session",
		"spawn.go: sweepOnce: sweep: deleting an unclaimed warm pod that ended",
		"spawn.go: sweepOnce: sweep: pod list failed",
		"spawn.go: sweepOnce: sweep: record read failed; retrying next cycle",
		"spawn.go: sweepOnce: sweep: terminal pod without task annotations; deleting",
		"spawn.go: sweepOnce: sweep: warm claim not dropped; the pool's pass drops it",
		// The thing that holds the task id is not read at that place: the
		// proposals bucket or the proposal of an answer, and the trigger
		// ingress's own subscription, which has no submission.
		"confirm.go: answerProposal: proposal answer: no proposals bucket",
		"confirm.go: answerProposal: proposal answer: read failed",
		"confirm.go: voidProposals: proposal void: read failed",
		"trigger_ingress.go: startTriggerIngress: trigger ingress subscription failed; retrying",
	}

	// The places that pass the id of a task that is not the task of the
	// line (otherTaskAttr), or the key "tasks". The test fails when such a
	// key leaves its line.
	wantOtherIDs := []string{
		// The id of another task: the task that a stale stop press names,
		// the ask whose copies the ask bound cleared, and the turn that runs
		// in the place of a stop's follow-up or of a mark that names no
		// chain.
		"cardstop.go: followUpCardStop: card stop follow-up not sent",
		"chat_stop_press.go: chatStopStale: chat stop press on a task this conversation does not know",
		"mark.go: applyNotifyMark: notify: mark names no chain and a chain runs in the conversation; dropped",
		"reap.go: boundAskCopyAt: ask bound: cleared copies past their TTL",
		// The ids of the tasks of a board row, on each line of its tap or
		// its press. The first Slack line is also for a tap with no row, so
		// its value can be empty.
		"gchat_board.go: runBoardTap: gchat: board tap",
		"gchat_board.go: runBoardTap: gchat: editing a board row failed",
		"gchat_board.go: runBoardTap: gchatBoardRowMoved",
		"gchat_board.go: runBoardTap: gchatBoardRowMoved",
		"slack_board.go: boardClick: slack: dropping a board tap with no row, card or presser",
		"slack_board.go: boardClick: slack: dropping a board tap: no board route is wired",
		"slack_board.go: boardClick: slack: dropping a second tap on a board row",
		"slack_board.go: runBoardTap: slack: board tap",
		"slack_board.go: runBoardTap: slack: editing a board row failed",
		"slack_board.go: runBoardTap: slack: ignoring a board tap from a member the gateway would not answer",
		"teams_board.go: runBoardPress: teams: board press",
		"teams_board.go: runBoardPress: teams: drawing a pressed board row failed; posting its line in the conversation",
		"teams_board.go: runBoardPress: teams: posting a board press's line failed",
		// The key "tasks" with a count of tasks, not their ids.
		"delegation.go: handleDelegateRequest: finishing a batch cut short",
		"delegation.go: mintBatch: delegation batch cut short",
		"delegation.go: mintBatch: delegation batch withdrawn: a child could not be started",
		"delegation.go: withdrawCutShortBatch: delegation batch withdrawn: it was cut short and could not be finished",
		"inject_recovery.go: recoverConversation: inject: rebuilt a conversation the door didn't hold from its session record",
	}

	calls, plain, faults := logCalls(t, ".", taskFuncs)
	for _, pos := range plain {
		t.Errorf("%s: lib.LogKeyCorrelationID is used outside correlationAttr; a line takes its correlationId through correlationAttr", pos)
	}
	for _, fault := range faults {
		t.Error(fault)
	}
	var gotLines, gotSources, gotRelationOnly, gotNoTask, gotOfNoOneTask, gotOfATaskIDFunc, gotOtherIDs []string
	for _, c := range calls {
		// A name is "<file>: <function>: <message>"; With, list and append
		// in the place of the message are no line, and a line whose message
		// the reader cannot name has no name.
		if !c.has(task) && !c.has(rated) {
			inTaskFunc := slices.Contains(taskFuncs, c.fn)
			// The line has the task id of its logger, or of its list.
			carried := c.onLog || (c.spread && c.listHasTask)
			switch parts := strings.SplitN(c.name, ": ", 3); {
			case len(parts) == 3 && parts[2] == "With":
				if inTaskFunc {
					t.Errorf("%s: a logger of a function that works on one task has no task id", c.pos)
				}
			case len(parts) == 3 && (parts[2] == "list" || parts[2] == "append"):
			case c.name == "":
				if inTaskFunc && !carried {
					t.Errorf("%s: a line of a function that works on one task passes no task id, and its message is no string literal and no constant; the closed list cannot name it", c.pos)
				} else if c.namesTaskID && !carried {
					t.Errorf("%s: a line of a function that names a task id passes no task id, and its message is no string literal and no constant; the closed list cannot name it", c.pos)
				}
			default:
				if inTaskFunc && !carried {
					gotNoTask = append(gotNoTask, c.name)
				}
				if c.namesTaskID && !carried {
					gotOfATaskIDFunc = append(gotOfATaskIDFunc, c.name)
				}
				if slices.Contains(wantOfNoOneTask, c.name) {
					gotOfNoOneTask = append(gotOfNoOneTask, c.name)
				}
			}
		}
		if c.has(otherTask) || c.has(`"tasks"`) {
			if c.name == "" {
				t.Errorf("%s: a line that passes the id of another task or the ids of a row has a message that is no string literal and no constant; the closed list cannot name it", c.pos)
			} else {
				gotOtherIDs = append(gotOtherIDs, c.name)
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
	// The two lists above hold their lines, also the ones of a function that
	// names a task id: the last rule reads the other lines.
	for _, held := range slices.Concat(wantNoTask, wantOfNoOneTask) {
		if at := slices.Index(gotOfATaskIDFunc, held); at >= 0 {
			gotOfATaskIDFunc = slices.Delete(gotOfATaskIDFunc, at, at+1)
		}
	}
	slices.Sort(gotOfATaskIDFunc)
	slices.Sort(wantOfATaskIDFunc)
	if !slices.Equal(gotOfATaskIDFunc, wantOfATaskIDFunc) {
		t.Errorf("lines of a function that names a task id that pass no task id and are in no other list:\n got %q\nwant %q", gotOfATaskIDFunc, wantOfATaskIDFunc)
	}
	slices.Sort(gotOtherIDs)
	slices.Sort(wantOtherIDs)
	if !slices.Equal(gotOtherIDs, wantOtherIDs) {
		t.Errorf("places that pass the id of another task or the key tasks:\n got %q\nwant %q", gotOtherIDs, wantOtherIDs)
	}
}

// The read of logCalls holds a variable that gets a value that its function
// does not write. A list has the task id only when each value of its
// variable is a []any literal with the task id: a parameter and a result of
// the function or of a function literal, a range variable and a var
// declaration with no value are no such variable, also when a branch gives
// the name such a literal. A var declaration of a variable named log is a
// fault when it has no value or more names than values. A logger that a
// caller with no task id of its own hands to a function that names a task id
// is a fault when it is a parameter or a result of the caller or of a
// function literal, or a range variable, also when a branch gives it a With
// with the task id.
//
// The read also takes taskAttr and ratedAttr in a list as the task id. It
// holds the parameter log of a function of its held list as it holds the one
// of a function that names a task id: a call that hands it a logger with no
// task id is a fault, another value of the name log in the function is a
// fault, and the function hands its own log down with no fault. And it holds
// a parameter named logArgs: a call that hands it a list with no task id is
// a fault, the caller's own parameter logArgs is such a list, and it is none
// after the caller gives that name another value, or has a range variable or
// a parameter of a function literal with that name.
func TestTheSourceReadHoldsAVariableThatItsFunctionDoesNotFill(t *testing.T) {
	const (
		// One branch gives the list the task id; the other keeps its value.
		branch = "\tif len(keys) == 0 {\n\t\tkeys = []any{lib.LogKeyTask, taskID}\n\t}\n"
		line   = "\tg.log.Info(\"a line\", keys...)\n"
		with   = "g.log.With(lib.LogKeyTask, taskID)"
		// A function that names a task id and takes its logger from a caller.
		held = "func (g *Gateway) held(taskID string, log *slog.Logger) {\n\tlog.Info(\"its line\")\n}\n"
		// A function of the held list: it names no task id and takes its
		// logger from a caller.
		works = "func (g *Gateway) works(id string, log *slog.Logger) {\n\tlog.Info(\"its line\")\n}\n"
		// A function that takes its key list from a caller.
		lines = "func (g *Gateway) lines(logArgs []any) {\n\tg.log.Info(\"its line\", logArgs...)\n}\n"
		// One branch gives the logger the task id; then the caller hands it down.
		hand = "\tif id != \"\" {\n\t\tlog = g.log.With(lib.LogKeyTask, id)\n\t}\n\tg.held(id, log)\n\tlog.Info(\"a line\")\n"
	)
	for _, tc := range []struct {
		name, src   string
		listHasTask bool // of the line "a line"
		faults      int
	}{
		{name: "a list from a literal with the task id", listHasTask: true,
			src: "func (g *Gateway) f(taskID string) {\n\tkeys := []any{lib.LogKeyTask, taskID}\n" + line + "}\n"},
		{name: "a list from a var declaration with such a literal", listHasTask: true,
			src: "func (g *Gateway) f(taskID string) {\n\tvar keys = []any{lib.LogKeyTask, taskID}\n" + line + "}\n"},
		{name: "a list from a var declaration with no value",
			src: "func (g *Gateway) f(taskID string) {\n\tvar keys []any\n" + branch + line + "}\n"},
		{name: "a list that is a parameter of the function",
			src: "func (g *Gateway) f(taskID string, keys []any) {\n" + branch + line + "}\n"},
		{name: "a list that is a result of the function",
			src: "func (g *Gateway) f(taskID string) (keys []any) {\n" + branch + line + "\treturn keys\n}\n"},
		{name: "a list that is a parameter of a function literal",
			src: "func (g *Gateway) f(taskID string) {\n\t_ = func(keys []any) {\n" + branch + line + "\t}\n}\n"},
		{name: "a list that is a result of a function literal",
			src: "func (g *Gateway) f(taskID string) {\n\t_ = func() (keys []any) {\n" + branch + line + "\t\treturn keys\n\t}\n}\n"},
		{name: "a list that is a range variable",
			src: "func (g *Gateway) f(taskID string, lists [][]any) {\n\tfor _, keys := range lists {\n" + branch + line + "\t}\n}\n"},
		{name: "a logger from a var declaration with a With that has the task id",
			src: "func (g *Gateway) f(taskID string) {\n\tvar log = " + with + "\n\tlog.Info(\"a line\")\n}\n"},
		{name: "a logger from a var declaration with more names than values", faults: 1,
			src: "func (g *Gateway) f(taskID string) {\n\tvar log, err = g.logger(taskID)\n\tlog.Info(\"a line\", \"err\", err)\n}\n"},
		{name: "a logger from a var declaration with no value", faults: 1,
			src: "func (g *Gateway) f(taskID string) {\n\tvar log *slog.Logger\n\tlog = " + with + "\n\tlog.Info(\"a line\")\n}\n"},
		{name: "a handed-down logger that the caller makes with a With that has the task id",
			src: held + "func (g *Gateway) f(id string) {\n\tlog := g.log.With(lib.LogKeyTask, id)\n\tg.held(id, log)\n\tlog.Info(\"a line\")\n}\n"},
		{name: "a handed-down logger that is a parameter of the caller", faults: 1,
			src: held + "func (g *Gateway) f(id string, log *slog.Logger) {\n" + hand + "}\n"},
		{name: "a handed-down logger that is a result of the caller", faults: 1,
			src: held + "func (g *Gateway) f(id string) (log *slog.Logger) {\n" + hand + "\treturn log\n}\n"},
		{name: "a handed-down logger that is a parameter of a function literal", faults: 1,
			src: held + "func (g *Gateway) f(id string) {\n\t_ = func(log *slog.Logger) {\n" + hand + "\t}\n}\n"},
		{name: "a handed-down logger that is a result of a function literal", faults: 1,
			src: held + "func (g *Gateway) f(id string) {\n\t_ = func() (log *slog.Logger) {\n" + hand + "\t\treturn log\n\t}\n}\n"},
		{name: "a handed-down logger that is a range variable", faults: 1,
			src: held + "func (g *Gateway) f(id string, logs []*slog.Logger) {\n\tfor _, log := range logs {\n" + hand + "\t}\n}\n"},
		{name: "a list with the task id in its attribute", listHasTask: true,
			src: "func (g *Gateway) f(taskID string) {\n\tkeys := []any{taskAttr(taskID)}\n" + line + "}\n"},
		{name: "a list with a rated id in its attribute", listHasTask: true,
			src: "func (g *Gateway) f(taskID string) {\n\tkeys := []any{ratedAttr(taskID)}\n" + line + "}\n"},
		{name: "a handed-down logger with the task id for a function of the held list",
			src: works + "func (g *Gateway) f(id string) {\n\tlog := g.log.With(lib.LogKeyTask, id)\n\tg.works(id, log)\n\tlog.Info(\"a line\")\n}\n"},
		{name: "a handed-down logger with no task id for a function of the held list", faults: 1,
			src: works + "func (g *Gateway) f(id string) {\n\tg.works(id, g.log)\n\tg.log.Info(\"a line\")\n}\n"},
		{name: "a handed-down key list with the task id", listHasTask: true,
			src: lines + "func (g *Gateway) f(id string) {\n\tlogArgs := []any{lib.LogKeyTask, id}\n\tg.lines(append(logArgs, \"k\", 1))\n\tg.log.Info(\"a line\", logArgs...)\n}\n"},
		{name: "a handed-down key list with no task id", faults: 1,
			src: lines + "func (g *Gateway) f(id string) {\n\tlogArgs := []any{\"k\", id}\n\tg.lines(logArgs)\n\tg.log.Info(\"a line\", logArgs...)\n}\n"},
		{name: "a handed-down key list that is the caller's own parameter", listHasTask: true,
			src: lines + "func (g *Gateway) f(id string, logArgs []any) {\n\tg.lines(logArgs)\n\tg.log.Info(\"a line\", logArgs...)\n}\n"},
		{name: "a handed-down key list that is the caller's own parameter with another value", faults: 1,
			src: lines + "func (g *Gateway) f(id string, logArgs []any) {\n\tlogArgs = []any{\"k\", id}\n\tg.lines(logArgs)\n\tg.log.Info(\"a line\", logArgs...)\n}\n"},
		{name: "a handed-down key list that is the caller's own parameter and a range variable", faults: 1,
			src: lines + "func (g *Gateway) f(id string, logArgs []any, lists [][]any) {\n\tfor _, logArgs := range lists {\n\t\tg.lines(logArgs)\n\t}\n\tg.log.Info(\"a line\", logArgs...)\n}\n"},
		{name: "a handed-down key list that is the caller's own parameter and a parameter of a function literal", faults: 1,
			src: lines + "func (g *Gateway) f(id string, logArgs []any) {\n\t_ = func(logArgs []any) {\n\t\tg.lines(logArgs)\n\t}\n\tg.log.Info(\"a line\", logArgs...)\n}\n"},
		{name: "a function of the held list that gives log another value", faults: 1,
			src: "func (g *Gateway) works(id string, log *slog.Logger) {\n\tlog = g.log\n\tlog.Info(\"its line\")\n}\n" +
				"func (g *Gateway) f(id string) {\n\tlog := g.log.With(lib.LogKeyTask, id)\n\tg.works(id, log)\n\tlog.Info(\"a line\")\n}\n"},
		{name: "a function of the held list that hands its own log down",
			src: held + "func (g *Gateway) works(id string, log *slog.Logger) {\n\tg.held(id, log)\n\tlog.Info(\"its line\")\n}\n" +
				"func (g *Gateway) f(id string) {\n\tlog := g.log.With(lib.LogKeyTask, id)\n\tg.works(id, log)\n\tlog.Info(\"a line\")\n}\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, "f.go"), []byte("package gateway\n\n"+tc.src), 0o600); err != nil {
				t.Fatal(err)
			}
			calls, _, faults := logCalls(t, dir, []string{"works"})
			var lines []logCall
			for _, c := range calls {
				if c.name == "f.go: f: a line" {
					lines = append(lines, c)
				}
			}
			if len(lines) != 1 || lines[0].listHasTask != tc.listHasTask || len(faults) != tc.faults {
				t.Errorf("the read of\n%s\nhas the lines %+v and the faults %q; want one line with listHasTask %v and %d faults", tc.src, lines, faults, tc.listHasTask, tc.faults)
			}
		})
	}
}
