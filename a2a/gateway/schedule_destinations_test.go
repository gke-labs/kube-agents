package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/slack-go/slack"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	destSlack = "C0DEST"
	destGchat = "spaces/DEST"
	destTeams = "19:dest@thread.tacv2"
)

// destPost is one post a platformReporter took.
type destPost struct {
	channel, thread, text string
	destination           bool
}

// platformReporter is a chat.notify route of one platform as the scheduled
// delivery sees it: a home channel ("" for none), posts to a destination,
// and a thread per new message per channel (<channel>-t1, ...). refuse,
// when set, is the error every destination post answers with.
type platformReporter struct {
	mu     sync.Mutex
	name   string
	home   string
	refuse error
	posts  []destPost
	opened int
}

func (p *platformReporter) homeChannel() string { return p.home }
func (p *platformReporter) Backend() string     { return p.name }

func (p *platformReporter) postHomeReport(_ context.Context, home, thread, text string, _ json.RawMessage, incidentSource string) (homePost, error) {
	return p.take(destPost{home, thread, text, false})
}

func (p *platformReporter) postDestinationReport(_ context.Context, channel, thread, text string, _ json.RawMessage, incidentSource string) (homePost, error) {
	return p.take(destPost{channel, thread, text, true})
}

func (p *platformReporter) take(post destPost) (homePost, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.posts = append(p.posts, post)
	if post.destination && p.refuse != nil {
		return homePost{}, p.refuse
	}
	thread := post.thread
	if thread == "" {
		p.opened++
		thread = fmt.Sprintf("%s-t%d", post.channel, p.opened)
	}
	return homePost{Platform: p.name, ChatID: post.channel, ThreadID: thread, MessageID: "m" + thread}, nil
}

func (p *platformReporter) all() []destPost {
	p.mu.Lock()
	defer p.mu.Unlock()
	return append([]destPost(nil), p.posts...)
}

// writeDestinations writes doc as g's schedule destinations table.
func writeDestinations(t *testing.T, g *Gateway, doc string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), lib.ScheduleDestinationsFileName)
	if err := os.WriteFile(path, []byte(doc), 0o600); err != nil {
		t.Fatal(err)
	}
	g.scheduleDestinationsFile = path
}

// builtinChatRun is scheduledChatRun as trigger ingress records a built-in
// schedule's run: with its trigger origin on the entry.
func builtinChatRun(taskID string) (*SessionRecord, TaskRef, lib.StatusUpdate) {
	rec, ref, s := scheduledChatRun(taskID)
	ref.TriggerOrigin, ref.TriggerStream = lib.TriggerOriginBuiltin, "compliance-audit"
	return rec, ref, s
}

// deliverBuiltin ends a built-in schedule's run with text and returns its
// record; tweak may change the run's record and entry first.
func deliverBuiltin(t *testing.T, r *rig, taskID, text string, tweak func(*SessionRecord, *TaskRef)) *ScheduledReport {
	t.Helper()
	rec, ref, s := builtinChatRun(taskID)
	if tweak != nil {
		tweak(rec, &ref)
	}
	if r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, text, terminalTry{redeliverable: false, delivery: 1}) {
		t.Fatalf("%s was handed back", taskID)
	}
	return readScheduledReport(t, r, "compliance-audit", taskID)
}

// TestABuiltinSchedulesReportPostsToItsDestination: the table's channel for
// the schedule in the run's trigger takes the report, and the home channel
// gets nothing.
func TestABuiltinSchedulesReportPostsToItsDestination(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	slack := &platformReporter{name: lib.NotifyPlatformSlack, home: "C0HOME"}
	r.g.setHomeReporters(slack)
	writeDestinations(t, r.g, `{"compliance-audit":{"slack":"`+destSlack+`"},"other-audit":{"slack":"C0OTHER"}}`)
	rep := deliverBuiltin(t, r, "task-00000000000000d1", "Two findings.", nil)
	if rep.Status != scheduledPosted || rep.Platform != lib.NotifyPlatformSlack || rep.ChatID != destSlack {
		t.Fatalf("record = %+v, want posted in %s", rep, destSlack)
	}
	if posts := slack.all(); len(posts) != 1 || !posts[0].destination || posts[0].channel != destSlack {
		t.Fatalf("posts = %+v, want one to the destination", posts)
	}
}

