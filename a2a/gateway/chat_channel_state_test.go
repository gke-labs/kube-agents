package gateway

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"log/slog"
	"maps"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// A channel's open state on its own key (#10221, chat_channel_state.go).

// channelWordsOf is the channel keys the placing turns behind recs would
// have written, newest winning as NoteChatChannel has it: each record with
// channel marks gives its channel the word it holds (Open at OpenAt).
func channelWordsOf(recs ...*SessionRecord) map[string]chatChannelWord {
	out := map[string]chatChannelWord{}
	for _, rec := range recs {
		if rec == nil || !rec.Channel || rec.OpenAt.IsZero() {
			continue
		}
		ch := chatChannelOf(rec.Key)
		if _, ok := chatChannelKey(ch); !ok {
			continue
		}
		w := chatChannelWord{Open: rec.Open, At: rec.OpenAt}
		if cur, seen := out[ch]; !seen || w.supersedes(cur) {
			out[ch] = w
		}
	}
	return out
}

// placeThread is a channel thread's record as a placing turn at sent leaves
// it, written to the registry, with the turn's word stored on the channel's
// key the way routeTurn stores it.
func placeThread(t *testing.T, g *Gateway, key string, open bool, title string, sent, last time.Time) *SessionRecord {
	t.Helper()
	ctx := context.Background()
	rec := &SessionRecord{Key: key, ContextID: "ctx-" + randHex(contextIDHexWidth), Kind: "group", Title: title, CreatedAt: sent, LastActivity: last}
	word, placed := noteChannelAt(rec, InboundMessage{Conversation: key, Kind: "group", Channel: true, Open: open, SentAt: sent}, last)
	if !placed {
		t.Fatalf("%s: the turn placed nothing", key)
	}
	if err := g.reg.Create(ctx, rec); err != nil {
		t.Fatalf("seed %s: %v", key, err)
	}
	g.noteChatChannel(ctx, key, word)
	return rec
}

// listedTitle is the title the chats op, as the gateway serves it, lists
// for key, failing when key has no row.
func listedTitle(t *testing.T, g *Gateway, key string) string {
	t.Helper()
	ctx := context.Background()
	recs, err := g.reg.Sessions(ctx)
	if err != nil {
		t.Fatalf("sessions: %v", err)
	}
	for _, c := range consoleChatsFrozen(ctx, g.chatsStore(), crPS, recs, 0, time.Now()).Chats {
		if c.ID == consoleChatID(crPS, key) {
			return c.Title
		}
	}
	t.Fatalf("%s has no row", key)
	return ""
}

// (a), (c) "/new" on the newest thread of a channel made private, while an
// older thread saw it open and is titled: the older thread stays untitled,
// in the window after the delete (a delete with no re-create) and after
// /new itself, on the production configuration (the session route and a
// spawner). Neither /new leaves a record, public or private, so the next
// message on either mints, and is counted, alike.
func TestNewOnAPrivateThreadLeavesAnOlderOpenThreadUntitled(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerRoute(t, RouteSession)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	open := placeThread(t, r.g, "slack:C7/100.1", true, "how is the canary?", t0, t0)
	if got := listedTitle(t, r.g, open.Key); got != open.Title {
		t.Fatalf("an open channel's thread lists %q, want %q", got, open.Title)
	}
	private := placeThread(t, r.g, "slack:C7/200.1", false, "", t0.Add(time.Minute), t0.Add(time.Minute))
	if got := listedTitle(t, r.g, open.Key); got != "" {
		t.Fatalf("after C7 went private the open thread lists %q", got)
	}

	// The window: the record deleted, nothing re-created yet.
	if err := r.g.reg.DeleteSession(ctx, private.Key); err != nil {
		t.Fatal(err)
	}
	if got := listedTitle(t, r.g, open.Key); got != "" {
		t.Errorf("with the private thread's record deleted, the open thread lists %q", got)
	}

	// /new itself.
	private = placeThread(t, r.g, "slack:C7/300.1", false, "", t0.Add(2*time.Minute), t0.Add(2*time.Minute))
	if !r.g.startFresh(ctx, private, "") {
		t.Fatal("/new on the private thread did not start fresh")
	}
	if got := listedTitle(t, r.g, open.Key); got != "" {
		t.Errorf("after /new on the private thread, the open thread lists %q", got)
	}
	if rec, err := r.g.reg.Get(ctx, private.Key); err != nil || rec != nil {
		t.Errorf("after /new the private thread's record is %+v (%v), want none, as a public thread's", rec, err)
	}
	public := placeThread(t, r.g, "slack:C9/100.1", true, "is the queue draining?", t0, t0)
	if !r.g.startFresh(ctx, public, "") {
		t.Fatal("/new on the public thread did not start fresh")
	}
	if rec, err := r.g.reg.Get(ctx, public.Key); err != nil || rec != nil {
		t.Errorf("after /new the public thread's record is %+v (%v), want none", rec, err)
	}
}

