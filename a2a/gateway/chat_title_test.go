package gateway

import (
	"context"
	"fmt"
	"testing"
	"time"
)

// A chat conversation's stored title (#10221).

// startTitlesRig is startRig with channel titles on (Gateway.channelTitles),
// set before Run, for the cases that exercise the title machinery that
// production runs with off.
func startTitlesRig(t *testing.T) *rig {
	t.Helper()
	return startRigOn(t, startServer(t).ClientURL(), nil, nil, func(g *Gateway) { g.channelTitles = true })
}

func TestOnlyAChannelChatConversationIsTitledAndOnlyOnce(t *testing.T) {
	const ask = "<@U1> why is checkout failing? it was fine yesterday"
	const want = "why is checkout failing?"
	if got := conversationTitle(ask); got != want {
		t.Fatalf("conversationTitle = %q, want %q", got, want)
	}
	// want is the title at the default switch (only open channels);
	// private the title with titlePrivateChannels on.
	for name, tc := range map[string]struct {
		key, kind     string
		channel, open bool
		backend       string
		want, private string
	}{
		"slack public channel":   {"slack:C1/1700000000.000100", "group", true, true, slackBackend, want, want},
		"slack private channel":  {"slack:G2/1700000000.000100", "group", true, false, slackBackend, "", want},
		"gchat open space":       {"gchat:space/AAA/threads/t1", "group", true, true, gchatBackend, want, want},
		"gchat private space":    {"gchat:space/BBB/threads/t1", "group", true, false, gchatBackend, "", want},
		"discord thread":         {"discord:g1/t1", "group", true, false, discordBackend, "", want},
		"teams standard channel": {"teams:19:abc/1", "group", true, true, teamsBackend, want, want},
		"teams private channel":  {"teams:19:priv/1", "group", true, false, teamsBackend, "", want},
		"slack group DM (mpim)":  {"slack:G1/1700000000.000100", "group", false, false, slackBackend, "", ""},
		"gchat GROUP_CHAT":       {"gchat:space/GC1", "group", false, false, gchatBackend, "", ""},
		"teams group chat":       {"teams:19:gc@thread.v2", "group", false, false, teamsBackend, "", ""},
		"group DM marked open":   {"slack:G3/1700000000.000100", "group", false, true, slackBackend, "", ""},
		"slack DM":               {"slack:D1/1700000000.000100", "dm", false, false, slackBackend, "", ""},
		"DM marked a channel":    {"slack:D1/1700000000.000200", "dm", true, true, slackBackend, "", ""},
		"gchat DM":               {"gchat:dm/AAA", "dm", false, false, gchatBackend, "", ""},
		"console":                {"console:" + crTokenA, "dm", false, false, consoleBackend, "", ""},
		"console as channel":     {"console:" + crTokenA, "group", true, true, consoleBackend, "", ""},
		"trigger":                {"trigger:schedule/ns/nightly", "group", true, true, "trigger", "", ""},
		"inject":                 {"inject:run-1", "group", true, true, injectBackend, "", ""},
		"a2a door":               {"a2a:ctx-1", "dm", false, false, a2aBackend, "", ""},
		"door on chat key":       {"slack:C1/1", "group", true, true, injectBackend, "", ""},
		"wrong chat prefix":      {"slack:C1/1", "group", true, true, gchatBackend, "", ""},
	} {
		rec := &SessionRecord{Key: tc.key, Kind: tc.kind, Channel: tc.channel, Open: tc.open}
		titleChatConversation(rec, tc.backend, ask, true)
		if rec.Title != tc.want {
			t.Errorf("%s: title %q, want %q", name, rec.Title, tc.want)
		}
		rec = &SessionRecord{Key: tc.key, Kind: tc.kind, Channel: tc.channel, Open: tc.open}
		titleChatConversationAt(rec, tc.backend, ask, true)
		if rec.Title != tc.private {
			t.Errorf("%s, private channels titled: title %q, want %q", name, rec.Title, tc.private)
		}
	}

	// Set once: a later ask keeps the first title.
	rec := &SessionRecord{Key: "slack:C1/1", Kind: "group", Channel: true, Open: true}
	titleChatConversation(rec, slackBackend, ask, true)
	titleChatConversation(rec, slackBackend, "something else entirely", true)
	if rec.Title != want {
		t.Errorf("after a second ask: title %q, want the first ask's %q", rec.Title, want)
	}
	// An ask that sanitizes to nothing leaves it for the next one.
	rec = &SessionRecord{Key: "slack:C1/2", Kind: "group", Channel: true, Open: true}
	titleChatConversation(rec, slackBackend, "<https://example.com/x> <@U1>", true)
	if rec.Title != "" {
		t.Fatalf("an ask of a bare link and a mention titled %q", rec.Title)
	}
	titleChatConversation(rec, slackBackend, "restart the canary", true)
	if rec.Title != "restart the canary" {
		t.Errorf("the next ask titled %q, want %q", rec.Title, "restart the canary")
	}
}