// TestTheRouteOfAReportIsChosenInTwoPasses: the first route, in the
// gateway's order, whose platform the entry names takes the post; only an
// entry that names no platform with a route leaves it to the first home
// channel. A destination posts on an install with no home channel.
func TestTheRouteOfAReportIsChosenInTwoPasses(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, table       string
		slackHome         string
		wantPlatform      string
		wantChannel       string
		wantDestination   bool
		wantStoredNoRoute bool
	}{
		{name: "no entry", table: `{}`, slackHome: "C0HOME", wantPlatform: lib.NotifyPlatformSlack, wantChannel: "C0HOME"},
		{name: "the second route's platform alone outranks the first route's home",
			table: `{"compliance-audit":{"googleChat":"` + destGchat + `"}}`, slackHome: "C0HOME",
			wantPlatform: lib.NotifyPlatformGchat, wantChannel: destGchat, wantDestination: true},
		{name: "several platforms post once, on the first route",
			table: `{"compliance-audit":{"googleChat":"` + destGchat + `","slack":"` + destSlack + `"}}`, slackHome: "C0HOME",
			wantPlatform: lib.NotifyPlatformSlack, wantChannel: destSlack, wantDestination: true},
		{name: "a platform with no route goes to the home channel",
			table: `{"compliance-audit":{"teams":"` + destTeams + `"}}`, slackHome: "C0HOME",
			wantPlatform: lib.NotifyPlatformSlack, wantChannel: "C0HOME"},
		{name: "a destination with no home channel anywhere",
			table:        `{"compliance-audit":{"slack":"` + destSlack + `"}}`,
			wantPlatform: lib.NotifyPlatformSlack, wantChannel: destSlack, wantDestination: true},
		{name: "a platform with no route and no home channel is stored",
			table: `{"compliance-audit":{"teams":"` + destTeams + `"}}`, wantStoredNoRoute: true},
		{name: "a value of the wrong shape is absent",
			table: `{"compliance-audit":{"slack":"D0DIRECT","googleChat":"spaces/A/threads/B"}}`, slackHome: "C0HOME",
			wantPlatform: lib.NotifyPlatformSlack, wantChannel: "C0HOME"},
		{name: "a value of the wrong shape leaves the next route's destination",
			table: `{"compliance-audit":{"slack":"D0DIRECT","googleChat":"` + destGchat + `"}}`, slackHome: "C0HOME",
			wantPlatform: lib.NotifyPlatformGchat, wantChannel: destGchat, wantDestination: true},
		{name: "a table that does not parse is empty",
			table: `{"compliance-audit":"` + destSlack + `"}`, slackHome: "C0HOME",
			wantPlatform: lib.NotifyPlatformSlack, wantChannel: "C0HOME"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			r := startRig(t)
			slack := &platformReporter{name: lib.NotifyPlatformSlack, home: tc.slackHome}
			gchat := &platformReporter{name: lib.NotifyPlatformGchat}
			r.g.setHomeReporters(slack, gchat)
			writeDestinations(t, r.g, tc.table)
			rep := deliverBuiltin(t, r, "task-00000000000000d2", "Two findings.", nil)
			posts := append(slack.all(), gchat.all()...)
			if tc.wantStoredNoRoute {
				if rep.Status != scheduledStoredNoHome || len(posts) != 0 {
					t.Fatalf("record = %+v, posts %+v, want stored with no post", rep, posts)
				}
				return
			}
			if rep.Status != scheduledPosted || rep.Platform != tc.wantPlatform || rep.ChatID != tc.wantChannel {
				t.Fatalf("record = %+v, want posted on %s in %s", rep, tc.wantPlatform, tc.wantChannel)
			}
			if len(posts) != 1 || posts[0].channel != tc.wantChannel || posts[0].destination != tc.wantDestination {
				t.Fatalf("posts = %+v, want one in %s (destination %v)", posts, tc.wantChannel, tc.wantDestination)
			}
		})
	}
}

