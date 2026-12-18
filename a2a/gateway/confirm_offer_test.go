package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// armOfferOn gives conv on g a record whose history holds a task author
// asked for on backend, and a live offer from that task, and returns the
// offer's id: what a confirm from author needs to be admitted.
func armOfferOn(t *testing.T, g *Gateway, conv, kind, backend, author string) string {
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
		Created: now, Expires: now.Add(confirmOfferTTL)}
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

// A record that cannot tell who asked refuses every confirm, a requester's
// too: a confirm grants a write permit, so it fails closed where Stop opens.
func TestConfirmOffer_CannotTellWhoAskedRefuses(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:offer-unknown"
	turn := armOffer(t, r, InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "m-1",
		Text: "open the PR", Intent: IntentConfirm})
	putRecord(t, r, conv, func(rec *SessionRecord) { rec.SessionAuthorsUnknown = true })
	rec, _ := r.g.reg.Get(context.Background(), conv)
	if !cannotTellWhoAsked(rec) || !mayStop(rec, slackBackend, TaskRequester{Backend: "discord", Subject: "someone"}) {
		t.Fatal("the record should open Stop to anyone")
	}
	refusedConfirm(t, r, turn, 1, 0)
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
// harness's old path until a persona emits the marker; one not shaped as the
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
	// harness (legacyInjectConfirm) until a persona emits the marker.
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
	in := SessionRecord{Key: "k", Offer: &ConfirmOffer{ID: "ab", TaskID: "task-1", Summary: "s", Created: now, Expires: now.Add(time.Hour), Used: true, UsedBy: "m"}}
	raw, err := json.Marshal(in)
	if err != nil {
		t.Fatal(err)
	}
	var back SessionRecord
	if err := json.Unmarshal(raw, &back); err != nil || back.Offer == nil || *back.Offer != *in.Offer {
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

// Only the parked turn itself, carrying the session cap's retry ticket, passes
// as the press that already spent the offer; a second press queued behind it
// carries capReplay but no ticket, and is held to the offer like any press.
func TestConfirmOffer_OnlyTheParkedTurnPassesAsItsOwnRedelivery(t *testing.T) {
	t.Parallel()
	rec := &SessionRecord{Offer: &ConfirmOffer{ID: "abc", Used: true, UsedBy: "m-1", Summary: "open the PR"}}
	msg := InboundMessage{OfferID: "abc", MessageID: "m-1", capReplay: true}
	if offerRedelivery(rec, msg) {
		t.Fatal("a queued follow-up with no retry ticket passed as the parked press")
	}
	msg.capRetry = 1
	if !offerRedelivery(rec, msg) {
		t.Fatal("the parked press with its retry ticket did not pass")
	}
	msg.MessageID = "m-2"
	if offerRedelivery(rec, msg) {
		t.Fatal("another press passed as the parked one")
	}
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