// Through the turn path: a stop with nothing running and a refused ask
// title nothing; the first ask that starts a task titles the conversation.
// The rig's adapter hands its messages over as written, so Channel stands
// for what a real adapter reads off the platform.
func TestAGroupConversationIsTitledByItsFirstAdmittedAsk(t *testing.T) {
	t.Parallel()
	r := startTitlesRig(t)
	conv := "discord:g1/t-title"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", Channel: true, Open: true, AuthorID: "1001", MessageID: "m-0", Text: "stop"}
	rec := waitForRecord(t, r, conv, "the stop's record write", func(rec *SessionRecord) bool { return !rec.LastUserMessage.IsZero() })
	if rec.Title != "" {
		t.Fatalf("a stop with nothing running titled the conversation %q", rec.Title)
	}
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", Channel: true, Open: true, AuthorID: "1001", MessageID: "m-1", Text: "how is the fleet? check every cluster"}
	r.awaitTask(t, "platform")
	waitForRecord(t, r, conv, "the title from the first ask", func(rec *SessionRecord) bool { return rec.Title == "how is the fleet?" })
}

func TestARefusedAskDoesNotTitleTheConversation(t *testing.T) {
	t.Parallel()
	r := startTitlesRig(t)
	deleteCapBucket(t, r.url)
	conv := "discord:g1/t-title-refused"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", Channel: true, Open: true, AuthorID: "1001", MessageID: "m-1", Text: "do a thing"}
	// The refused turn's record write is its only one, after the refusal.
	rec := waitForRecord(t, r, conv, "the refused turn's record write", func(rec *SessionRecord) bool { return !rec.LastUserMessage.IsZero() })
	if len(rec.Tasks) != 0 {
		t.Fatalf("the mint failure started a task: %+v", rec.Tasks)
	}
	if rec.Title != "" {
		t.Fatalf("a refused ask titled the conversation %q", rec.Title)
	}
}

func TestADMIsNeverTitled(t *testing.T) {
	t.Parallel()
	r := startTitlesRig(t)
	ctx := context.Background()
	dm, group := "discord:dm/c-title", "discord:g1/t-title-beside"
	r.adapter.inbox <- InboundMessage{Conversation: dm, Kind: "dm", AuthorID: "1001", MessageID: "m-1", Text: "my private question about payroll"}
	r.adapter.inbox <- InboundMessage{Conversation: group, Kind: "group", Channel: true, Open: true, AuthorID: "1001", MessageID: "m-2", Text: "a group question"}
	// The open channel conversation beside it is titled, so the turn path ran.
	waitForRecord(t, r, group, "the channel's title", func(rec *SessionRecord) bool { return rec.Title == "a group question" })
	waitForRecord(t, r, dm, "the DM's task", func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 })
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		rec, err := r.g.reg.Get(ctx, dm)
		if err != nil || rec == nil {
			t.Fatalf("read the DM's record: %v", err)
		}
		if rec.Title != "" {
			t.Fatalf("a DM was titled %q", rec.Title)
		}
		time.Sleep(100 * time.Millisecond)
	}
}