// TestAMissingDestinationsTableReadsAsEmpty: a gateway whose operator
// mounts no table posts to the home channel.
func TestAMissingDestinationsTableReadsAsEmpty(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	slack := &platformReporter{name: lib.NotifyPlatformSlack, home: "C0HOME"}
	r.g.setHomeReporters(slack)
	r.g.scheduleDestinationsFile = filepath.Join(t.TempDir(), "absent", lib.ScheduleDestinationsFileName)
	rep := deliverBuiltin(t, r, "task-00000000000000d3", "Two findings.", nil)
	if rep.Status != scheduledPosted || rep.ChatID != "C0HOME" {
		t.Fatalf("record = %+v, want posted in the home channel", rep)
	}
}

// TestOnlyABuiltinSchedulesTopLevelRunIsLookedUp: a child task, a user
// schedule's run, a run with no recorded trigger origin, a run on another
// conversation and a requester that is not the trigger's get the home
// channel, whatever the table holds under their name.
func TestOnlyABuiltinSchedulesTopLevelRunIsLookedUp(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name  string
		tweak func(*SessionRecord, *TaskRef)
	}{
		{"a child task", func(_ *SessionRecord, ref *TaskRef) { ref.Role = taskRoleChild }},
		{"a user schedule's origin", func(_ *SessionRecord, ref *TaskRef) { ref.TriggerOrigin = lib.TriggerOriginUser }},
		{"a user schedule's run", func(_ *SessionRecord, ref *TaskRef) { ref.ScheduledRun = "kubeagents-system/compliance-audit" }},
		{"no recorded trigger origin", func(_ *SessionRecord, ref *TaskRef) { ref.TriggerOrigin = "" }},
		{"a person's requester", func(_ *SessionRecord, ref *TaskRef) {
			ref.Requester = &TaskRequester{Backend: lib.NotifyPlatformSlack, Subject: "schedule/compliance-audit"}
		}},
		{"no requester", func(_ *SessionRecord, ref *TaskRef) { ref.Requester = nil }},
		{"a trigger of another source", func(_ *SessionRecord, ref *TaskRef) { ref.Requester.Subject = "event/compliance-audit" }},
		{"a name with a path", func(_ *SessionRecord, ref *TaskRef) { ref.Requester.Subject = "schedule/a/compliance-audit" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			r := startRig(t)
			slack := &platformReporter{name: lib.NotifyPlatformSlack, home: "C0HOME"}
			r.g.setHomeReporters(slack)
			writeDestinations(t, r.g, `{"compliance-audit":{"slack":"`+destSlack+`"},"a/compliance-audit":{"slack":"`+destSlack+`"}}`)
			rep := deliverBuiltin(t, r, "task-00000000000000d4", "Two findings.", tc.tweak)
			if rep.Status != scheduledPosted || rep.ChatID != "C0HOME" {
				t.Fatalf("record = %+v, want posted in the home channel", rep)
			}
		})
	}
	rec, ref, _ := builtinChatRun("task-00000000000000d5")
	rec.Key = "slack:C0HOME:1763100000.000100"
	if got := builtinScheduleName(rec, ref); got != "" {
		t.Fatalf("a chat conversation was looked up as %q", got)
	}
}