// (b) The TTL reap of the private thread, while the older open thread lives
// on because a terminal touched its last activity: the open thread stays
// untitled.
func TestReapingAPrivateThreadLeavesAnOlderOpenThreadUntitled(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerRoute(t, RouteSession)
	ctx := context.Background()
	ttl := r.g.cfg.SessionTTL
	if ttl <= 0 {
		t.Fatal("the rig's gateway prunes no idle record")
	}
	stale := time.Now().UTC().Add(-ttl - 2*time.Hour).Truncate(time.Second)
	// The open thread's turn is older still, but a terminal touched it now.
	open := placeThread(t, r.g, "slack:C5/100.1", true, "how is the canary?", stale.Add(-time.Minute), time.Now().UTC())
	private := placeThread(t, r.g, "slack:C5/200.1", false, "", stale, stale)
	r.g.reapOnce(ctx)
	if rec, err := r.g.reg.Get(ctx, private.Key); err != nil || rec != nil {
		t.Fatalf("the private thread = %+v (%v), want reaped", rec, err)
	}
	if rec, err := r.g.reg.Get(ctx, open.Key); err != nil || rec == nil {
		t.Fatalf("the open thread = %v (%v), want it alive", rec, err)
	}
	if got := listedTitle(t, r.g, open.Key); got != "" {
		t.Errorf("after the private thread was reaped, the open thread lists %q", got)
	}
}

// Through the turn path: a placing turn stores its word on its channel's
// key, and a newer private turn in another thread replaces it.
func TestATurnStoresItsChannelsWord(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	for i, turn := range []struct {
		conv string
		open bool
		sent time.Time
	}{{"slack:C11/100.1", true, t0}, {"slack:C11/200.1", false, t0.Add(time.Minute)}} {
		r.adapter.inbox <- InboundMessage{Conversation: turn.conv, Kind: "group", Channel: true, Open: turn.open, SentAt: turn.sent, AuthorID: "1001", MessageID: "m-" + turn.conv, Text: "stop"}
		waitForRecord(t, r, turn.conv, "the turn's record write", func(rec *SessionRecord) bool { return !rec.LastUserMessage.IsZero() })
		words, errs := r.g.reg.ChatChannels(ctx, []string{"slack:C11"})
		if len(errs) != 0 {
			t.Fatal(errs)
		}
		if w := words["slack:C11"]; w.Open != turn.open || !w.At.Equal(turn.sent) {
			t.Errorf("after turn %d C11's key = %+v, want open %v at %v", i, w, turn.open, turn.sent)
		}
	}
	// A DM's turn writes no key.
	r.adapter.inbox <- InboundMessage{Conversation: slackDMPrefix + "D11/1.1", Kind: "dm", AuthorID: "1001", MessageID: "m-dm", Text: "stop"}
	waitForRecord(t, r, slackDMPrefix+"D11/1.1", "the DM's record write", func(rec *SessionRecord) bool { return !rec.LastUserMessage.IsZero() })
	kv, err := r.g.reg.kv(ctx)
	if err != nil {
		t.Fatal(err)
	}
	keys, err := listKeysDrained(ctx, func(lctx context.Context) (jetstream.KeyLister, error) {
		return kv.ListKeysFiltered(lctx, chatChannelKeyPrefix+">")
	})
	if err != nil || len(keys) != 1 {
		t.Errorf("channel keys = %v (%v), want C11's alone", keys, err)
	}
}

