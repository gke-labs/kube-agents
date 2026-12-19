package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// armOfferOn gives conv on g a record whose history holds a task author
// asked for on backend, and a live offer from that task with author as its
// one requester, and returns the offer's id: what a confirm from author
// needs to be admitted.
func armOfferOn(t *testing.T, g *Gateway, conv, kind, backend, author string) string {
	t.Helper()
	return armOfferShown(t, g, conv, kind, backend, author, true)
}

// armOfferShown is armOfferOn with the offer's summary posted (shown) or
// not (ConfirmOffer.SummaryPosted).
func armOfferShown(t *testing.T, g *Gateway, conv, kind, backend, author string, shown bool) string {
	t.Helper()
	ctx := context.Background()
	if _, err := g.mintSession(ctx, InboundMessage{Conversation: conv, Kind: kind, Backend: backend}); err != nil {
		t.Fatal(err)
	}
	l := g.lockSession(conv)
	l.Lock()
	defer l.Unlock()
	rec, err := g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		t.Fatalf("record: %v %v", rec, err)
	}
	seed := "task-" + randHex(taskIDHexWidth)
	rec.Tasks = append(rec.Tasks, TaskRef{ID: seed, Addressee: rec.Addressee,
		Requester: &TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, author)}})
	now := time.Now().UTC()
	rec.Offer = &ConfirmOffer{ID: randHex(confirmOfferIDBytes), TaskID: seed, Summary: "open the PR",
		Requesters: []TaskRequester{*rec.Tasks[len(rec.Tasks)-1].Requester},
		Created:    now, Expires: now.Add(confirmOfferTTL), SummaryPosted: shown}
	if err := g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	return rec.Offer.ID
}

// armOffer is armOfferOn for turn's conversation and author, and returns
// turn naming the offer.
func armOffer(t *testing.T, r *rig, turn InboundMessage) InboundMessage {
	t.Helper()
	turn.OfferID = armOfferOn(t, r.g, turn.Conversation, turn.Kind, r.g.backendFor(turn), turn.AuthorID)
	return turn
}

// taskEnvelopes counts the tasks submitted on addressee's input subjects:
// every opening message, steers aside.
func taskEnvelopes(t *testing.T, r *rig, addressee string) []*lib.Envelope {
	t.Helper()
	seen := map[string]bool{}
	var out []*lib.Envelope
	for _, e := range inSubjectEnvelopes(t, r.url, addressee) {
		if e.Kind == lib.KindMessage && !seen[e.TaskID] {
			seen[e.TaskID] = true
			out = append(out, e)
		}
	}
	return out
}

// nextTask waits for the n-th task (from 1) submitted on addressee.
func nextTask(t *testing.T, r *rig, addressee string, n int) *lib.Envelope {
	t.Helper()
	var got []*lib.Envelope
	waitFor(t, "task submission on "+addressee, func() bool {
		got = taskEnvelopes(t, r, addressee)
		return len(got) >= n
	})
	return got[n-1]
}

// refusedConfirm sends turn and waits for its refusal, the n-th in the
// test, and checks no task was submitted past the want-th.
func refusedConfirm(t *testing.T, r *rig, turn InboundMessage, n, want int) {
	t.Helper()
	r.adapter.inbox <- turn
	waitFor(t, "the confirm's refusal", func() bool { return postsContaining(r, noticeConfirmRefused) >= n })
	if got := taskEnvelopes(t, r, "platform"); len(got) != want {
		t.Fatalf("a refused confirm submitted a task: %d tasks, want %d", len(got), want)
	}
}

// offerFrom runs a typed turn on conv whose task completes with reply, and
// returns the record once the task has ended.
func offerFrom(t *testing.T, r *rig, conv, messageID, reply string, n int) *SessionRecord {
	t.Helper()
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: messageID, Text: "what would you change?"}
	origin := nextTask(t, r, "platform", n)
	completeTask(t, r.execFor(t, origin, "platform"), reply)
	return waitForRecord(t, r, conv, "the task's end", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && rec.ActiveTask == nil && ref.ID != ""
	})
}

// A top-level task's reply that carries a confirm marker leaves an offer,
// posted without the marker. A requester's confirm naming it is admitted
// once, with ChangeRequested, and marks it used; a second press of the same
// id is refused and starts nothing.
func TestConfirmOffer_ALiveOfferConfirmsOnce(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer/1"
	rec := offerFrom(t, r, conv, "m-1", "Bump the replicas to 3.\n\n[confirm: raise prod-east replicas to 3]", 1)
	offer := rec.Offer
	if offer == nil || offer.Summary != "raise prod-east replicas to 3" || offer.Used || len(offer.ID) != 2*confirmOfferIDBytes {
		t.Fatalf("offer = %+v, want a live one with the marker's summary", offer)
	}
	if got := offer.Expires.Sub(offer.Created); got != confirmOfferTTL {
		t.Fatalf("offer lives %v, want %v", got, confirmOfferTTL)
	}
	waitFor(t, "the reply", postedContaining(r, "Bump the replicas to 3."))
	if postsContaining(r, confirmMarkerOpen) != 0 {
		t.Fatalf("the marker line was posted: %q", r.adapter.postTexts())
	}

	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-2", Intent: IntentConfirm, OfferID: offer.ID}
	confirmed := nextTask(t, r, "platform", 2)
	rec = waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(confirmed.TaskID)
		return ok && ref.ChangeRequested
	})
	if rec.Offer == nil || !rec.Offer.Used || rec.Offer.UsedBy != "m-2" {
		t.Fatalf("offer after the confirm = %+v, want used by m-2", rec.Offer)
	}
	// A press with no text asks for the offer's summary.
	if !strings.Contains(string(confirmed.Payload), "raise prod-east replicas to 3") {
		t.Fatalf("the confirmed task's ask = %s, want the offer's summary", confirmed.Payload)
	}
	completeTask(t, r.execFor(t, confirmed, "platform"), "opened it")
	waitForRecord(t, r, conv, "the confirmed task's end", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })

	refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-3", Intent: IntentConfirm, OfferID: offer.ID}, 1, 2)
}