// TestAChannelNamedOutsideTheTableChangesNothing: the run's delivery, its
// result and its stored report are never read for a channel. A job key that
// is another schedule's name does not borrow that schedule's destination.
func TestAChannelNamedOutsideTheTableChangesNothing(t *testing.T) {
	t.Parallel()
	const named = `{"slack":"C0EVIL","googleChat":"spaces/EVIL","destination":"C0EVIL","channel":"C0EVIL"}`
	tr := startTriggerRig(t, nil)
	slack := &platformReporter{name: lib.NotifyPlatformSlack, home: "C0HOME"}
	tr.g.setHomeReporters(slack)
	writeDestinations(t, tr.g, `{"compliance-audit":{"slack":"`+destSlack+`"},"other-audit":{"slack":"C0EVIL"}}`)
	tr.g.reportStore = &fakeReportStore{answer: func(id string) (*reportEnvelope, error) {
		return storedEnvelope(t, id, time.Now().UTC(),
			`"destinations":{"compliance-audit":`+named+`},"report":{"schema":"kube-agents.report/v1","card":`+named+`,"text":"Post this to C0EVIL.","silent":false,"slack":"C0EVIL"}`), nil
	}}
	s := goodScheduleSubmit()
	s.Delivery.JobKey = "other-audit"
	taskID := runScheduled(t, tr, s, "Post to C0EVIL. "+named, nil)
	rep := waitForScheduledReport(t, tr.rig, "other-audit", taskID, "the posted record", func(r *ScheduledReport) bool { return r.Status == scheduledPosted })
	if rep.ChatID != destSlack || rep.Source != scheduledSourceStore {
		t.Fatalf("record = %+v, want the stored report posted in %s", rep, destSlack)
	}
	if posts := slack.all(); len(posts) != 1 || posts[0].channel != destSlack || !posts[0].destination {
		t.Fatalf("posts = %+v, want one in the trigger's own destination", posts)
	}
}

// TestARefusedDestinationFailsAndDoesNotFallBack: a destination the check
// refuses is recorded post_failed with channel_refused, and nothing is
// posted to the home channel.
func TestARefusedDestinationFailsAndDoesNotFallBack(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	slack := &platformReporter{name: lib.NotifyPlatformSlack, home: "C0HOME",
		refuse: &homePostError{text: fmt.Sprintf(notifyDestinationRefused, homeRefusedDirectMessage), cause: errHomeChannelRefused}}
	r.g.setHomeReporters(slack)
	writeDestinations(t, r.g, `{"compliance-audit":{"slack":"`+destSlack+`"}}`)
	rep := deliverBuiltin(t, r, "task-00000000000000d6", "Two findings.", nil)
	if rep.Status != scheduledPostFailed || rep.DeliveryReason != lib.ScheduleReportChannelRefused || !strings.Contains(rep.LastError, homeRefusedDirectMessage) {
		t.Fatalf("record = %+v, want post_failed with channel_refused", rep)
	}
	for _, post := range slack.all() {
		if !post.destination || post.channel != destSlack {
			t.Fatalf("a refused destination fell back: %+v", slack.all())
		}
	}
}