// (d) No key, a key that can't be read and one that doesn't decode all read
// closed; the titled row is still listed, without its title.
func TestAChannelWithNoReadableKeyReadsClosed(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	open := &SessionRecord{Key: "slack:C3/100.1", Kind: "group", Channel: true, Open: true, OpenAt: t0, Title: "how is the canary?", LastActivity: t0}
	title := func(reg *Registry) string {
		log, _ := freezeLog()
		for _, c := range consoleChatsFrozen(ctx, kvDirectChatsFreezer{reg: reg, log: log}, crPS, []*SessionRecord{open}, 0, time.Now()).Chats {
			if c.ID == consoleChatID(crPS, open.Key) {
				return c.Title
			}
		}
		t.Fatal("the open thread has no row")
		return ""
	}
	if got := title(b.reg); got != "" {
		t.Errorf("with no key the open thread lists %q", got)
	}
	if err := b.reg.NoteChatChannel(ctx, "slack:C3", chatChannelWord{Open: true, At: t0}); err != nil {
		t.Fatal(err)
	}
	if got := title(b.reg); got != open.Title {
		t.Fatalf("with the key open the thread lists %q, want %q", got, open.Title)
	}
	broken := freezeRegistry(t, b.url)
	broken.wrapKV = func(kv jetstream.KeyValue) jetstream.KeyValue { return &failingKV{KeyValue: kv, get: true} }
	if got := title(broken); got != "" {
		t.Errorf("with the key unreadable the open thread lists %q", got)
	}
	key, _ := chatChannelKey("slack:C3")
	for _, bad := range []string{"not json", `{"open":true}`} {
		if _, err := b.kv.Put(ctx, key, []byte(bad)); err != nil {
			t.Fatal(err)
		}
		if got := title(b.reg); got != "" {
			t.Errorf("with the key holding %q the open thread lists %q", bad, got)
		}
	}
}

// conflictingKV fails every conditional write as a revision conflict, as
// when another writer always gets in first, and can hide the key from Get.
type conflictingKV struct {
	jetstream.KeyValue
	hide bool
}

func (k *conflictingKV) Get(ctx context.Context, key string) (jetstream.KeyValueEntry, error) {
	if k.hide {
		return nil, jetstream.ErrKeyNotFound
	}
	return k.KeyValue.Get(ctx, key)
}

func (k *conflictingKV) Create(context.Context, string, []byte, ...jetstream.KVCreateOpt) (uint64, error) {
	return 0, jetstream.ErrKeyExists
}

func (k *conflictingKV) Update(context.Context, string, []byte, uint64) (uint64, error) {
	return 0, jetstream.ErrKeyRevisionMismatch
}