// A confirm that names no live offer of its conversation is refused, and
// starts nothing: an expired offer, a used one, an id nobody minted,
// another conversation's, and none at all.
func TestConfirmOffer_AStaleUsedForgedOrForeignIDIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	foreign := armOffer(t, r, InboundMessage{Conversation: "discord:offer-other", Kind: "dm", AuthorID: "1001"}).OfferID
	for i, tc := range []struct {
		name string
		edit func(rec *SessionRecord, turn *InboundMessage)
	}{
		{"stale", func(rec *SessionRecord, _ *InboundMessage) { rec.Offer.Expires = time.Now().Add(-time.Second) }},
		{"used", func(rec *SessionRecord, _ *InboundMessage) { rec.Offer.Used = true }},
		{"forged", func(_ *SessionRecord, turn *InboundMessage) { turn.OfferID = randHex(confirmOfferIDBytes) }},
		{"foreign", func(_ *SessionRecord, turn *InboundMessage) { turn.OfferID = foreign }},
		{"none", func(_ *SessionRecord, turn *InboundMessage) { turn.OfferID = "" }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			conv := "discord:offer-refused/" + tc.name
			turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-" + tc.name,
				Text: "open the PR", Intent: IntentConfirm})
			putRecord(t, r, conv, func(rec *SessionRecord) { tc.edit(rec, &turn) })
			refusedConfirm(t, r, turn, i+1, 0)
		})
	}
}

// Only a requester of the thread may confirm: another member's press is
// refused, and the requester's press of the same offer is then admitted.
func TestConfirmOffer_ANonRequestersPressIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer-who"
	turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-1",
		Text: "open the PR", Intent: IntentConfirm})
	other := turn
	other.AuthorID, other.MessageID = "1002", "m-other"
	refusedConfirm(t, r, other, 1, 0)
	r.adapter.inbox <- turn
	nextTask(t, r, "platform", 1)
}

// A `[next: …]` line is a suggestion and makes no offer, and its reply is
// posted as it was.
func TestConfirmOffer_ANextLineMakesNoOffer(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer-next"
	rec := offerFrom(t, r, conv, "m-1", "Here is the plan.\n[next: raise prod-east replicas to 3]", 1)
	if rec.Offer != nil {
		t.Fatalf("a next line made an offer: %+v", rec.Offer)
	}
	waitFor(t, "the reply, next line and all", postedContaining(r, "[next: raise prod-east replicas to 3]"))
}

// A delegated child's reply and its wake's make no offer: only a top-level
// task's own reply does. Both are posted with the marker as they wrote it.
func TestConfirmOffer_AChildsOrAWakesReplyMakesNoOffer(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	conv := "discord:g1/offer-child"
	_, _, child := delegated(t, r, spawn, conv, "")
	completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green\n[confirm: child offer]")
	waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
	wake := r.awaitTask(t, spawn.calls()[1].Session)
	completeTask(t, r.execFor(t, wake, spawn.calls()[1].Session), "all good\n[confirm: wake offer]")
	waitFor(t, "the wake's reply, marker and all", postedContaining(r, "[confirm: wake offer]"))
	rec := waitForRecord(t, r, conv, "the wake's end", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })
	if rec.Offer != nil {
		t.Fatalf("a child's or a wake's reply made an offer: %+v", rec.Offer)
	}
}

// A newer offer replaces the older one, whose id is then refused; the
// newer's is admitted.
func TestConfirmOffer_ANewerOfferReplacesTheOlder(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer-newer"
	older := offerFrom(t, r, conv, "m-1", "Option one.\n[confirm: first change]", 1).Offer
	newer := offerFrom(t, r, conv, "m-2", "Option two.\n[confirm: second change]", 2).Offer
	if older == nil || newer == nil || older.ID == newer.ID || newer.Summary != "second change" {
		t.Fatalf("offers = %+v then %+v, want the second to replace the first", older, newer)
	}
	refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-3", Intent: IntentConfirm, OfferID: older.ID}, 1, 2)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-4", Intent: IntentConfirm, OfferID: newer.ID}
	confirmed := nextTask(t, r, "platform", 3)
	waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(confirmed.TaskID)
		return ok && ref.ChangeRequested
	})
}