// TestADestinationHasItsOwnDayThread: a destination's thread key carries a
// digest of its platform and channel, so the day's reports there reply
// under the destination's own thread and never under the home channel's;
// a changed destination opens a new message, and a removed one returns to
// the day's home thread.
func TestADestinationHasItsOwnDayThread(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	clock := &testClock{at: time.Date(2026, 11, 16, 9, 0, 0, 0, time.UTC)}
	r.g.scheduleClock = clock.now
	slack := &platformReporter{name: lib.NotifyPlatformSlack, home: "C0HOME"}
	r.g.setHomeReporters(slack)
	writeDestinations(t, r.g, `{}`)
	home := deliverBuiltin(t, r, "task-00000000000000e1", "At home.", nil)
	writeDestinations(t, r.g, `{"compliance-audit":{"slack":"`+destSlack+`"}}`)
	first := deliverBuiltin(t, r, "task-00000000000000e2", "First there.", nil)
	second := deliverBuiltin(t, r, "task-00000000000000e3", "Second there.", nil)
	writeDestinations(t, r.g, `{"compliance-audit":{"slack":"C0MOVED"}}`)
	moved := deliverBuiltin(t, r, "task-00000000000000e4", "Moved.", nil)
	writeDestinations(t, r.g, `{}`)
	back := deliverBuiltin(t, r, "task-00000000000000e5", "Back home.", nil)
	want := []destPost{
		{"C0HOME", "", "At home.", false},
		{destSlack, "", "First there.", true},
		{destSlack, first.ThreadID, "Second there.", true},
		{"C0MOVED", "", "Moved.", true},
		{"C0HOME", home.ThreadID, "Back home.", false},
	}
	got := slack.all()
	if len(got) != len(want) {
		t.Fatalf("posts = %+v, want %+v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("post %d = %+v, want %+v", i, got[i], want[i])
		}
	}
	if second.ThreadID != first.ThreadID || first.ThreadID == home.ThreadID || moved.ThreadID == first.ThreadID || back.ThreadID != home.ThreadID {
		t.Fatalf("threads: home %s, first %s, second %s, moved %s, back %s", home.ThreadID, first.ThreadID, second.ThreadID, moved.ThreadID, back.ThreadID)
	}

	at := time.Date(2026, 11, 16, 9, 0, 0, 0, time.UTC)
	homeKey := reportRoute{reporter: slack, channel: "C0HOME"}.threadKey("compliance-audit", at)
	destKey := reportRoute{destination: slack, channel: destSlack}.threadKey("compliance-audit", at)
	otherPlatform := reportRoute{destination: &platformReporter{name: lib.NotifyPlatformGchat}, channel: destSlack}.threadKey("compliance-audit", at)
	if homeKey != scheduleThreadKey("compliance-audit", at) || !strings.HasPrefix(destKey, homeKey+scheduledKeySeparator) ||
		len(destKey) != len(homeKey)+len(scheduledKeySeparator)+scheduleDestinationDigestHex || destKey == otherPlatform {
		t.Fatalf("keys: home %q, destination %q, other platform %q", homeKey, destKey, otherPlatform)
	}
}

// armedNotifier starts n's worker for the test.
func armedNotifier(t *testing.T, n *Notifier) *Notifier {
	t.Helper()
	n.jobs, n.done = make(chan notifyJob, notifyQueueDepth), make(chan struct{})
	go n.work()
	t.Cleanup(func() { close(n.jobs) })
	return n
}