// A group DM arrives with Kind "group" but no Channel mark: through the turn
// path it is never titled, beside a channel conversation that is.
func TestAGroupDMIsNeverTitled(t *testing.T) {
	t.Parallel()
	r := startTitlesRig(t)
	ctx := context.Background()
	gdm, channel := "discord:g1/t-group-dm", "discord:g1/t-channel"
	r.adapter.inbox <- InboundMessage{Conversation: gdm, Kind: "group", AuthorID: "1001", MessageID: "m-1", Text: "our private plans"}
	r.adapter.inbox <- InboundMessage{Conversation: channel, Kind: "group", Channel: true, Open: true, AuthorID: "1001", MessageID: "m-2", Text: "a channel question"}
	waitForRecord(t, r, channel, "the channel's title", func(rec *SessionRecord) bool { return rec.Title == "a channel question" && rec.Channel && rec.Open })
	waitForRecord(t, r, gdm, "the group DM's task", func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 })
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		rec, err := r.g.reg.Get(ctx, gdm)
		if err != nil || rec == nil {
			t.Fatalf("read the group DM's record: %v", err)
		}
		if rec.Title != "" || rec.Channel {
			t.Fatalf("a group DM was titled %q (channel %v)", rec.Title, rec.Channel)
		}
		time.Sleep(100 * time.Millisecond)
	}
}

// An ask that may hold a credential gives no title at all, never a redacted
// one; a clean ask after it titles the conversation.
func TestAnAskThatMayHoldACredentialGivesNoTitle(t *testing.T) {
	for name, ask := range map[string]string{
		"AWS access key":         "why does AKIAIOSFODNN7EXAMPLE fail to list buckets? it worked",
		"GitHub token":           "is ghp_abcdefghijklmnopqrstuvwxyz0123456789 still valid? asking for CI",
		"bearer string":          "curl with Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJlc2lnbmF0dXJl returns 401?",
		"Azure-style secret":     "why does Q8s~Yk2Pz.Lm4Nn7Rr0Tt3Vv6Xx9Zz1Bb5Dd8Ff fail to authenticate?",
		"api key after its name": "the api key is Zx81kQ.Pq09mN.Lt55vB.Rr02 and calls fail",
		"password phrase":        "my password is hunter2-Correct-Horse why does login fail?",
		"Basic auth header":      "curl -H 'Authorization: Basic dXNlcjpwYXNzd29yZA==' returns 401?",
		"combining mark in key":  "why does AKIAIOSF\u0301ODNN7EXAMPLE fail to list buckets?",
		"spacing mark in key":    "check AKIA\u0903IOSFODNN7EXAMPLE please",
		"enclosing mark in key":  "check AKIA\u20DDIOSFODNN7EXAMPLE please",
		// Full-width forms the scrubber doesn't read in the ask, which the
		// sanitizer's NFKC turns into a key it does read in the title.
		"full-width key": "why does ＡＫＩＡＩＯＳＦＯＤＮＮ７ＥＸＡＭＰＬＥ fail to list buckets?",
	} {
		rec := &SessionRecord{Key: "slack:C1/1", Kind: "group", Channel: true, Open: true}
		titleChatConversation(rec, slackBackend, ask, true)
		if rec.Title != "" {
			t.Errorf("%s: titled %q", name, rec.Title)
		}
		titleChatConversation(rec, slackBackend, "restart the canary in prod", true)
		if rec.Title != "restart the canary in prod" {
			t.Errorf("%s: the clean ask after it titled %q", name, rec.Title)
		}
	}
}

