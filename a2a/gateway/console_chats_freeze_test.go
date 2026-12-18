package gateway

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// freezeBus is a provisioned bus and a registry on it, with the bucket the
// registry reads (for a test to look at the keys directly).
type freezeBus struct {
	url string
	reg *Registry
	kv  jetstream.KeyValue
}

func startFreezeBus(t *testing.T) *freezeBus {
	t.Helper()
	url := startServer(t).ClientURL()
	provision(t, url)
	b := &freezeBus{url: url, reg: freezeRegistry(t, url)}
	kv, err := b.reg.kv(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	b.kv = kv
	return b
}

// freezeRegistry is a registry on its own connection to url: another
// replica, or the same gateway after a restart.
func freezeRegistry(t *testing.T, url string) *Registry {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	client, err := connectClientTest(ctx, url, lib.WithName("freeze-test"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	return NewRegistry(client)
}

func freezeLog() (*slog.Logger, *lockedBuffer) {
	buf := &lockedBuffer{}
	return slog.New(slog.NewTextHandler(buf, nil)), buf
}

// frozenPage is the chats op's page at now through a freezer on reg.
func frozenPage(t *testing.T, reg *Registry, recs []*SessionRecord, now time.Time) []lib.ConsoleChat {
	t.Helper()
	log, _ := freezeLog()
	return consoleChatsFrozen(context.Background(), kvDirectChatsFreezer{reg: reg, log: log}, crPS, recs, 0, now).Chats
}

func directRow(page []lib.ConsoleChat, backend string) (lib.ConsoleChat, bool) {
	for _, c := range page {
		if c.Backend == backend && c.Kind == sessionKindDM && c.Count > 0 {
			return c, true
		}
	}
	return lib.ConsoleChat{}, false
}

var freezeHour = time.Date(2026, 12, 18, 14, 0, 0, 0, time.UTC)

// freezeDMs is n Slack DMs last active ten minutes apart from 13:00, the
// hour before freezeHour, each created an hour before its activity.
func freezeDMs(n int) []*SessionRecord {
	var out []*SessionRecord
	for i := range n {
		at := freezeHour.Add(-time.Hour + time.Duration(i*10)*time.Minute)
		out = append(out, &SessionRecord{Key: "slack:D" + string(rune('A'+i)) + "/1", Kind: sessionKindDM, CreatedAt: at.Add(-time.Hour), LastActivity: at})
	}
	return out
}

// (a) A direct record deleted mid-hour, by /new or the reap, leaves the
// hour's count and time as the first read stored them; the next hour shows
// the deletion.
func TestADirectRecordDeletedMidHourChangesNothingUntilTheHourTurns(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	recs := freezeDMs(3)
	first, ok := directRow(frozenPage(t, b.reg, recs, freezeHour.Add(5*time.Minute)), slackBackend)
	if !ok || first.Count != 3 || !first.LastActivity.Equal(freezeHour.Add(-time.Hour)) {
		t.Fatalf("first read = %+v (found %v), want 3 and 13:00", first, ok)
	}
	// The latest DM is deleted.
	after := recs[:2]
	got, ok := directRow(frozenPage(t, b.reg, after, freezeHour.Add(40*time.Minute)), slackBackend)
	if !ok || got != first {
		t.Errorf("after a delete mid-hour = %+v (found %v), want %+v", got, ok, first)
	}
	next, ok := directRow(frozenPage(t, b.reg, after, freezeHour.Add(time.Hour+time.Minute)), slackBackend)
	if !ok || next.Count != 2 {
		t.Errorf("the next hour = %+v (found %v), want the deletion shown", next, ok)
	}
	// Every record gone later that hour: still the stored 2.
	if got, ok := directRow(frozenPage(t, b.reg, nil, freezeHour.Add(time.Hour+30*time.Minute)), slackBackend); !ok || got != next {
		t.Errorf("all deleted, same hour = %+v (found %v), want %+v", got, ok, next)
	}
}

// (b) A conversation that becomes known direct mid-hour (a turn marks a
// group DM) joins the count only in the next hour, including on a backend
// that had no direct row when the hour was frozen.
func TestAConversationMarkedDirectMidHourJoinsOnlyNextHour(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	dms := freezeDMs(1)
	old := freezeHour.Add(-3 * time.Hour)
	slackGroup := &SessionRecord{Key: "slack:G1/1", Kind: "group", CreatedAt: old, LastActivity: old}
	discordGroup := &SessionRecord{Key: "discord:g/1", Kind: "group", CreatedAt: old, LastActivity: old}
	recs := append(slices.Clone(dms), slackGroup, discordGroup)
	page := frozenPage(t, b.reg, recs, freezeHour.Add(time.Minute))
	first, ok := directRow(page, slackBackend)
	if !ok || first.Count != 1 {
		t.Fatalf("first read = %+v (found %v), want the DM alone", first, ok)
	}
	if _, ok := directRow(page, discordBackend); ok {
		t.Fatal("discord has a direct row before any conversation is direct")
	}
	noteChannelAt(slackGroup, InboundMessage{GroupDM: true}, freezeHour.Add(20*time.Minute))
	noteChannelAt(discordGroup, InboundMessage{GroupDM: true}, freezeHour.Add(20*time.Minute))
	page = frozenPage(t, b.reg, recs, freezeHour.Add(30*time.Minute))
	if got, ok := directRow(page, slackBackend); !ok || got != first {
		t.Errorf("marked mid-hour: slack = %+v (found %v), want %+v", got, ok, first)
	}
	if got, ok := directRow(page, discordBackend); ok {
		t.Errorf("marked mid-hour: discord = %+v, want no row until the hour turns", got)
	}
	page = frozenPage(t, b.reg, recs, freezeHour.Add(time.Hour+time.Minute))
	if got, ok := directRow(page, slackBackend); !ok || got.Count != 2 {
		t.Errorf("next hour: slack = %+v (found %v), want 2", got, ok)
	}
	if got, ok := directRow(page, discordBackend); !ok || got.Count != 1 {
		t.Errorf("next hour: discord = %+v (found %v), want 1", got, ok)
	}
}

// (c) Replicas racing on the hour's first read all serve the one stored
// value; a registry that starts after the write (another replica, or a
// restart) serves it too, not its own computation.
func TestReplicasAndARestartServeTheStoredAggregate(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	const readers = 8
	regs := make([]*Registry, readers)
	for i := range regs {
		regs[i] = freezeRegistry(t, b.url)
	}
	got := make([]frozenDirectChats, readers)
	errs := make([]error, readers)
	created := make([]bool, readers)
	var wg sync.WaitGroup
	start := make(chan struct{})
	for i := range readers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			// Each computed a different live value.
			got[i], created[i], errs[i] = regs[i].FreezeDirectChats(context.Background(), slackBackend, freezeHour, frozenDirectChats{Count: i + 1})
		}()
	}
	close(start)
	wg.Wait()
	winners := 0
	for i := range readers {
		if errs[i] != nil {
			t.Fatalf("reader %d: %v", i, errs[i])
		}
		if got[i] != got[0] {
			t.Errorf("reader %d served %+v, reader 0 %+v", i, got[i], got[0])
		}
		if created[i] {
			winners++
		}
	}
	if winners != 1 {
		t.Errorf("%d readers stored the hour's value, want 1", winners)
	}

	// A registry started after the write: its own records say otherwise.
	restarted := freezeRegistry(t, b.url)
	row, ok := directRow(frozenPage(t, restarted, freezeDMs(12), freezeHour.Add(50*time.Minute)), slackBackend)
	if !ok || row.Count != got[0].Count {
		t.Errorf("a restarted registry serves %+v (found %v), want the stored count %d", row, ok, got[0].Count)
	}
}

// (d) The hour's winning write deletes the backend's keys older than the
// previous hour, so at most two are kept, and leaves other backends' alone.
func TestOlderHoursAggregatesAreDeleted(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	log, _ := freezeLog()
	f := kvDirectChatsFreezer{reg: b.reg, log: log}
	ctx := context.Background()
	if _, err := f.FreezeDirectChats(ctx, gchatBackend, freezeHour.Add(-5*time.Hour), frozenDirectChats{Count: 1}); err != nil {
		t.Fatal(err)
	}
	for h := -3; h <= 0; h++ {
		if _, err := f.FreezeDirectChats(ctx, slackBackend, freezeHour.Add(time.Duration(h)*time.Hour), frozenDirectChats{Count: 1}); err != nil {
			t.Fatal(err)
		}
	}
	keys, err := listKeysDrained(ctx, func(lctx context.Context) (jetstream.KeyLister, error) {
		return b.kv.ListKeysFiltered(lctx, directChatsFreezePrefix+">")
	})
	if err != nil {
		t.Fatal(err)
	}
	slices.Sort(keys)
	want := []string{
		directChatsFreezeKey(gchatBackend, freezeHour.Add(-5*time.Hour)),
		directChatsFreezeKey(slackBackend, freezeHour.Add(-time.Hour)),
		directChatsFreezeKey(slackBackend, freezeHour),
	}
	if !slices.Equal(keys, want) {
		t.Errorf("keys = %v, want %v", keys, want)
	}
}

// (e) The aggregates' keys, and the channels' own keys, sit outside every
// session read: the scan, the busy count's watch and the reap pass neither
// see them nor fail on them.
func TestSessionReadsNeverSeeTheFrozenAggregates(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	ctx := context.Background()
	if err := b.reg.Put(ctx, &SessionRecord{Key: "slack:D1/1", Kind: sessionKindDM}); err != nil {
		t.Fatal(err)
	}
	for _, backend := range []string{slackBackend, gchatBackend, discordBackend, teamsBackend} {
		if _, _, err := b.reg.FreezeDirectChats(ctx, backend, freezeHour, frozenDirectChats{Count: 1}); err != nil {
			t.Fatal(err)
		}
	}
	// The channels' own keys (chat_channel_state.go) as well.
	for _, ch := range []string{"slack:C1", "gchat:spaces/AAA"} {
		if err := b.reg.NoteChatChannel(ctx, ch, chatChannelWord{Open: true, At: freezeHour}); err != nil {
			t.Fatal(err)
		}
	}
	keys, err := listSessionKeys(ctx, b.kv)
	if err != nil {
		t.Fatal(err)
	}
	for _, k := range keys {
		if strings.HasPrefix(k, directChatsFreezePrefix) || strings.HasPrefix(k, chatChannelKeyPrefix) {
			t.Errorf("the session key listing holds %s", k)
		}
	}
	if len(keys) != 1 {
		t.Errorf("session keys = %v, want the one record", keys)
	}
	recs, err := b.reg.Sessions(ctx)
	if err != nil || len(recs) != 1 || recs[0].Key != "slack:D1/1" {
		t.Errorf("Sessions = %v %v, want the one record", recs, err)
	}
	var seen []string
	if err := b.reg.eachSessionRecord(ctx, func(rec *SessionRecord) { seen = append(seen, rec.Key) }); err != nil || !slices.Equal(seen, []string{"slack:D1/1"}) {
		t.Errorf("the busy watch saw %v (%v), want the one record", seen, err)
	}
}

// (e) The reap pass, on a running gateway, reaps an idle record and leaves
// the aggregates' keys and a channel's key as they were.
func TestTheReapLeavesTheFrozenAggregatesAlone(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	stale := time.Now().Add(-r.g.cfg.SessionTTL - time.Hour)
	if r.g.cfg.SessionTTL <= 0 {
		t.Fatal("the rig's gateway prunes no idle record")
	}
	if err := r.g.reg.Put(ctx, &SessionRecord{Key: "slack:D1/1", Kind: sessionKindDM, CreatedAt: stale, LastActivity: stale}); err != nil {
		t.Fatal(err)
	}
	hour := time.Now().UTC().Truncate(time.Hour)
	if _, _, err := r.g.reg.FreezeDirectChats(ctx, slackBackend, hour, frozenDirectChats{Count: 1}); err != nil {
		t.Fatal(err)
	}
	// A channel's key, its word as old as the reaped record: the reap
	// neither visits nor deletes it.
	if err := r.g.reg.NoteChatChannel(ctx, "slack:C1", chatChannelWord{At: stale}); err != nil {
		t.Fatal(err)
	}
	var visited []string
	r.g.reapScanHook = func(rec *SessionRecord) bool {
		visited = append(visited, rec.Key)
		return true
	}
	r.g.reapOnce(ctx)
	if !slices.Equal(visited, []string{"slack:D1/1"}) {
		t.Errorf("the reap pass visited %v, want the one record", visited)
	}
	r.g.mu.Lock()
	cursor := r.g.reapCursor
	r.g.mu.Unlock()
	if cursor != "" {
		t.Errorf("the reap pass ended at cursor %q, want a finished pass", cursor)
	}
	if rec, err := r.g.reg.Get(ctx, "slack:D1/1"); err != nil || rec != nil {
		t.Fatalf("the idle record = %+v %v, want reaped", rec, err)
	}
	v, created, err := r.g.reg.FreezeDirectChats(ctx, slackBackend, hour, frozenDirectChats{Count: 9})
	if err != nil || created || v.Count != 1 {
		t.Errorf("after the reap the hour's aggregate = %+v created=%v %v, want the stored 1", v, created, err)
	}
	if words, errs := r.g.reg.ChatChannels(ctx, []string{"slack:C1"}); len(errs) != 0 || !words["slack:C1"].At.Equal(stale) {
		t.Errorf("after the reap C1's key = %+v %v, want the stored word", words, errs)
	}
}

// failingKV fails every read and write, as an unreachable bucket does.
type failingKV struct {
	jetstream.KeyValue
	get, create bool
}

var errFreezeBucket = errors.New("bucket unreachable")

func (k *failingKV) Get(ctx context.Context, key string) (jetstream.KeyValueEntry, error) {
	if k.get {
		return nil, errFreezeBucket
	}
	return k.KeyValue.Get(ctx, key)
}

func (k *failingKV) Create(ctx context.Context, key string, value []byte, opts ...jetstream.KVCreateOpt) (uint64, error) {
	if k.create {
		return 0, errFreezeBucket
	}
	return k.KeyValue.Create(ctx, key, value, opts...)
}

// (f) A read or write that fails omits that backend's row, logs it, and
// serves the rest of the page; it never serves the live value.
func TestAFreezeErrorOmitsTheRow(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	channel := &SessionRecord{Key: "slack:C1/1", Kind: "group", Channel: true, Open: true, LastActivity: freezeHour.Add(-time.Minute)}
	recs := append(freezeDMs(2), channel)
	for name, fail := range map[string]*failingKV{"get": {get: true}, "create": {create: true}} {
		reg := freezeRegistry(t, b.url)
		reg.wrapKV = func(kv jetstream.KeyValue) jetstream.KeyValue {
			fail.KeyValue = kv
			return fail
		}
		log, buf := freezeLog()
		page := consoleChatsFrozen(context.Background(), kvDirectChatsFreezer{reg: reg, log: log}, crPS, recs, 0, freezeHour.Add(time.Minute)).Chats
		if row, ok := directRow(page, slackBackend); ok {
			t.Errorf("%s fails: the direct row is served: %+v", name, row)
		}
		if len(page) != 1 || page[0].ID != consoleChatID(crPS, channel.Key) {
			t.Errorf("%s fails: page = %+v, want the channel's row alone", name, page)
		}
		if !bytes.Contains([]byte(buf.String()), []byte("row is omitted")) {
			t.Errorf("%s fails: nothing logged: %s", name, buf.String())
		}
	}
	// A stored value that doesn't decode is an error too.
	if _, err := b.kv.Create(context.Background(), directChatsFreezeKey(slackBackend, freezeHour), []byte("not json")); err != nil {
		t.Fatal(err)
	}
	if row, ok := directRow(frozenPage(t, b.reg, recs, freezeHour.Add(time.Minute)), slackBackend); ok {
		t.Errorf("an undecodable stored value: the direct row is served: %+v", row)
	}
}

// The session-state bucket as the provision Job creates it (`kv add` with no
// marker TTL) refuses a per-message TTL, which is why older hours are
// deleted rather than left to expire.
func TestTheSessionStateBucketHasNoPerMessageTTL(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	_, err := b.kv.Create(context.Background(), directChatsFreezeKey(slackBackend, freezeHour), []byte("{}"), jetstream.KeyTTL(2*time.Hour))
	var apiErr *jetstream.APIError
	if !errors.As(err, &apiErr) || apiErr.ErrorCode != jetstream.ErrorCode(10166) {
		t.Fatalf("Create with a TTL = %v, want the server's per-message TTL disabled (10166)", err)
	}
}