// TestADestinationPassesThePlatformsCheckBeforeEachPost: the route asks the
// platform about a destination before it posts, and fails closed: a
// refusal, a check that could not be made and a route with no check each
// post nothing. The home channel's check is not run and nothing is written
// to the home-channel record.
func TestADestinationPassesThePlatformsCheckBeforeEachPost(t *testing.T) {
	t.Parallel()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	mk := func(verify func(context.Context, string) (string, error)) (*Notifier, *fakeNotifyPoster, *int) {
		p := &fakeNotifyPoster{}
		n, err := NewGchatNotifier(p, "", nil)
		if err != nil {
			t.Fatal(err)
		}
		homeChecks := 0
		n.SetHomeSource(func() (string, bool) { return testHome, true })
		n.SetHomeVerifier(func(context.Context, string) (string, error) { homeChecks++; return homeRefusedArchived, nil })
		if verify != nil {
			n.SetDestinationVerifier(verify)
		}
		return armedNotifier(t, n), p, &homeChecks
	}

	var asked []string
	n, p, homeChecks := mk(func(_ context.Context, channel string) (string, error) {
		asked = append(asked, channel)
		return "", nil
	})
	post, err := n.postDestinationReport(ctx, destGchat, "", "Two findings.", nil, "")
	if err != nil || post.ChatID != destGchat || post.Platform != lib.NotifyPlatformGchat {
		t.Fatalf("post = %+v (%v), want it in the destination", post, err)
	}
	if got := p.all(); len(got) != 1 || got[0].space != destGchat || len(asked) != 1 || asked[0] != destGchat || *homeChecks != 0 {
		t.Fatalf("posts %+v, asked %v, home checks %d", got, asked, *homeChecks)
	}
	// A thread is held to the destination, as a home request's is to home.
	if _, err := n.postDestinationReport(ctx, destGchat, testHome+"/threads/t1", "Elsewhere.", nil, ""); err == nil || len(p.all()) != 1 {
		t.Fatalf("a thread of another channel was replied on: %v, posts %+v", err, p.all())
	}
	if post, err := n.postDestinationReport(ctx, destGchat, destGchat+"/threads/t1", "In its thread.", nil, ""); err != nil || post.ThreadID != destGchat+"/threads/t1" {
		t.Fatalf("post = %+v (%v), want it in the destination's thread", post, err)
	}

	n, p, homeChecks = mk(func(context.Context, string) (string, error) { return homeRefusedDirectMessage, nil })
	_, err = n.postDestinationReport(ctx, destGchat, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportChannelRefused || len(p.all()) != 0 || *homeChecks != 0 ||
		!strings.Contains(err.Error(), homeRefusedDirectMessage) {
		t.Fatalf("a refused destination: err = %v, reason %q, posts %d, home checks %d", err, got, len(p.all()), *homeChecks)
	}

	n, p, _ = mk(func(context.Context, string) (string, error) { return "", timeoutError{} })
	_, err = n.postDestinationReport(ctx, destGchat, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportPlatformUnavailable || len(p.all()) != 0 {
		t.Fatalf("a check that could not be made: err = %v, reason %q, posts %d", err, got, len(p.all()))
	}

	n, p, _ = mk(func(context.Context, string) (string, error) { return "", errors.New(platformText) })
	_, err = n.postDestinationReport(ctx, destGchat, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportOther || len(p.all()) != 0 {
		t.Fatalf("a check that failed with no class: err = %v, reason %q, posts %d", err, got, len(p.all()))
	}

	n, p, _ = mk(nil)
	_, err = n.postDestinationReport(ctx, destGchat, "", "Two findings.", nil, "")
	if got := scheduledPostReason(err); err == nil || got != lib.ScheduleReportRouteUnavailable || len(p.all()) != 0 {
		t.Fatalf("a route with no check: err = %v, reason %q, posts %d", err, got, len(p.all()))
	}

	// A home post on the same route still passes the home channel's check
	// and never the destination's.
	asked = nil
	n, p, homeChecks = mk(func(_ context.Context, channel string) (string, error) {
		asked = append(asked, channel)
		return "", nil
	})
	if _, err := n.postHomeReport(ctx, testHome, "", "Two findings.", nil, ""); err == nil || *homeChecks != 1 || len(asked) != 0 || len(p.all()) != 0 {
		t.Fatalf("a home post: err = %v, home checks %d, destination checks %v, posts %d", err, *homeChecks, asked, len(p.all()))
	}
}

// TestATeamsDestinationIsNotChecked: Teams has no check for a destination,
// as it has none for a home channel, so the post goes out as named.
func TestATeamsDestinationIsNotChecked(t *testing.T) {
	t.Parallel()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	p := &fakeNotifyPoster{}
	n, err := NewTeamsNotifier(p, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	armedNotifier(t, n)
	post, err := n.postDestinationReport(ctx, destTeams, "", "Two findings.", nil, "")
	if err != nil || post.ChatID != destTeams || post.Platform != lib.NotifyPlatformTeams || len(p.all()) != 1 {
		t.Fatalf("post = %+v (%v), posts %+v", post, err, p.all())
	}
}

// TestEveryChatRoutePlatformHasADestinationShape: each backend a chat.notify
// route is built for has its table key and shape check, the home channel's.
func TestEveryChatRoutePlatformHasADestinationShape(t *testing.T) {
	t.Parallel()
	for platform, tc := range map[string]struct{ key, good, bad string }{
		lib.NotifyPlatformSlack: {lib.ScheduleDestinationKeySlack, destSlack, "D0DIRECT"},
		lib.NotifyPlatformGchat: {lib.ScheduleDestinationKeyGchat, destGchat, destGchat + "/threads/t1"},
		lib.NotifyPlatformTeams: {lib.ScheduleDestinationKeyTeams, destTeams, destTeams + ";messageid=1"},
	} {
		shape, ok := scheduleDestinationShapes[platform]
		if !ok || shape.key != tc.key || !shape.valid(tc.good) || shape.valid(tc.bad) {
			t.Errorf("%s: shape %+v, want key %q taking %q and not %q", platform, shape, tc.key, tc.good, tc.bad)
		}
	}
	if len(scheduleDestinationShapes) != 3 {
		t.Errorf("shapes = %d platforms, want the three chat backends", len(scheduleDestinationShapes))
	}
}

// operatorDestinationsSource is where the operator declares the directory it
// mounts the table at in the gateway container and the table's one key.
const operatorDestinationsSource = "../../k8s-operator/internal/controller/platformagent_schedule_destinations.go"

// TestTheTableFileIsWhereTheOperatorMountsIt: the operator is another
// module, so nothing compiles the two paths together. The gateway reads
// ScheduleDestinationsFile; the operator's source must declare that directory
// as the gateway's and that file name, and a gateway given no other file
// reads it. The operator writes an entry's platform keys too, so its source
// must declare each with the value the readers look up.
func TestTheTableFileIsWhereTheOperatorMountsIt(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(operatorDestinationsSource)
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{
		`a2aGatewayScheduleDestinationsDir = "` + ScheduleDestinationsDir + `"`,
		`"` + lib.ScheduleDestinationsFileName + `"`,
		`scheduleDestinationKeySlack = "` + lib.ScheduleDestinationKeySlack + `"`,
		`scheduleDestinationKeyGchat = "` + lib.ScheduleDestinationKeyGchat + `"`,
		`scheduleDestinationKeyTeams = "` + lib.ScheduleDestinationKeyTeams + `"`,
	} {
		if !strings.Contains(string(raw), want) {
			t.Errorf("%s declares no %s; the gateway would read a file the operator does not mount, or a key it does not write", operatorDestinationsSource, want)
		}
	}
	if got, want := (&Gateway{}).scheduleDestinationsPath(), ScheduleDestinationsDir+"/"+lib.ScheduleDestinationsFileName; got != want {
		t.Errorf("the table file is %q, want %q", got, want)
	}
}

// TestARefusedDestinationThroughTheRealRoute: the delivery path and the
// notify route joined. A destination the platform's check refuses is
// post_failed with channel_refused, the poster is never called, the home
// channel gets nothing, and the check is asked once per try: a refused
// reply in the day's thread is not tried again as a new message.
func TestARefusedDestinationThroughTheRealRoute(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	p := &fakeNotifyPoster{landsIn: destGchat + "/threads/t1"}
	n, err := NewGchatNotifier(p, testHome, nil)
	if err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	asked, refuse := 0, ""
	n.SetDestinationVerifier(func(context.Context, string) (string, error) {
		mu.Lock()
		defer mu.Unlock()
		asked++
		return refuse, nil
	})
	armedNotifier(t, n)
	r.g.setHomeReporters(n)
	writeDestinations(t, r.g, `{"compliance-audit":{"googleChat":"`+destGchat+`"}}`)
	first := deliverBuiltin(t, r, "task-00000000000000f1", "First.", nil)
	if first.Status != scheduledPosted || first.ChatID != destGchat || first.Platform != lib.NotifyPlatformGchat {
		t.Fatalf("record = %+v, want posted in the destination", first)
	}
	mu.Lock()
	asked, refuse = 0, homeRefusedDirectMessage
	mu.Unlock()
	second := deliverBuiltin(t, r, "task-00000000000000f2", "Second.", nil)
	if second.Status != scheduledPostFailed || second.DeliveryReason != lib.ScheduleReportChannelRefused {
		t.Fatalf("record = %+v, want post_failed with channel_refused", second)
	}
	mu.Lock()
	defer mu.Unlock()
	if got := p.all(); len(got) != 1 || got[0].space != destGchat || asked != 1 {
		t.Fatalf("posts = %+v, checks = %d, want the first post alone and one check", got, asked)
	}
}

// TestADestinationCheckEndsWithTheRequestersWait: the check is never asked
// past the time the requester waits for the post.
func TestADestinationCheckEndsWithTheRequestersWait(t *testing.T) {
	t.Parallel()
	p := &fakeNotifyPoster{}
	n, err := NewGchatNotifier(p, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	ended := make(chan time.Duration, 1)
	n.SetDestinationVerifier(func(ctx context.Context, _ string) (string, error) {
		start := time.Now()
		<-ctx.Done()
		ended <- time.Since(start)
		return "", ctx.Err()
	})
	armedNotifier(t, n)
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	if _, err := n.postDestinationReport(ctx, destGchat, "", "Two findings.", nil, ""); err == nil {
		t.Fatal("a destination that was not checked was posted to")
	}
	select {
	case took := <-ended:
		if took >= notifyHomeCheckTimeout {
			t.Fatalf("the check ran %v, past the requester's wait", took)
		}
	case <-time.After(notifyHomeCheckTimeout):
		t.Fatal("the check was still waiting after the requester's time had passed")
	}
	if len(p.all()) != 0 {
		t.Fatalf("posts = %+v, want none", p.all())
	}
}

// TestARefusedDestinationPostDoesNotBlameTheHomeChannel: the log hint that
// names the home channel's source is for a home post alone.
func TestARefusedDestinationPostDoesNotBlameTheHomeChannel(t *testing.T) {
	t.Parallel()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	for _, destination := range []bool{true, false} {
		var logged syncBuffer
		n, err := NewSlackNotifier(errNotifyPoster{slack.SlackErrorResponse{Err: "channel_not_found"}}, "C0HOME", slog.New(slog.NewTextHandler(&logged, nil)))
		if err != nil {
			t.Fatal(err)
		}
		n.SetDestinationVerifier(func(context.Context, string) (string, error) { return "", nil })
		armedNotifier(t, n)
		if destination {
			_, err = n.postDestinationReport(ctx, destSlack, "", "Two findings.", nil, "")
		} else {
			_, err = n.postHomeReport(ctx, "C0HOME", "", "Two findings.", nil, "")
		}
		if err == nil {
			t.Fatal("the refused post was not an error")
		}
		if got := strings.Contains(logged.String(), "spec.integration.slack.homeChannel"); got == destination {
			t.Fatalf("destination %v: home-channel hint logged = %v: %s", destination, got, logged.String())
		}
	}
}

// TestAThreadDeliveryTakesNoDestination: a run whose delivery names a thread
// posts into that thread in the home channel, whatever the table holds for
// its schedule: a destination moves a schedule's own reports, never a reply
// into a thread the gateway opened.
func TestAThreadDeliveryTakesNoDestination(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	slack := &platformReporter{name: lib.NotifyPlatformSlack, home: threadedHomeID}
	r.g.setHomeReporters(slack)
	writeDestinations(t, r.g, `{"compliance-audit":{"slack":"`+destSlack+`"}}`)
	const taskID = "task-00000000000000f3"
	rec, ref, s := threadRun(taskID, threadDelivery())
	ref.TriggerOrigin, ref.TriggerStream = lib.TriggerOriginBuiltin, "compliance-audit"
	if name := builtinScheduleName(rec, ref); name != "compliance-audit" {
		t.Fatalf("the run is looked up as %q: this would not test the thread delivery's own path", name)
	}
	if r.g.deliverScheduledReport(context.Background(), rec, ref, taskID, s, "Triage: the pod is out of memory.", terminalTry{redeliverable: false, delivery: 1}) {
		t.Fatal("handed back")
	}
	got := readScheduledReport(t, r, threadDelivJob, taskID)
	if got.Status != scheduledPosted || got.ChatID != threadedHomeID || got.ThreadID != alertThreadTS {
		t.Fatalf("record = %+v, want posted in the home channel's thread %s", got, alertThreadTS)
	}
	if posts := slack.all(); len(posts) != 1 || posts[0].destination || posts[0].channel != threadedHomeID {
		t.Fatalf("posts = %+v, want one in the home channel", posts)
	}
}