// Through the turn path, a click on an option and a message action start a
// task but title nothing: their text is a button's, or someone else's
// message quoted.
func TestAClickOrAMessageActionDoesNotTitle(t *testing.T) {
	t.Parallel()
	r := startTitlesRig(t)
	for _, msg := range []InboundMessage{
		{Conversation: "discord:g1/t-click", Click: true, Text: "Restart the pod"},
		{Conversation: "discord:g1/t-shortcut", Shortcut: true, Text: "about this message: the build broke"},
	} {
		msg.Kind, msg.Channel, msg.Open, msg.AuthorID, msg.MessageID = "group", true, true, "1001", "m-"+msg.Conversation
		r.adapter.inbox <- msg
		rec := waitForRecord(t, r, msg.Conversation, "the task of "+msg.Conversation, func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 })
		// The record write after the task is routeTurn's last; poll past it.
		deadline := time.Now().Add(time.Second)
		for time.Now().Before(deadline) {
			if rec.Title != "" {
				t.Fatalf("%s was titled %q", msg.Conversation, rec.Title)
			}
			time.Sleep(100 * time.Millisecond)
			var err error
			if rec, err = r.g.reg.Get(context.Background(), msg.Conversation); err != nil || rec == nil {
				t.Fatalf("read %s: %v", msg.Conversation, err)
			}
		}
	}
}

// "/new" on a conversation whose session opt-in it keeps carries where the
// adapter placed it, and not its title.
func TestKeepOptInCarriesTheChannelMarks(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	openAt := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	created, last := openAt.Add(-48*time.Hour), openAt.Add(-24*time.Hour)
	old := &SessionRecord{Key: "slack:C9/1", Kind: "group", Channel: true, Open: true, OpenAt: openAt, Title: "old title", SessionRouted: true, Addressee: "chat-abc", Profile: sessionProfile,
		CreatedAt: created, LastActivity: last}
	r.g.keepOptIn(ctx, old)
	rec, err := r.g.reg.Get(ctx, old.Key)
	if err != nil || rec == nil {
		t.Fatalf("the kept record: %v %v", rec, err)
	}
	if !rec.CreatedAt.Equal(created) || !rec.PrevActivity.Equal(last) || !rec.LastActivity.After(last) {
		t.Errorf("kept record: created %v, prev %v, last %v; want its creation kept and its last activity as the previous", rec.CreatedAt, rec.PrevActivity, rec.LastActivity)
	}
	if !rec.Channel || !rec.Open || !rec.OpenAt.Equal(openAt) || rec.Title != "" {
		t.Errorf("kept record: channel %v open %v at %v, title %q, want the marks, their time and no title", rec.Channel, rec.Open, rec.OpenAt, rec.Title)
	}
}

// "/new" on a thread whose last turn saw its channel private keeps that word
// and its time, so an older thread of the channel that saw it open stays
// listed without its title.
func TestNewOnAThreadThatSawItsChannelPrivateKeepsItClosed(t *testing.T) {
	t.Parallel()
	r := startTitlesRig(t)
	ctx := context.Background()
	t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	open := &SessionRecord{Key: "slack:C5/100.1", Kind: "group", Channel: true, Open: true, OpenAt: t0, Title: "how is the canary?", LastActivity: t0}
	closed := &SessionRecord{Key: "slack:C5/200.1", Kind: "group", Channel: true, OpenAt: t0.Add(time.Minute), SessionRouted: true, Addressee: "chat-abc", Profile: sessionProfile, LastActivity: t0.Add(time.Minute)}
	r.g.keepOptIn(ctx, closed)
	kept, err := r.g.reg.Get(ctx, closed.Key)
	if err != nil || kept == nil {
		t.Fatalf("the kept record: %v %v", kept, err)
	}
	for _, c := range consoleChats(crPS, []*SessionRecord{open, kept}, 0, t0.Add(time.Hour), true).Chats {
		if c.ID == consoleChatID(crPS, open.Key) && c.Title != "" {
			t.Fatalf("after /new on the thread that saw C5 private, the open thread lists %q", c.Title)
		}
	}
}

