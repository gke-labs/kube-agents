package gateway

import (
	"context"
	"maps"
	"slices"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Channel titles are off in production (#10221): no turn titles a channel
// conversation and the chats op lists every row without a title, until
// titles have a design that confirms a channel's openness at read time. The
// title machinery stays tested with titles on (startTitlesRig, the titles
// argument and fakeConsoleReader.titles).

// A gateway New builds has titles off.
func TestAGatewayHasChannelTitlesOffByDefault(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	if r.g.channelTitles {
		t.Fatal("a new gateway titles channel conversations: titles wait on a design that confirms a channel's openness at read time")
	}
	if (gatewayConsoleReader{g: r.g}).channelTitles() {
		t.Fatal("the gateway's console reader lists channel titles")
	}
}

// (a) A turn that starts a task in an open channel stores no title on the
// record.
func TestATurnInAnOpenChannelStoresNoTitleByDefault(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/t-titles-off"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", Channel: true, Open: true, AuthorID: "1001", MessageID: "m-1", Text: "how is the fleet? check every cluster"}
	r.awaitTask(t, "platform")
	rec := waitForRecord(t, r, conv, "the turn's task", func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 && rec.Channel && rec.Open })
	// The record write after the task is routeTurn's last; poll past it.
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		if rec.Title != "" {
			t.Fatalf("an open channel's turn stored the title %q with titles off", rec.Title)
		}
		time.Sleep(100 * time.Millisecond)
		var err error
		if rec, err = r.g.reg.Get(context.Background(), conv); err != nil || rec == nil {
			t.Fatalf("read %s: %v", conv, err)
		}
	}
}

// titlesOnReader is a console reader with channel titles on.
type titlesOnReader struct{ consoleReader }

func (titlesOnReader) channelTitles() bool { return true }

// untitled is page with every title blanked.
func untitled(page []lib.ConsoleChat) []lib.ConsoleChat {
	out := slices.Clone(page)
	for i := range out {
		out[i].Title = ""
	}
	return out
}

// (b) The chats op, at the gateway's default, lists no title for any row,
// even for records that already hold one (stored before) in channels whose
// records say open. (c) Every row is otherwise the one titles on gives:
// channel rows and the direct aggregates.
func TestTheChatsOpListsNoTitleByDefault(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	keys := newCRKeys(t)
	now := time.Now().UTC()
	at := func(minutes int) time.Time { return now.Add(-time.Duration(minutes) * time.Minute) }
	recs := chatsFixture(at)
	var reader consoleReader = fakeConsoleReader{recs: recs, titles: r.g.channelTitles}
	ask := crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, "alice", nil)})

	off := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadChats, ask)
	if off.Code != "" || off.More || len(off.Chats) != chatsFixtureAggregateRows {
		t.Fatalf("chats = %+v, want a full page of %d rows", off, chatsFixtureAggregateRows)
	}
	for _, c := range off.Chats {
		if c.Title != "" {
			t.Errorf("row %+v is listed with a title with titles off", c)
		}
	}
	on := consoleRead(context.Background(), keys.v, crPS, titlesOnReader{reader}, lib.ConsoleReadChats, ask)
	checkChatsPage(t, on, recs, now, false, true)
	if !slices.Equal(off.Chats, untitled(on.Chats)) {
		t.Errorf("with titles off the rows are\n%+v\nwant titles on's without their titles\n%+v", off.Chats, untitled(on.Chats))
	}

	// The same through the page builders the op uses.
	all := slices.Collect(maps.Values(recs))
	for _, aggregate := range []bool{true, false} {
		offPage := consoleChatsAt(crPS, all, 0, now, r.g.channelTitles, titlePrivateChannels, aggregate).Chats
		onPage := consoleChatsAt(crPS, all, 0, now, true, titlePrivateChannels, aggregate).Chats
		if !slices.Equal(offPage, untitled(onPage)) {
			t.Errorf("aggregate %v: with titles off the rows are %+v, want %+v", aggregate, offPage, untitled(onPage))
		}
	}
}

// (c) The hour's frozen direct aggregates are served the same with titles
// off: the first read of the hour freezes them, and a read with titles on
// gets the same rows, titles aside.
func TestTheChatsFreezeIsTheSameWithTitlesOff(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	log, _ := freezeLog()
	now := time.Now().UTC()
	at := func(minutes int) time.Time { return now.Add(-time.Duration(minutes) * time.Minute) }
	recs := slices.Collect(maps.Values(chatsFixture(at)))
	off := consoleChatsFrozen(context.Background(), kvDirectChatsFreezer{b.reg, log}, crPS, recs, 0, now, channelTitlesDefault).Chats
	for _, c := range off {
		if c.Title != "" {
			t.Errorf("row %+v is listed with a title with titles off", c)
		}
	}
	if _, ok := directRow(off, slackBackend); !ok {
		t.Fatalf("no frozen slack direct row in %+v", off)
	}
	on := consoleChatsFrozen(context.Background(), kvDirectChatsFreezer{b.reg, log}, crPS, recs, 0, now, true).Chats
	if !slices.Equal(off, untitled(on)) {
		t.Errorf("frozen page with titles off\n%+v\nwant titles on's without their titles\n%+v", off, untitled(on))
	}
}

// With titles off, "/new" on an ordinary thread that saw its channel private
// leaves no record: the private word is kept only for titles.
func TestNewOnAPrivateThreadKeepsNoRecordWithTitlesOff(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	closed := &SessionRecord{Key: "slack:C8/200.1", ContextID: "ctx-b", Kind: "group", Channel: true, OpenAt: t0, LastActivity: t0, CreatedAt: t0}
	if err := r.g.reg.Create(ctx, closed); err != nil {
		t.Fatalf("seed: %v", err)
	}
	if !r.g.startFresh(ctx, closed, "") {
		t.Fatal("/new on the private thread did not start fresh")
	}
	if kept, err := r.g.reg.Get(ctx, closed.Key); err != nil || kept != nil {
		t.Fatalf("after /new with titles off the private thread has a record %+v (%v), want none", kept, err)
	}
}