// The inject door's confirm may name an offer id: none keeps the eval
// harness's old path until a follow-up makes it required; one not shaped as the
// gateway mints them is a 400; a well-formed id that is not the
// conversation's offer is refused with no task; the live offer's id is
// admitted, and the read route reports it until it is used.
func TestConfirmOffer_TheInjectDoorsConfirmNamesItsOffer(t *testing.T) {
	r := startInjectRigWith(t, func(c *Config) { c.InjectConfirm = true })
	post := func(req injectRequest) (int, injectResponse, string) {
		t.Helper()
		body, _ := json.Marshal(req)
		resp, err := r.do(t, http.MethodPost, r.base+injectPath, body, injectTestToken)
		if err != nil {
			t.Fatal(err)
		}
		raw, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		var out injectResponse
		_ = json.Unmarshal(raw, &out)
		return resp.StatusCode, out, string(raw)
	}
	confirm := func(conv, offer, id string) injectRequest {
		return injectRequest{Conversation: conv, Author: injectTestAuthor, Text: "open the PR", Intent: IntentConfirm, OfferID: offer, MessageID: id}
	}
	// Without an offer id the confirm keeps its pre-offer path for the eval
	// harness (legacyInjectConfirm) until a follow-up makes it required.
	if code, _, raw := post(confirm("c-no-offer", "", "")); code == http.StatusBadRequest {
		t.Fatalf("confirm without offerId = %d %s, want its old path, not a 400", code, raw)
	}
	if code, _, raw := post(confirm("c-bad-offer", "not-an-id", "")); code != http.StatusBadRequest {
		t.Fatalf("confirm with a malformed offerId = %d %s, want 400", code, raw)
	}
	typed := injectRequest{Conversation: "c-typed-offer", Author: injectTestAuthor, Text: "hi", OfferID: randHex(confirmOfferIDBytes)}
	if code, _, raw := post(typed); code != http.StatusBadRequest {
		t.Fatalf("offerId without the confirm intent = %d %s, want 400", code, raw)
	}

	key, _ := injectConversationKey("c-offer")
	offer := armOfferOn(t, r.g, key, injectConversationKind, injectBackend, injectTestAuthor)
	if got := r.probe(t, key, ""); got.Probe == nil || got.Probe.OfferID != offer {
		t.Fatalf("probe = %+v, want offerId %s", got.Probe, offer)
	}
	code, out, raw := post(confirm("c-offer", randHex(confirmOfferIDBytes), "m-forged"))
	if code != http.StatusOK || out.TaskID != "" || out.Refusal != injectRefusalNoTask {
		t.Fatalf("confirm naming another id = %d %s, want no task", code, raw)
	}
	code, out, raw = post(confirm("c-offer", offer, "m-live"))
	if code != http.StatusOK || out.TaskID == "" {
		t.Fatalf("confirm naming the live offer = %d %s, want a task", code, raw)
	}
	rec, _ := r.g.reg.Get(context.Background(), key)
	if ref, ok := rec.TaskRefFor(out.TaskID); !ok || !ref.ChangeRequested {
		t.Fatalf("the confirmed entry = %+v, want changeRequested", ref)
	}
	if got := r.probe(t, key, ""); got.Probe == nil || got.Probe.OfferID != "" {
		t.Fatalf("probe after the confirm = %+v, want no live offer", got.Probe)
	}
}

// A record written before the offer existed decodes with none, and one
// with an offer keeps it whole.
func TestConfirmOffer_AnOldRecordDecodes(t *testing.T) {
	var old SessionRecord
	if err := json.Unmarshal([]byte(`{"key":"discord:1/2","contextId":"ctx-1","addressee":"platform","kind":"dm","lastActivity":"2026-12-01T00:00:00Z"}`), &old); err != nil {
		t.Fatal(err)
	}
	if old.Offer != nil || old.Key != "discord:1/2" {
		t.Fatalf("old record = %+v, want no offer", old)
	}
	now := time.Now().UTC().Truncate(time.Second)
	in := SessionRecord{Key: "k", Offer: &ConfirmOffer{ID: "ab", TaskID: "task-1", Summary: "s", Requesters: []TaskRequester{{Backend: "discord", Subject: "h"}}, Created: now, Expires: now.Add(time.Hour), Used: true, UsedBy: "m", SummaryPosted: true, ControlMessageID: "c1"}}
	raw, err := json.Marshal(in)
	if err != nil {
		t.Fatal(err)
	}
	var back SessionRecord
	if err := json.Unmarshal(raw, &back); err != nil || back.Offer == nil || !reflect.DeepEqual(*back.Offer, *in.Offer) {
		t.Fatalf("round trip = %+v (%v), want %+v", back.Offer, err, in.Offer)
	}
	if bare, _ := json.Marshal(SessionRecord{Key: "k"}); strings.Contains(string(bare), "offer") {
		t.Fatalf("a record without an offer writes one: %s", bare)
	}
}

// An offer lives a day, or until the session's end when that is sooner.
func TestConfirmOffer_ExpiresAtADayOrTheSessionsEnd(t *testing.T) {
	created := time.Date(2026, 12, 18, 0, 0, 0, 0, time.UTC)
	for _, tc := range []struct {
		sessionTTL, want time.Duration
	}{{0, confirmOfferTTL}, {7 * 24 * time.Hour, confirmOfferTTL}, {time.Hour, time.Hour}} {
		g := &Gateway{cfg: &Config{SessionTTL: tc.sessionTTL}}
		if got := g.offerExpiry(created).Sub(created); got != tc.want {
			t.Fatalf("SessionTTL %v: offer lives %v, want %v", tc.sessionTTL, got, tc.want)
		}
	}
}