// "/new" on an ordinary thread (no opt-in, no owner) whose record is the only
// one saying its channel went private keeps that word: otherwise an older
// thread that saw the channel open would be its newest witness again, and its
// title would be listed until a later turn in the channel placed a record.
func TestNewOnAnOrdinaryThreadKeepsItsChannelsPrivateWord(t *testing.T) {
	t.Parallel()
	r := startTitlesRig(t)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	open := &SessionRecord{Key: "slack:C7/100.1", ContextID: "ctx-a", Kind: "group", Channel: true, Open: true, OpenAt: t0, Title: "how is the canary?", LastActivity: t0, CreatedAt: t0}
	closed := &SessionRecord{Key: "slack:C7/200.1", ContextID: "ctx-b", Kind: "group", Channel: true, OpenAt: t0.Add(time.Minute), LastActivity: t0.Add(time.Minute), CreatedAt: t0.Add(time.Minute)}
	for _, rec := range []*SessionRecord{open, closed} {
		if err := r.g.reg.Create(ctx, rec); err != nil {
			t.Fatalf("seed %s: %v", rec.Key, err)
		}
	}
	if !r.g.startFresh(ctx, closed, "") {
		t.Fatal("/new on the private thread did not start fresh")
	}
	recs, err := r.g.reg.Sessions(ctx)
	if err != nil {
		t.Fatalf("sessions: %v", err)
	}
	for _, c := range consoleChats(crPS, recs, 0, time.Now(), true).Chats {
		if c.ID == consoleChatID(crPS, open.Key) && c.Title != "" {
			t.Fatalf("after /new on the thread that saw C7 private, the open thread lists %q", c.Title)
		}
	}
	kept, err := r.g.reg.Get(ctx, closed.Key)
	if err != nil || kept == nil {
		t.Fatalf("after /new the private thread has no record (%v): its private word went with it", err)
	}
	if !kept.Channel || kept.Open || !kept.OpenAt.Equal(closed.OpenAt) || kept.ContextID == closed.ContextID || kept.SessionRouted {
		t.Errorf("kept record %+v: want the private mark and its time, a new context, and the mint's route", kept)
	}
}

// A record that says its channel is private with no time closes the channel
// whatever newer records say: a lost time can only hide titles.
func TestAnUndatedPrivateRecordClosesItsChannel(t *testing.T) {
	t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	open := &SessionRecord{Key: "slack:C6/100.1", Kind: "group", Channel: true, Open: true, OpenAt: t0, Title: "is the queue draining?", LastActivity: t0}
	undated := &SessionRecord{Key: "slack:C6/50.1", Kind: "group", Channel: true}
	for _, recs := range [][]*SessionRecord{{open, undated}, {undated, open}} {
		for _, c := range consoleChats(crPS, recs, 0, t0.Add(time.Hour), true).Chats {
			if c.ID == consoleChatID(crPS, open.Key) && c.Title != "" {
				t.Errorf("beside an undated private record, the open thread lists %q", c.Title)
			}
		}
	}
	// An undated record of another channel closes nothing here.
	elsewhere := &SessionRecord{Key: "slack:C7/50.1", Kind: "group", Channel: true}
	found := false
	for _, c := range consoleChats(crPS, []*SessionRecord{open, elsewhere}, 0, t0.Add(time.Hour), true).Chats {
		if c.ID == consoleChatID(crPS, open.Key) {
			found = c.Title == open.Title
		}
	}
	if !found {
		t.Error("an undated record of another channel hid this one's title")
	}
}

// noteChannel: a message that places the conversation marks it a channel for
// good and says whether it is open now; one that places nothing changes
// neither.
func TestNoteChannelFollowsTheAdaptersWord(t *testing.T) {
	rec := &SessionRecord{}
	noteChannel(rec, InboundMessage{Channel: true, Open: true})
	if !rec.Channel || !rec.Open {
		t.Fatalf("after an open channel's message: %+v", rec)
	}
	noteChannel(rec, InboundMessage{Click: true})
	if !rec.Channel || !rec.Open {
		t.Fatalf("a click changed the marks: %+v", rec)
	}
	noteChannel(rec, InboundMessage{Channel: true})
	if !rec.Channel || rec.Open {
		t.Fatalf("after the channel was made private: %+v", rec)
	}
}