// (d) A write whose revision check keeps failing gives up after its bounded
// attempts, leaves the stored word as it was, and logs without failing the
// turn; a channel it couldn't confirm any word for reads closed.
func TestAFailedRevisionCheckLeavesTheStoredWord(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	if err := b.reg.NoteChatChannel(ctx, "slack:C4", chatChannelWord{Open: true, At: t0}); err != nil {
		t.Fatal(err)
	}
	fail := &conflictingKV{}
	reg := freezeRegistry(t, b.url)
	reg.wrapKV = func(kv jetstream.KeyValue) jetstream.KeyValue {
		fail.KeyValue = kv
		return fail
	}
	if err := reg.NoteChatChannel(ctx, "slack:C4", chatChannelWord{At: t0.Add(time.Minute)}); err == nil {
		t.Fatal("a write that never passed its revision check reported success")
	}
	// The private word wasn't stored, so the older open word must not stand:
	// the key is dropped and C4 reads closed.
	if words, _ := b.reg.ChatChannels(ctx, []string{"slack:C4"}); words["slack:C4"].Open {
		t.Errorf("after a failed private write C4's key still reads open: %+v", words["slack:C4"])
	}
	// A failed open word leaves the stored word as it was.
	if err := b.reg.NoteChatChannel(ctx, "slack:C6", chatChannelWord{At: t0}); err != nil {
		t.Fatal(err)
	}
	if err := reg.NoteChatChannel(ctx, "slack:C6", chatChannelWord{Open: true, At: t0.Add(time.Minute)}); err == nil {
		t.Fatal("a write that never passed its revision check reported success")
	}
	if words, _ := b.reg.ChatChannels(ctx, []string{"slack:C6"}); words["slack:C6"] != (chatChannelWord{At: t0}) {
		t.Errorf("after a failed open write C6's key = %+v, want the stored private word", words["slack:C6"])
	}
	log, buf := freezeLog()
	(&Gateway{reg: reg, log: log}).noteChatChannel(ctx, "slack:C4/1.1", chatChannelWord{At: t0.Add(time.Minute)})
	if !strings.Contains(buf.String(), "open state was not stored") {
		t.Errorf("the failed write was not logged: %s", buf.String())
	}

	// No word stored, and Create keeps losing to a key Get can't see: none
	// is confirmed, and the channel reads closed.
	fail.hide = true
	if err := reg.NoteChatChannel(ctx, "slack:C5", chatChannelWord{Open: true, At: t0}); err == nil {
		t.Fatal("a create that never won reported success")
	}
	open := &SessionRecord{Key: "slack:C5/1.1", Kind: "group", Channel: true, Open: true, OpenAt: t0, Title: "t", LastActivity: t0}
	for _, c := range consoleChatsFrozen(ctx, kvDirectChatsFreezer{reg: b.reg, log: log}, crPS, []*SessionRecord{open}, 0, time.Now()).Chats {
		if c.Title != "" {
			t.Errorf("a channel with no confirmed word lists %q", c.Title)
		}
	}
}

// (e) Newest by send time wins: a late older turn changes nothing, a tie
// reads closed, and racing writers on two replicas leave the newest word.
func TestTheNewestTurnsWordWins(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	read := func() chatChannelWord {
		words, errs := b.reg.ChatChannels(ctx, []string{"slack:C6"})
		if len(errs) != 0 {
			t.Fatal(errs)
		}
		return words["slack:C6"]
	}
	for i, step := range []struct {
		write, want chatChannelWord
	}{
		{chatChannelWord{Open: true, At: t0}, chatChannelWord{Open: true, At: t0}},
		{chatChannelWord{At: t0.Add(2 * time.Minute)}, chatChannelWord{At: t0.Add(2 * time.Minute)}},
		// Sent at +1m while the channel was public, delivered late.
		{chatChannelWord{Open: true, At: t0.Add(time.Minute)}, chatChannelWord{At: t0.Add(2 * time.Minute)}},
		{chatChannelWord{Open: true, At: t0.Add(3 * time.Minute)}, chatChannelWord{Open: true, At: t0.Add(3 * time.Minute)}},
		// A tie: private wins either way round.
		{chatChannelWord{At: t0.Add(3 * time.Minute)}, chatChannelWord{At: t0.Add(3 * time.Minute)}},
		{chatChannelWord{Open: true, At: t0.Add(3 * time.Minute)}, chatChannelWord{At: t0.Add(3 * time.Minute)}},
	} {
		if err := b.reg.NoteChatChannel(ctx, "slack:C6", step.write); err != nil {
			t.Fatalf("step %d: %v", i, err)
		}
		if got := read(); got != step.want {
			t.Errorf("step %d: wrote %+v, key = %+v, want %+v", i, step.write, got, step.want)
		}
	}

	// Racing writers on two replicas, oldest first: the newest stays.
	regs := []*Registry{b.reg, freezeRegistry(t, b.url)}
	newest := t0.Add(time.Hour)
	var wg sync.WaitGroup
	for i := range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			w := chatChannelWord{Open: i%2 == 0, At: t0.Add(10*time.Minute + time.Duration(i)*time.Second)}
			if i == 7 {
				w = chatChannelWord{Open: true, At: newest}
			}
			if err := regs[i%2].NoteChatChannel(ctx, "slack:C6", w); err != nil {
				t.Errorf("writer %d: %v", i, err)
			}
		}()
	}
	wg.Wait()
	if got := read(); got != (chatChannelWord{Open: true, At: newest}) {
		t.Errorf("after racing writers the key = %+v, want the newest word", got)
	}
}