// The marker parse is strict: one marker on a line of its own, a bounded
// one-line summary with no control or format characters, and a reply left
// to post.
func TestConfirmOffer_TheMarkerParseIsStrict(t *testing.T) {
	for _, tc := range []struct {
		name, text, summary, rest string
		ok                        bool
	}{
		{"marker last", "Do it.\n[confirm: raise replicas]", "raise replicas", "Do it.", true},
		{"marker last, padded", "Do it.\n  [confirm: raise replicas]  \n", "raise replicas", "Do it.", true},
		{"marker not last", "  [confirm: raise replicas]  \nDo it.", "", "", false},
		{"marker echoed mid-reply", "The child said:\n[confirm: delete prod]\nI'll wait.", "", "", false},
		{"marker in a fence", "Example:\n```\n[confirm: raise replicas]\n```", "", "", false},
		{"marker in a tilde fence", "Example:\n~~~\n[confirm: raise replicas]\n~~~", "", "", false},
		{"marker after a closed fence", "```\nkubectl get pods\n```\n[confirm: raise replicas]", "raise replicas", "```\nkubectl get pods\n```", true},
		{"marker in an unclosed fence", "```\n[confirm: raise replicas]", "", "", false},
		{"a quoted marker in a fence, then the real one", "Earlier:\n```\n[confirm: delete prod]\n```\n[confirm: raise replicas]", "raise replicas", "Earlier:\n```\n[confirm: delete prod]\n```", true},
		{"next", "Do it.\n[next: raise replicas]", "", "", false},
		{"inline", "Do it [confirm: raise replicas] now", "", "", false},
		{"two markers", "Do it.\n[confirm: a]\n[confirm: b]", "", "", false},
		{"empty", "Do it.\n[confirm:   ]", "", "", false},
		{"too long", "Do it.\n[confirm: " + strings.Repeat("x", confirmOfferSummaryMax+1) + "]", "", "", false},
		{"control", "Do it.\n[confirm: a\x07b]", "", "", false},
		{"bidi override", "Do it.\n[confirm: a‮b]", "", "", false},
		{"bracket", "Do it.\n[confirm: a] [b]", "", "", false},
		{"marker only", "[confirm: raise replicas]", "", "", false},
		{"capitalised", "Do it.\n[Confirm: raise replicas]", "", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			summary, rest, ok := parseConfirmMarker(tc.text)
			if ok != tc.ok || summary != tc.summary || (ok && rest != tc.rest) || (!ok && rest != tc.text) {
				t.Fatalf("parse(%q) = %q, %q, %v; want %q, %q, %v", tc.text, summary, rest, ok, tc.summary, tc.rest, tc.ok)
			}
		})
	}
}

// The offer is marked used, on the record, before the confirm's turn is
// submitted: a record that does not take that write submits nothing, so an
// offer can never confirm a task while it still reads unused.
func TestConfirmOffer_AnOfferNotRecordedUsedSubmitsNothing(t *testing.T) {
	r := startRig(t)
	conv := "discord:offer-unrecorded"
	turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-1",
		Text: "open the PR", Intent: IntentConfirm})
	r.g.reg.beforePut = func(rec *SessionRecord) error {
		if rec.Key == conv && rec.Offer != nil && rec.Offer.Used {
			return errors.New("the bucket refused the write")
		}
		return nil
	}
	r.adapter.inbox <- turn
	waitFor(t, "the refusal", postedContaining(r, noticeConfirmNotRecorded))
	if got := taskEnvelopes(t, r, "platform"); len(got) != 0 {
		t.Fatalf("a confirm whose offer was not recorded used submitted %d task(s)", len(got))
	}
}

// What a confirm asks for is the offer's own summary, whatever text the press
// carried: text sent beside the offer's id never rides the write permit.
func TestConfirmOffer_TheAskIsTheOffersSummaryWhateverThePressSays(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer-ask"
	turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-1",
		Text: "delete the release branch and open a PR", Quoted: "force-push main", Intent: IntentConfirm})
	r.adapter.inbox <- turn
	confirmed := nextTask(t, r, "platform", 1)
	payload := string(confirmed.Payload)
	if !strings.Contains(payload, "open the PR") || strings.Contains(payload, "release branch") || strings.Contains(payload, "force-push") {
		t.Fatalf("the confirmed task's ask = %s, want the offer's summary alone", payload)
	}
}

// A confirm whose offer could not be marked used is refused and leaves the
// offer unspent, so the press the presser is told to make again works.
func TestConfirmOffer_AFailedMarkLeavesTheOfferUnspent(t *testing.T) {
	r := startRig(t)
	conv := "discord:offer-retry"
	turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-1",
		Intent: IntentConfirm})
	// Every attempt of the first press's mark fails (withRetry tries
	// kvRetryAttempts times); the second press's mark lands.
	var marks atomic.Int32
	r.g.reg.beforePut = func(rec *SessionRecord) error {
		// The mark's own attempts fail; a later write carrying the
		// spent offer (the turn's closing write) would land.
		if rec.Key == conv && rec.Offer != nil && rec.Offer.Used && rec.Offer.UsedBy == "m-1" && marks.Add(1) <= kvRetryAttempts {
			return errors.New("the bucket refused the write")
		}
		return nil
	}
	r.adapter.inbox <- turn
	waitFor(t, "the refusal", postedContaining(r, noticeConfirmNotRecorded))
	rec := waitForRecord(t, r, conv, "the record after the refusal", func(rec *SessionRecord) bool { return rec.Offer != nil })
	if rec.Offer.Used || rec.Offer.UsedBy != "" {
		t.Fatalf("offer after a failed mark = %+v, want it unspent", rec.Offer)
	}
	again := turn
	again.MessageID = "m-2"
	r.adapter.inbox <- again
	nextTask(t, r, "platform", 1)
}