// A placing turn's state time is when the platform says it was sent, not
// when the gateway got to it: a turn sent before a newer one saw the channel
// made private, delivered late, reopens nothing, on its own record or in a
// new thread of the channel.
func TestALateTurnDoesNotReopenAChannelMadePrivate(t *testing.T) {
	a := newTestSlackAdapter(&fakeSlackAPI{})
	t0 := time.Date(2026, 12, 18, 10, 0, 0, 0, time.UTC)
	ts := func(at time.Time) string { return fmt.Sprintf("%d.000100", at.Unix()) }
	place := func(rec *SessionRecord, channelType, sent string, processed time.Time) {
		msg, ok := a.inbound(context.Background(), slackMsg(channelType, "C3", "U1", "<@UBOT> hello", sent, ""))
		if !ok {
			t.Fatalf("%s at %s: not delivered", channelType, sent)
		}
		if msg.SentAt.IsZero() {
			t.Fatalf("a Slack message's SentAt is unset: %+v", msg)
		}
		rec.Key, rec.Kind, rec.LastActivity = msg.Conversation, msg.Kind, processed
		noteChannelAt(rec, msg, processed)
	}
	open := &SessionRecord{}
	place(open, "channel", ts(t0), t0.Add(time.Second))
	titleChatConversationAt(open, slackBackend, "how is the canary doing?", false)
	closed := &SessionRecord{}
	place(closed, "group", ts(t0.Add(2*time.Minute)), t0.Add(2*time.Minute+time.Second))
	// Sent at +1m, while C3 was still public, and processed at +5m.
	late := &SessionRecord{}
	place(late, "channel", ts(t0.Add(time.Minute)), t0.Add(5*time.Minute))
	if !late.OpenAt.Equal(t0.Add(time.Minute).Add(100 * time.Microsecond)) {
		t.Errorf("the late turn's state time %v, want when it was sent", late.OpenAt)
	}
	for _, c := range consoleChats(crPS, []*SessionRecord{open, closed, late}, 0, t0.Add(time.Hour), true).Chats {
		if c.Title != "" {
			t.Errorf("after a late turn sent before C3 went private, %q is listed", c.Title)
		}
	}
	// On the record that already saw the channel private, the late turn
	// changes nothing.
	msg, _ := a.inbound(context.Background(), slackMsg("channel", "C3", "U1", "<@UBOT> hi", ts(t0.Add(time.Minute)), ""))
	noteChannelAt(closed, msg, t0.Add(6*time.Minute))
	if closed.Open || !closed.OpenAt.Equal(t0.Add(2*time.Minute).Add(100*time.Microsecond)) {
		t.Errorf("a late older turn rewrote the record's state: open %v at %v", closed.Open, closed.OpenAt)
	}
	// A message with no send time, or one after now, is placed at now.
	rec := &SessionRecord{}
	noteChannelAt(rec, InboundMessage{Channel: true, Open: true, SentAt: t0.Add(time.Hour)}, t0)
	if !rec.OpenAt.Equal(t0) {
		t.Errorf("a send time after now gave state time %v, want now", rec.OpenAt)
	}
}

// Google Chat's message createTime is the turn's send time.
func TestGchatTurnCarriesItsCreateTime(t *testing.T) {
	a := newTestGchatAdapter(t)
	ev := gchatMsg("spaces/S1", "SPACE", "THREADED_MESSAGES", "spaces/S1/threads/T9", "spaces/S1/messages/M9", "@Kage x", " x", "u1@example.com", "HUMAN")
	ev.Message.CreateTime = "2026-12-18T10:01:02.345678Z"
	msg, reason := a.classify(ev)
	if reason != "" {
		t.Fatalf("refused: %s", reason)
	}
	if want := time.Date(2026, 12, 18, 10, 1, 2, 345678000, time.UTC); !msg.SentAt.Equal(want) {
		t.Errorf("SentAt %v, want %v", msg.SentAt, want)
	}
}