// (f) A channel's key holds the word and its time and nothing else, under a
// key in the KV charset that no other channel shares; only Slack and Google
// Chat channels get one.
func TestAChannelsKeyHoldsOnlyOpenAndAt(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	ctx := context.Background()
	t0 := time.Now().UTC().Add(-time.Hour).Truncate(time.Second)
	rec := placeThread(t, &Gateway{reg: b.reg, log: slog.New(slog.NewTextHandler(io.Discard, nil))}, "gchat:spaces/AAA/threads/T1", true, "restart the canary", t0, t0)
	ch := chatChannelOf(rec.Key)
	key, ok := chatChannelKey(ch)
	if !ok || key != chatChannelKeyPrefix+"gchat."+base64.RawURLEncoding.EncodeToString([]byte("spaces/AAA")) {
		t.Fatalf("%s's key = %q %v", ch, key, ok)
	}
	entry, err := b.kv.Get(ctx, key)
	if err != nil {
		t.Fatal(err)
	}
	var raw map[string]any
	if err := json.Unmarshal(entry.Value(), &raw); err != nil {
		t.Fatal(err)
	}
	if got := slices.Sorted(maps.Keys(raw)); !slices.Equal(got, []string{"at", "open"}) {
		t.Errorf("the key holds %v (%s), want open and at alone", got, entry.Value())
	}
	for _, leak := range []string{"canary", "AAA", "T1", "spaces"} {
		if strings.Contains(string(entry.Value()), leak) {
			t.Errorf("the key's value holds %q: %s", leak, entry.Value())
		}
	}
	var w chatChannelWord
	if err := json.Unmarshal(entry.Value(), &w); err != nil || !w.Open || !w.At.Equal(t0) {
		t.Errorf("the key's word = %+v (%v), want open at %v", w, err, t0)
	}

	charset := regexp.MustCompile(`^[-/_=.a-zA-Z0-9]+$`)
	seen := map[string]string{}
	for _, c := range []string{"slack:C7", "slack:C7.x", "slack:C7/x", "slack:c7", "gchat:spaces/AAA", "gchat:spaces/AAA.B", "gchat:spaces/AA/A", "gchat:C7"} {
		key, ok := chatChannelKey(c)
		if !ok {
			t.Errorf("%s has no key", c)
			continue
		}
		token := strings.TrimPrefix(key, chatChannelKeyPrefix)
		if !charset.MatchString(key) || strings.Count(token, ".") != 1 || strings.HasSuffix(key, ".") {
			t.Errorf("%s's key %q is not one backend token and one id token in the KV charset", c, key)
		}
		if other, dup := seen[key]; dup {
			t.Errorf("%s and %s share the key %q", c, other, key)
		}
		seen[key] = c
	}
	for _, c := range []string{"", "teams:19:chan", "discord:g1", "slack:", "console:x", "C7"} {
		if key, ok := chatChannelKey(c); ok {
			t.Errorf("%q has key %q, want none", c, key)
		}
	}
	for _, conv := range []string{"teams:19:chan/1", "discord:g1/t1", slackDMPrefix + "D1/1.1", "gchat:dm/AAA"} {
		if ch := chatChannelOf(conv); ch != "" {
			if _, ok := chatChannelKey(ch); ok {
				t.Errorf("%s names channel %s, which gets a key", conv, ch)
			}
		}
	}
}