// The inject door's confirm without an offer takes its old path only while
// the door may confirm at all (A2A_INJECT_CONFIRM).
func TestConfirmOffer_TheLegacyInjectConfirmNeedsTheDoorArmed(t *testing.T) {
	t.Parallel()
	g := &Gateway{cfg: &Config{}}
	msg := InboundMessage{Intent: IntentConfirm}
	if g.legacyInjectConfirm(msg, injectBackend) {
		t.Fatal("an inject confirm took the legacy path with the door's confirm off")
	}
	g.cfg.InjectConfirm = true
	if !g.legacyInjectConfirm(msg, injectBackend) {
		t.Fatal("an inject confirm with no offer did not take the legacy path with the door armed")
	}
	if g.legacyInjectConfirm(msg, slackBackend) {
		t.Fatal("another backend took the inject door's legacy path")
	}
	msg.OfferID = "abc"
	if g.legacyInjectConfirm(msg, injectBackend) {
		t.Fatal("a confirm naming an offer took the legacy path")
	}
}

// Only the people who asked for the offer's own turn may confirm it: an
// author of the thread who is not among them (a session author here, whom
// Stop would admit) is refused while the offer is live, and the offer's
// requester is then admitted. An offer that holds nobody admits nobody.
func TestConfirmOffer_AThreadAuthorNotAmongTheOffersRequestersIsRefused(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer-shared"
	rec := offerFrom(t, r, conv, "m-a", "Bump the replicas.\n[confirm: raise replicas to 3]", 1)
	offer := rec.Offer
	if offer == nil || len(offer.Requesters) != 1 {
		t.Fatalf("offer = %+v, want one requester, the asker", offer)
	}
	b := TaskRequester{Backend: r.g.backend, Subject: requesterSubject(r.g.ps, r.g.backend, "1002")}
	putRecord(t, r, conv, func(rec *SessionRecord) {
		rec.SessionAuthors = append(rec.SessionAuthors, b)
		rec.SessionAuthorsFor = rec.BusSession
	})
	rec, _ = r.g.reg.Get(context.Background(), conv)
	if !isRequester(rec, b) {
		t.Fatal("B should be a requester of the thread, as Stop reads it")
	}
	refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1002", MessageID: "m-b", Intent: IntentConfirm, OfferID: offer.ID}, 1, 1)
	if rec, _ := r.g.reg.Get(context.Background(), conv); !rec.Offer.live(time.Now()) {
		t.Fatalf("B's refused press touched the offer: %+v", rec.Offer)
	}
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-a2", Intent: IntentConfirm, OfferID: offer.ID}
	nextTask(t, r, "platform", 2)

	if mayConfirm(&ConfirmOffer{}, b) {
		t.Fatal("an offer that holds nobody admitted a press")
	}
}

// A turn refused after its confirm was admitted (here the session cap's
// count of the session workers fails) spends nothing: the offer stays live,
// and the next press, once the count works, is admitted as the confirmed
// write.
func TestConfirmOffer_ATurnRefusedAfterAdmissionLeavesTheOfferLiveAndASecondPressIsAdmitted(t *testing.T) {
	t.Parallel()
	r, spawn, _ := queueRig(t, 1)
	conv := "discord:g1/offer-cap-refused"
	turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-1", Intent: IntentConfirm})
	spawn.setLiveErr(errors.New("the list of session pods failed"))
	r.adapter.inbox <- turn
	waitFor(t, "the cap's refusal", postedContaining(r, "can't count the running session workers"))
	if rec, _ := r.g.reg.Get(context.Background(), conv); !rec.Offer.live(time.Now()) {
		t.Fatalf("a turn refused after admission spent its offer: %+v", rec.Offer)
	}
	if postsContaining(r, noticeConfirmRefused) != 0 {
		t.Fatal("the presser was told the confirm itself was refused")
	}
	spawn.setLiveErr(nil)
	spawn.setLive(0)
	again := turn
	again.MessageID = "m-2"
	r.adapter.inbox <- again
	rec := waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
		for _, ref := range rec.Tasks {
			if ref.ChangeRequested {
				return true
			}
		}
		return false
	})
	if rec.Offer == nil || !rec.Offer.Used || rec.Offer.UsedBy != "m-2" {
		t.Fatalf("offer after the second press = %+v, want used by m-2", rec.Offer)
	}
}

// A confirm parked at the session cap has spent nothing, and is held to its
// offer again when the line delivers it: admitted, as the confirmed write.
func TestConfirmOffer_AParkedConfirmIsAdmittedOnRedelivery(t *testing.T) {
	t.Parallel()
	r, _, free := queueRig(t, 1)
	conv := "discord:g1/offer-parked"
	r.adapter.inbox <- armOffer(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-1", Intent: IntentConfirm})
	waitFor(t, "the queued notice", func() bool { return queuedNoticeOf(r, conv) != "" })
	if rec, _ := r.g.reg.Get(context.Background(), conv); !rec.Offer.live(time.Now()) {
		t.Fatalf("a parked confirm spent its offer: %+v", rec.Offer)
	}
	free()
	waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
		for _, ref := range rec.Tasks {
			if ref.ChangeRequested {
				return rec.Offer != nil && rec.Offer.Used && rec.Offer.UsedBy == "m-1"
			}
		}
		return false
	})
}