// After a rollback, an older gateway rewrites a record whole and drops its
// Channel, Open and OpenAt. Rolled forward, that record, active after the
// newest open witness's time, is an undated private witness: its turn may
// have seen the channel made private, so an older open thread stays
// untitled. One active before the witness, a DM, or one of another channel
// closes nothing.
func TestARecordStrippedByAnOlderGatewayKeepsItsChannelClosed(t *testing.T) {
	t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	open := &SessionRecord{Key: "slack:C8/100.1", Kind: "group", Channel: true, Open: true, OpenAt: t0, Title: "is the rollout stuck?", LastActivity: t0}
	title := func(recs ...*SessionRecord) string {
		for _, c := range consoleChats(crPS, recs, 0, t0.Add(2*time.Hour), true).Chats {
			if c.ID == consoleChatID(crPS, open.Key) {
				return c.Title
			}
		}
		t.Fatalf("the open thread is not listed among %d records", len(recs))
		return ""
	}
	stripped := &SessionRecord{Key: "slack:C8/200.1", Kind: "group", LastActivity: t0.Add(time.Hour)}
	for _, recs := range [][]*SessionRecord{{open, stripped}, {stripped, open}} {
		if got := title(recs...); got != "" {
			t.Errorf("beside a record of C8 stripped of its marks and active after the open witness, the open thread lists %q", got)
		}
	}
	for _, c := range []struct {
		name string
		rec  *SessionRecord
	}{
		{"stripped, active before the witness", &SessionRecord{Key: "slack:C8/50.1", Kind: "group", LastActivity: t0.Add(-time.Hour)}},
		{"a DM", &SessionRecord{Key: slackDMPrefix + "D8", Kind: "dm", LastActivity: t0.Add(time.Hour)}},
		{"another channel's", &SessionRecord{Key: "slack:C9/200.1", Kind: "group", LastActivity: t0.Add(time.Hour)}},
		{"placed open by this gateway", &SessionRecord{Key: "slack:C8/300.1", Kind: "group", Channel: true, Open: true, OpenAt: t0.Add(time.Hour), LastActivity: t0.Add(time.Hour)}},
	} {
		if got := title(open, c.rec); got != open.Title {
			t.Errorf("%s: the open thread lists %q, want %q", c.name, got, open.Title)
		}
	}
}

// A real turn's platform data undoes the shortcut's id-only guess: a turn
// that reads the conversation as a group DM clears its channel marks, and
// one that reads it as a channel clears its group DM mark.
func TestATurnsPlacementReplacesAnEarlierGuess(t *testing.T) {
	t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	rec := &SessionRecord{Key: "slack:C4/100.1", Kind: "group"}
	noteChannelAt(rec, InboundMessage{Channel: true, Open: true, SentAt: t0}, t0)
	noteChannelAt(rec, InboundMessage{GroupDM: true}, t0.Add(time.Minute))
	if rec.Channel || rec.Open || !rec.OpenAt.IsZero() || !rec.GroupDM {
		t.Errorf("after a group DM's turn: channel %v open %v at %v group DM %v, want a group DM and no channel marks", rec.Channel, rec.Open, rec.OpenAt, rec.GroupDM)
	}
	if !consoleChatDirect(rec) {
		t.Error("after a group DM's turn, the record is not listed as direct")
	}
	noteChannelAt(rec, InboundMessage{Channel: true, SentAt: t0.Add(2 * time.Minute)}, t0.Add(2*time.Minute))
	if !rec.Channel || rec.Open || rec.GroupDM {
		t.Errorf("after a private channel's turn: channel %v open %v group DM %v, want a private channel and no group DM mark", rec.Channel, rec.Open, rec.GroupDM)
	}
	if consoleChatDirect(rec) {
		t.Error("after a channel's turn, the record is still listed as direct")
	}
}