// (h) The age prune deletes the channel keys whose word is older than the
// bound and nothing else; the hour's winning aggregate writer runs it.
func TestTheAgePruneRemovesOnlyOldChannelKeys(t *testing.T) {
	t.Parallel()
	b := startFreezeBus(t)
	ctx := context.Background()
	maxAge := chatChannelMaxAge(0)
	if maxAge < 3*defaultSessionTTL {
		t.Fatalf("the bound %v is not well past SessionTTL", maxAge)
	}
	if got := chatChannelMaxAge(30 * 24 * time.Hour); got != chatChannelMaxAgeTTLs*30*24*time.Hour {
		t.Errorf("at a 30-day SessionTTL the bound is %v", got)
	}
	now := freezeHour
	words := map[string]chatChannelWord{
		"slack:COLD":        {At: now.Add(-maxAge - time.Hour)},
		"slack:COLDOPEN":    {Open: true, At: now.Add(-maxAge - time.Minute)},
		"slack:CNEW":        {At: now.Add(-maxAge + time.Hour)},
		"gchat:spaces/OLD":  {Open: true, At: now.Add(-maxAge - time.Hour)},
		"gchat:spaces/KEEP": {Open: true, At: now.Add(-time.Hour)},
	}
	for ch, w := range words {
		if err := b.reg.NoteChatChannel(ctx, ch, w); err != nil {
			t.Fatal(err)
		}
	}
	if err := b.reg.Put(ctx, &SessionRecord{Key: "slack:COLD/1.1", Kind: "group", LastActivity: now.Add(-maxAge - time.Hour)}); err != nil {
		t.Fatal(err)
	}
	if _, _, err := b.reg.FreezeDirectChats(ctx, slackBackend, now.Add(-time.Hour), frozenDirectChats{Count: 1}); err != nil {
		t.Fatal(err)
	}
	if err := b.reg.PruneChatChannels(ctx, slackBackend, now, maxAge); err != nil {
		t.Fatal(err)
	}
	stored := func() []string {
		got, errs := b.reg.ChatChannels(ctx, slices.Collect(maps.Keys(words)))
		if len(errs) != 0 {
			t.Fatal(errs)
		}
		return slices.Sorted(maps.Keys(got))
	}
	if got, want := stored(), []string{"gchat:spaces/KEEP", "gchat:spaces/OLD", "slack:CNEW"}; !slices.Equal(got, want) {
		t.Errorf("after slack's prune the channel keys = %v, want %v", got, want)
	}
	if rec, err := b.reg.Get(ctx, "slack:COLD/1.1"); err != nil || rec == nil {
		t.Errorf("the prune touched a session record: %v %v", rec, err)
	}
	if _, found, err := readFrozenDirectChats(ctx, b.kv, directChatsFreezeKey(slackBackend, now.Add(-time.Hour))); err != nil || !found {
		t.Errorf("the prune touched a frozen aggregate: %v %v", found, err)
	}
	// The hour's winning gchat writer prunes gchat's.
	log, _ := freezeLog()
	if _, err := (kvDirectChatsFreezer{reg: b.reg, log: log}).FreezeDirectChats(ctx, gchatBackend, now, frozenDirectChats{}); err != nil {
		t.Fatal(err)
	}
	if got, want := stored(), []string{"gchat:spaces/KEEP", "slack:CNEW"}; !slices.Equal(got, want) {
		t.Errorf("after gchat's freeze the channel keys = %v, want %v", got, want)
	}
}

// A record that saw its channel private after the key's open word closes the
// channel, should that word still stand (its write and the key's drop both
// failed).
func TestAPrivateRecordNewerThanTheKeyClosesTheChannel(t *testing.T) {
	t0 := time.Date(2026, 12, 18, 9, 0, 0, 0, time.UTC)
	words := map[string]chatChannelWord{"slack:C9": {Open: true, At: t0}}
	open := &SessionRecord{Key: "slack:C9/1.1", Kind: "group", Channel: true, Open: true, OpenAt: t0, LastActivity: t0}
	if !chatChannelTitled("slack:C9", words, chatChannelUnmarked([]*SessionRecord{open})) {
		t.Fatal("an open key with only open records should title")
	}
	private := &SessionRecord{Key: "slack:C9/2.2", Kind: "group", Channel: true, OpenAt: t0.Add(time.Minute), LastActivity: t0.Add(time.Minute)}
	if chatChannelTitled("slack:C9", words, chatChannelUnmarked([]*SessionRecord{open, private})) {
		t.Error("a private record newer than the key's open word left the channel titled")
	}
	older := &SessionRecord{Key: "slack:C9/3.3", Kind: "group", Channel: true, OpenAt: t0.Add(-time.Minute), LastActivity: t0.Add(-time.Minute)}
	if !chatChannelTitled("slack:C9", words, chatChannelUnmarked([]*SessionRecord{open, older})) {
		t.Error("a private record older than the key's open word closed the channel")
	}
}