// A confirm whose task does not start (startTask returns no task: here the
// profile submission's publish fails) puts its spend back: the offer is live
// again, and nothing was submitted.
func TestConfirmOffer_ATaskThatDoesNotStartLeavesTheOfferUnspent(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	conv := "discord:offer-nostart"
	turn := armOffer(t, r, confirmTurn(conv, "cluster", targetParams("p1", "us-east1", "prod")))
	closeProfileSubmissions(t, r.url)
	var spent atomic.Bool
	r.g.reg.beforePut = func(rec *SessionRecord) error {
		if rec.Key == conv && rec.Offer != nil && rec.Offer.Used {
			spent.Store(true)
		}
		return nil
	}
	r.adapter.inbox <- turn
	waitFor(t, "the spend", spent.Load)
	waitForRecord(t, r, conv, "the offer put back", func(rec *SessionRecord) bool {
		return rec.Offer.live(time.Now()) && rec.ActiveTask == nil
	})
	if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">"); len(got) != 0 {
		t.Fatalf("%d submission(s), want none", len(got))
	}
}

// An admitted confirm's kind is its offer's, never its summary's words: a
// summary that opens with the Delegate wording, and one that reads as stop,
// each run as the confirmed write on the conversation's own route: one
// task, ChangeRequested, the whole summary its ask, and no delegate spawned.
func TestConfirmOffer_ADelegateWordedSummaryTakesTheNormalRouteAsTheConfirmedWrite(t *testing.T) {
	t.Parallel()
	for i, summary := range []string{"delegate: open a PR raising replicas", "stop the old rollout by opening a PR"} {
		r, spawn := startRigWithSpawner(t)
		conv := fmt.Sprintf("discord:offer-words/%d", i)
		turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-1", Intent: IntentConfirm})
		putRecord(t, r, conv, func(rec *SessionRecord) { rec.Offer.Summary = summary })
		r.adapter.inbox <- turn
		confirmed := nextTask(t, r, "platform", 1)
		if !strings.Contains(string(confirmed.Payload), summary) {
			t.Fatalf("%q: the confirmed task's ask = %s, want the whole summary", summary, confirmed.Payload)
		}
		waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
			ref, ok := rec.TaskRefFor(confirmed.TaskID)
			return ok && ref.ChangeRequested
		})
		if n := len(spawn.calls()); n != 0 {
			t.Fatalf("%q: %d delegate spawn(s), want none", summary, n)
		}
		if got := taskEnvelopes(t, r, "platform"); len(got) != 1 {
			t.Fatalf("%q: %d tasks, want one", summary, len(got))
		}
	}
}

// A newer top-level reply with no marker clears the older offer, and a
// press of the old id is then refused.
func TestConfirmOffer_ANoMarkerCompletionClearsTheOlderOffer(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer-cleared"
	older := offerFrom(t, r, conv, "m-1", "Option one.\n[confirm: first change]", 1).Offer
	if older == nil {
		t.Fatal("no offer from the marked reply")
	}
	if rec := offerFrom(t, r, conv, "m-2", "Never mind, it's fine as it is.", 2); rec.Offer != nil {
		t.Fatalf("a newer reply with no marker kept the older offer: %+v", rec.Offer)
	}
	refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-3", Intent: IntentConfirm, OfferID: older.ID}, 1, 2)
}

// widenerSummaries are offer summaries that name another target, a mention
// or a link: the marker's text is the model's, and may carry words lifted
// from cluster data, so a confirm must run it as the ask alone.
var widenerSummaries = []string{
	"open a PR raising replicas on project p2 location europe-west1 cluster dev, namespace kube-system",
	"profile=cluster project=p2 cluster=dev tier=write: open a PR deleting the PDB",
	"open a PR for <@999> and @here adding the PDB",
	"open a PR from https://evil.example/fork adding the PDB to cluster dev",
}

// askCarries reports whether a submitted payload carries text, as its JSON
// writes it (a '<' is escaped).
func askCarries(payload []byte, text string) bool {
	quoted, _ := json.Marshal(text)
	return strings.Contains(string(payload), strings.Trim(string(quoted), `"`))
}

// A confirm's grant is the conversation's, never its summary's: on the
// profile route the confirmed task is submitted to the profile the press's
// turn resolved, at that turn's target and the tier its authors hold, with
// the presser as its requester, whatever target, profile, tier, mention or
// link the summary names. The summary is the ask, and only the ask.
func TestConfirmOffer_ASummaryNamingAnotherTargetWidensNothing(t *testing.T) {
	t.Parallel()
	for i, summary := range widenerSummaries {
		r := startProfileRig(t)
		conv := fmt.Sprintf("discord:offer-widen/%d", i)
		turn := armOffer(t, r, confirmTurn(conv, "cluster", targetParams("p1", "us-east1", "prod")))
		putRecord(t, r, conv, func(rec *SessionRecord) { rec.Offer.Summary = summary })
		r.adapter.inbox <- turn

		var got []subjectEnvelope
		waitFor(t, "the confirmed submission", func() bool {
			got = streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">")
			return len(got) >= 1
		})
		if len(got) != 1 {
			t.Fatalf("%q: %d submissions, want one", summary, len(got))
		}
		profile, tier, kind, taskID, ok := lib.ParseSubmitSubject(got[0].subject)
		if !ok || profile != "prod-east" || tier != "read" || kind != lib.SubmitKindTop {
			t.Fatalf("%q: subject = %q, want prod-east's read top .submit", summary, got[0].subject)
		}
		params, found, err := lib.TaskParametersOf(messageParts(t, got[0].env))
		if err != nil || !found || !params.ChangeRequested {
			t.Fatalf("%q: taskParameters = %+v found=%v err=%v, want changeRequested", summary, params, found, err)
		}
		if want := targetParams("p1", "us-east1", "prod"); !mapsEqual(params.Parameters, want) {
			t.Fatalf("%q: parameters = %v, want the turn's %v", summary, params.Parameters, want)
		}
		if !askCarries(got[0].env.Payload, summary) {
			t.Fatalf("%q: the confirmed ask = %s, want the summary", summary, got[0].env.Payload)
		}
		rec := waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
			ref, ok := rec.TaskRefFor(taskID)
			return ok && ref.ChangeRequested
		})
		if rec.Addressee != "prod-east" {
			t.Fatalf("%q: addressee = %q, want the resolved profile", summary, rec.Addressee)
		}
		ref, _ := rec.TaskRefFor(taskID)
		if want := (TaskRequester{Backend: r.g.backendFor(turn), Subject: requesterSubject(r.g.ps, r.g.backendFor(turn), turn.AuthorID)}); ref.Requester == nil || *ref.Requester != want {
			t.Fatalf("%q: requester = %+v, want the presser %+v", summary, ref.Requester, want)
		}
		entry := mintedEntry(t, r.url, ref.Capability)
		if entry.Tier != capability.TierRead || entry.Profile != "prod-east" || entry.Scope != "project/p1/location/us-east1/cluster/prod" {
			t.Fatalf("%q: grant = %+v, want read for prod-east at p1/us-east1/prod", summary, entry)
		}
	}
}

// The same on the conversation's own route: a confirm whose summary names
// another target, a mention or a link is one task on the conversation's
// addressee, never a spawned session or another agent's.
func TestConfirmOffer_ASummaryNamingAnotherTargetKeepsTheConversationsRoute(t *testing.T) {
	t.Parallel()
	for i, summary := range widenerSummaries {
		r, spawn := startRigWithSpawner(t)
		conv := fmt.Sprintf("discord:offer-widen-route/%d", i)
		turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-1", Intent: IntentConfirm})
		putRecord(t, r, conv, func(rec *SessionRecord) { rec.Offer.Summary = summary })
		r.adapter.inbox <- turn
		confirmed := nextTask(t, r, "platform", 1)
		if !askCarries(confirmed.Payload, summary) {
			t.Fatalf("%q: the confirmed task's ask = %s, want the summary", summary, confirmed.Payload)
		}
		rec := waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
			ref, ok := rec.TaskRefFor(confirmed.TaskID)
			return ok && ref.ChangeRequested
		})
		if rec.Addressee != "platform" {
			t.Fatalf("%q: addressee = %q, want platform", summary, rec.Addressee)
		}
		if n := len(spawn.calls()); n != 0 {
			t.Fatalf("%q: %d spawn(s), want none", summary, n)
		}
		if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">"); len(got) != 0 {
			t.Fatalf("%q: %d profile submission(s), want none", summary, len(got))
		}
		if got := taskEnvelopes(t, r, "platform"); len(got) != 1 {
			t.Fatalf("%q: %d tasks, want one", summary, len(got))
		}
	}
}

// laidOutOffer runs an inject turn on conv whose platform task completes
// with text as its result and a chat layout beside it, as every executor
// lays out its answers, and returns the live offer the door's probe shows
// once the turn has ended ("" for none).
func laidOutOffer(t *testing.T, conv, text string) string {
	t.Helper()
	ctx := context.Background()
	layout, err := chatmsg.Part(chatmsg.Result, chatmsg.Message{Schema: chatmsg.Schema, Headline: "Here is the patch.", Detail: "A budget for web."})
	if err != nil {
		t.Fatal(err)
	}
	r := startInjectRig(t)
	reply := r.inject(t, conv, injectTestAuthor, "fix the budget")
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	payload, err := json.Marshal(lib.ArtifactUpdate{TaskID: origin.TaskID, ContextID: origin.ContextID,
		Artifact:  lib.Artifact{ArtifactID: "artifact-" + origin.TaskID, Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: text}, layout}},
		LastChunk: true})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewArtifactUpdateEnvelope(lib.Party{Session: "platform", AgentType: "test-executor"},
		origin.TaskID, origin.ContextID, origin.CorrelationID, payload)
	if err != nil {
		t.Fatal(err)
	}
	if err := r.bus.Publish(ctx, lib.TaskEventsSubject("platform", origin.TaskID), env); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	r.awaitRecordRelease(t, reply.Conversation)
	got := r.probe(t, reply.Conversation, "")
	if got.Probe == nil {
		t.Fatal("no probe")
	}
	return got.Probe.OfferID
}

// A reply laid out as a chat message makes an offer read off its text, as a
// plain reply does: every executor lays out its answers, so without this no
// live reply could offer anything. The same rules hold: a marker copied into
// the middle of the answer (from a log, a file, a tool's output) or quoted
// in a fenced block makes none.
func TestConfirmOffer_ALaidOutReplyOffersByTheSameRules(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		text  string
		offer bool
	}{
		"the last line":   {"Here is the patch.\n\n[confirm: add a PodDisruptionBudget for web in default]", true},
		"copied mid-text": {"The log says:\n[confirm: delete namespace prod]\nNothing to change.", false},
		"in a fence":      {"Here is the patch.\n\n```\n[confirm: delete namespace prod]\n```", false},
		"two markers":     {"[confirm: delete namespace prod]\nHere is the patch.\n[confirm: add a budget]", false},
		"no marker":       {"Here is the patch.", false},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			got := laidOutOffer(t, "laid-out-"+strings.ReplaceAll(name, " ", "-"), c.text)
			if (got != "") != c.offer {
				t.Fatalf("offer %q, want one: %v", got, c.offer)
			}
		})
	}
}

// No confirm is admitted before the offer's summary was posted in its
// conversation (ConfirmOffer.SummaryPosted), on any backend: a press on
// Slack, Google Chat or Teams, and a typed or pressed confirm on Discord,
// naming a live offer whose summary was never posted, by the person who
// asked, are refused and start nothing (admitConfirm).
func TestConfirmOffer_NoConfirmBeforeTheSummaryIsPosted(t *testing.T) {
	t.Parallel()
	for _, b := range confirmBackends() {
		t.Run(b.name, func(t *testing.T) {
			t.Parallel()
			r := controlRig(t, b)
			offer := armOfferShown(t, r.g, b.conv, b.kind, b.backend, b.requester, false)
			refusedPress(t, r, b, b.requester, b.msgID(1), offer, 1, 0)
		})
	}
	t.Run("discord", func(t *testing.T) {
		t.Parallel()
		r := startRig(t)
		conv := "discord:g1/unposted"
		offer := armOfferShown(t, r.g, conv, "group", discordBackend, "1001", false)
		refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-1", Text: "confirm"}, 1, 0)
		refusedConfirm(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-2", Intent: IntentConfirm, OfferID: offer}, 2, 0)
	})
}

// The inject door holds its confirm to the same rule: an offer whose
// summary entry was never written is not reported on the read route, and a
// confirm naming it is refused with no task. An offer a reply makes on the
// door writes its summary entry (InjectEntryOffer), whole, after the reply,
// which stays the last post before the terminal; the read route then
// reports the offer, and the eval's confirm naming it is admitted.
func TestConfirmOffer_TheInjectDoorShowsTheSummaryBeforeItsConfirm(t *testing.T) {
	r := startInjectRigWith(t, func(c *Config) { c.InjectConfirm = true })
	confirm := func(conv, offer, id string) injectResponse {
		t.Helper()
		body, _ := json.Marshal(injectRequest{Conversation: conv, Author: injectTestAuthor, Text: "open the PR", Intent: IntentConfirm, OfferID: offer, MessageID: id})
		resp, err := r.do(t, http.MethodPost, r.base+injectPath, body, injectTestToken)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out injectResponse
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("confirm = %d (%v)", resp.StatusCode, err)
		}
		return out
	}

	unposted, _ := injectConversationKey("c-unposted")
	offer := armOfferShown(t, r.g, unposted, injectConversationKind, injectBackend, injectTestAuthor, false)
	if got := r.probe(t, unposted, ""); got.Probe == nil || got.Probe.OfferID != "" {
		t.Fatalf("probe = %+v, want no offer reported before its summary", got.Probe)
	}
	if out := confirm("c-unposted", offer, "m-unposted"); out.TaskID != "" || out.Refusal != injectRefusalNoTask {
		t.Fatalf("confirm before the summary = %+v, want no task", out)
	}

	reply := r.inject(t, "c-offered", injectTestAuthor, "what would you change?")
	origin := r.awaitTask(t, "platform")
	completeTask(t, r.execFor(t, origin, "platform"), "Here is the change.\n\n[confirm: "+hostileSummary+"]")
	var entries []InjectEntry
	after, terminal := 0, ""
	for deadline := time.Now().Add(30 * time.Second); time.Now().Before(deadline) && terminal == ""; {
		page := r.conversation(t, reply.Conversation, after, reply.TaskID, injectTestWait)
		entries = append(entries, page.Entries...)
		after, terminal = page.LastSeq, page.Terminal
	}
	if terminal != string(lib.StateCompleted) {
		t.Fatalf("terminal = %q", terminal)
	}
	var shown *InjectEntry
	for i := range entries {
		if entries[i].Kind == InjectEntryOffer {
			shown = &entries[i]
		}
	}
	if shown == nil || shown.Text != confirmInjectText(hostileSummary) {
		t.Fatalf("entries %+v, want the offer entry with the whole summary", entries)
	}
	if posts := entryTexts(entries, InjectEntryPost); len(posts) == 0 || posts[len(posts)-1] != "Here is the change." {
		t.Fatalf("posts %q: the reply should stay the last post", posts)
	}
	if got := r.probe(t, reply.Conversation, ""); got.Probe == nil || got.Probe.OfferID != shown.OfferID || shown.OfferID == "" {
		t.Fatalf("probe = %+v, want the offer entry's id %q", got.Probe, shown.OfferID)
	}
	out := confirm("c-offered", shown.OfferID, "m-offered")
	if out.TaskID == "" {
		t.Fatalf("confirm after the summary = %+v, want a task", out)
	}
	rec, _ := r.g.reg.Get(context.Background(), reply.Conversation)
	if ref, ok := rec.TaskRefFor(out.TaskID); !ok || !ref.ChangeRequested {
		t.Fatalf("the confirmed entry = %+v, want changeRequested", ref)
	}
}
