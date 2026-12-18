package gateway

// A confirm that names the change it approves (#4429). A worker may open a
// pull request only when its task was submitted with
// TaskParameters.ChangeRequested, which the gateway sets for a turn that
// arrives with IntentConfirm. Here that intent is tied to what the agent
// actually offered: a top-level task's final reply that carries a line
// `[confirm: <one-line summary>]` leaves an offer on the conversation's
// record (ConfirmOffer), with an id the gateway minted, and the marker line
// is taken out of the posted reply. A confirm is admitted only when it names
// that offer by id, the offer is unused and unexpired, and the presser is a
// requester of the thread (mayConfirm); the offer is spent, and the record
// written, before the confirm's turn is submitted, so a second press of the
// same offer confirms nothing.
//
// What the agent can do is offer: the press is a person's, on an identity
// the backend verified, naming an id the gateway minted. A `[next: …]` line
// is a suggestion and never an offer, and a delegated child's reply, a
// wake's and a steer's turn answer never make one: only a top-level task's
// own final reply does.
//
// Inert on its own: no chat backend draws a Confirm button yet and no
// persona writes the marker, so nothing a person uses changes. The console's
// confirm frame (chat.console.<token>.confirm) keeps its path and is not
// held to an offer (#8812 removes it); the inject door's confirm names its
// offer (injectRequest.OfferID), which its read route reports
// (probeReport.OfferID).

import (
	"context"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

const (
	// confirmOfferTTL is how long an offer waits for its press: a day, or
	// less where the session ends sooner (offerExpiry).
	confirmOfferTTL = 24 * time.Hour
	// confirmOfferIDBytes is an offer id's random part, written as twice as
	// many lowercase hex digits.
	confirmOfferIDBytes = 16
	// confirmOfferSummaryMax bounds an offer's summary, in runes: one line a
	// button or a notice can show whole.
	confirmOfferSummaryMax = 200
	// confirmMarkerOpen and confirmMarkerClose wrap the marker line a reply
	// carries its offer on.
	confirmMarkerOpen  = "[confirm:"
	confirmMarkerClose = "]"
)

// noticeConfirmRefused is what a refused confirm press is told, after
// noticeTurnNotStarted: which rule the press missed, said once for all of
// them, since a presser who is not a requester is not told more about the
// offer than one who is. Like refusedPressNotice it says "here", not "this
// thread", since a group chat has no thread.
const noticeConfirmRefused = "only the person who asked can confirm here, once, on the newest offer, within a day of it"

// noticeConfirmNotRecorded is a confirm that passed every check but whose
// offer could not be marked used on the record: nothing is submitted, since
// an offer not recorded as spent could be pressed again.
const noticeConfirmNotRecorded = "the confirm could not be recorded; press it again"

// ConfirmOffer is a change the agent offered to make, waiting for a
// requester's confirm (SessionRecord.Offer). ID is the gateway's own,
// random and unguessable, and the only thing a press names. TaskID is the
// top-level task whose final reply carried the marker; Summary the
// marker's text, bounded and free of control characters
// (parseConfirmMarker). Expires is Created plus confirmOfferTTL, capped at
// the session's end (offerExpiry). Used is set, and the record written,
// before the confirm's turn is submitted; UsedBy is the message that spent
// it, so the same turn re-delivered from the session cap's line is not
// refused by its own press (offerRedelivery).
type ConfirmOffer struct {
	ID      string    `json:"id"`
	TaskID  string    `json:"taskId"`
	Summary string    `json:"summary"`
	Created time.Time `json:"created"`
	Expires time.Time `json:"expires"`
	Used    bool      `json:"used,omitempty"`
	UsedBy  string    `json:"usedBy,omitempty"`
}

// live reports whether the offer can still be confirmed at now: unused and
// unexpired.
func (o *ConfirmOffer) live(now time.Time) bool {
	return o != nil && !o.Used && now.Before(o.Expires)
}

// parseConfirmMarker finds the one offer a reply carries: its last line,
// outside any fenced block, exactly `[confirm: <summary>]`, surrounding
// blanks aside. It returns the
// summary and the reply with that line taken out, and false, with the reply
// as it was, when there is no marker line, more than one, or one whose
// summary is empty, longer than confirmOfferSummaryMax, or holds a control
// or format character or a bracket. A reply that is nothing but the marker
// makes no offer either: there would be no reply left to post. A `[next: …]`
// line never matches.
func parseConfirmMarker(text string) (summary, rest string, ok bool) {
	lines := strings.Split(text, "\n")
	at := -1
	fenced := false
	last := -1
	for i, line := range lines {
		t := strings.TrimSpace(line)
		if strings.HasPrefix(t, "```") || strings.HasPrefix(t, "~~~") {
			fenced = !fenced
			last = i
			continue
		}
		if t != "" {
			last = i
		}
		// A line inside a fenced block is quoted text, never an offer.
		if fenced || !strings.HasPrefix(t, confirmMarkerOpen) || !strings.HasSuffix(t, confirmMarkerClose) {
			continue
		}
		if at >= 0 {
			return "", text, false
		}
		at = i
		summary = strings.TrimSpace(strings.TrimSuffix(strings.TrimPrefix(t, confirmMarkerOpen), confirmMarkerClose))
	}
	// The marker is the reply's last line: one echoed from a child's reply or
	// fetched text in the middle of the answer is not the agent's offer.
	if at < 0 || at != last || fenced || !offerSummaryWellFormed(summary) {
		return "", text, false
	}
	rest = strings.Join(append(lines[:at:at], lines[at+1:]...), "\n")
	rest = strings.TrimRight(strings.TrimLeft(rest, "\r\n"), " \t\r\n")
	if strings.TrimSpace(rest) == "" {
		return "", text, false
	}
	return summary, rest, true
}

// offerSummaryWellFormed holds an offer's summary to one bounded, printable
// line: not empty, at most confirmOfferSummaryMax runes, valid UTF-8, and no
// control character, format character (a bidi override among them) or
// bracket.
func offerSummaryWellFormed(s string) bool {
	if s == "" || !utf8.ValidString(s) || utf8.RuneCountInString(s) > confirmOfferSummaryMax {
		return false
	}
	for _, r := range s {
		if unicode.IsControl(r) || unicode.Is(unicode.Cf, r) || r == '[' || r == ']' {
			return false
		}
	}
	return true
}

// offerExpiry is when an offer made at created lapses: confirmOfferTTL
// later, or at the session's end if that is sooner. A session record ends
// when the reap prunes it, SessionTTL past its last activity
// (sessionPruneDue), and the completion that makes the offer is that
// activity (relayTerminal stamps LastActivity), so the session's end is
// SessionTTL past created at the earliest. A "/new" deletes the record, and
// the offer with it.
func (g *Gateway) offerExpiry(created time.Time) time.Time {
	ttl := confirmOfferTTL
	if g.cfg.SessionTTL > 0 && g.cfg.SessionTTL < ttl {
		ttl = g.cfg.SessionTTL
	}
	return created.Add(ttl)
}

// takeOffer reads the offer a completed task's final reply carries, and
// returns the reply to post: with the marker line out when it made an
// offer, as it was otherwise. Only a top-level task's own reply makes one,
// on a conversation a person reads: not a delegated child's or a wake's,
// not a reply laid out as a chat message (the layout, not the text, is
// what is shown), not the console's (it renders replies off TASKS, so
// there is no post to take the line out of), and not a schedule's or a
// trigger's run. A newer offer replaces the conversation's older one.
func (g *Gateway) takeOffer(rec *SessionRecord, ref TaskRef, taskID, result string, laidOut bool) string {
	if ref.ID == "" || ref.Role != "" || ref.ParentTaskID != "" || laidOut ||
		isConsoleConversation(rec.Key) || deliversRunReport(rec, ref) {
		return result
	}
	summary, rest, ok := parseConfirmMarker(result)
	if !ok {
		return result
	}
	now := time.Now().UTC()
	replaced := ""
	if rec.Offer != nil {
		replaced = rec.Offer.ID
	}
	rec.Offer = &ConfirmOffer{
		ID:      randHex(confirmOfferIDBytes),
		TaskID:  taskID,
		Summary: summary,
		Created: now,
		Expires: g.offerExpiry(now),
	}
	g.log.Info("confirm offer recorded", "conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID),
		"offer", rec.Offer.ID, "expires", rec.Offer.Expires, "replaced", replaced)
	return rest
}

// mayConfirm reports whether author may confirm an offer on rec's thread:
// a requester the record holds, as for Stop (mayStop, isRequester), on
// every backend. Unlike Stop it fails closed: when the record cannot tell
// who asked (cannotTellWhoAsked), nobody may, since a confirm grants a
// write permit where a Stop only cancels.
func mayConfirm(rec *SessionRecord, author TaskRequester) bool {
	if cannotTellWhoAsked(rec) {
		return false
	}
	return isRequester(rec, author)
}

// confirmRefusal says why msg, a confirm from presser, may not spend rec's
// offer at now, and "" when it may: the record holds an offer, the press
// names it, it is unused and unexpired, and the presser may confirm
// (mayConfirm). The reason is for the log alone; the presser is told
// noticeConfirmRefused whichever it is.
func confirmRefusal(rec *SessionRecord, msg InboundMessage, presser TaskRequester, now time.Time) string {
	offer := rec.Offer
	switch {
	case msg.OfferID == "":
		return "no offer named"
	case offer == nil:
		return "no offer on this conversation"
	case offer.ID != msg.OfferID:
		return "not this conversation's offer"
	case offer.Used:
		return "offer already used"
	case !now.Before(offer.Expires):
		return "offer expired"
	case !mayConfirm(rec, presser) && cannotTellWhoAsked(rec):
		return "cannot tell who asked"
	case !mayConfirm(rec, presser):
		return "not a requester in this conversation"
	}
	return ""
}

// offerRedelivery reports whether msg is the confirm that already spent
// rec's offer, delivered again by the session cap's line
// (session_cap_queue.go): the turn was parked after its press was
// recorded, and its retry is that turn, not a second press. Only the
// gateway sets capReplay and capRetry, never an adapter; capRetry, set on
// the parked turn alone, keeps a second press queued behind it (which
// carries capReplay but no retry ticket) from passing as the first.
func offerRedelivery(rec *SessionRecord, msg InboundMessage) bool {
	o := rec.Offer
	return msg.capReplay && msg.capRetry != 0 && o != nil && o.Used && msg.OfferID == o.ID && msg.MessageID != "" && o.UsedBy == msg.MessageID
}

// admitConfirm holds a confirm (IntentConfirm, from any backend but the
// console's frame) to its offer, and reports whether its turn may go on.
// Admitted, the offer is marked used and the record written before the
// turn is submitted, so a double press can't confirm twice; a record that
// does not take the write admits nothing, and leaves the offer unspent. The
// confirm asks for the offer's summary, whatever text it carried
// (askForOffer). Refused,
// nothing is submitted and nothing steered: the presser is told
// noticeConfirmRefused, privately where the backend can (tellsRefusedPresser,
// as a refused Stop press is on Google Chat), and in a plain post
// otherwise.
func (g *Gateway) admitConfirm(ctx context.Context, rec *SessionRecord, msg *InboundMessage, backend string) bool {
	if offerRedelivery(rec, *msg) {
		askForOffer(msg, rec.Offer)
		return true
	}
	presser := TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}
	if why := confirmRefusal(rec, *msg, presser, time.Now().UTC()); why != "" {
		g.log.Info("confirm refused", "backend", backend, "conversation", rec.Key, "reason", why)
		g.tellConfirmRefused(rec.Key, *msg, backend, noticeTurnNotStarted+noticeConfirmRefused)
		return false
	}
	offer := rec.Offer
	offer.Used, offer.UsedBy = true, msg.MessageID
	if err := withRetry(kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		// Not spent: the press is refused and the presser told to press
		// again, so the record the turn writes at its end must not carry
		// the offer as used.
		offer.Used, offer.UsedBy = false, ""
		g.log.Error("confirm refused: the offer could not be marked used", "conversation", rec.Key, "offer", offer.ID, "err", err)
		g.tellConfirmRefused(rec.Key, *msg, backend, noticeTurnNotStarted+noticeConfirmNotRecorded)
		return false
	}
	askForOffer(msg, offer)
	// The offer's task is on the "confirm offer recorded" line, beside the
	// offer id; the turn this admits logs its own task at ingress.
	g.log.Info("confirm admitted", "backend", backend, "conversation", rec.Key, "offer", offer.ID)
	return true
}

// tellConfirmRefused tells a refused confirm's presser text: privately
// where a refused Stop press would be (tellsRefusedPresser), in a plain
// post otherwise. A private post that fails falls back to the plain one,
// so the presser is never left with a press that looks slow.
func (g *Gateway) tellConfirmRefused(conversation string, msg InboundMessage, backend, text string) {
	if tellsRefusedPresser(msg, backend) {
		if poster, ok := g.adapter.(PrivatePoster); ok {
			if err := poster.PostPrivate(conversation, msg.Viewer, text); err == nil {
				return
			}
		}
	}
	g.post(conversation, text)
}

// legacyInjectConfirm reports an inject door confirm that names no offer: the
// eval harness's confirm as it was before offers (#4429 PR 1), which the door
// takes only with A2A_INJECT_CONFIRM on an eval install. It keeps its old path
// until a persona emits the offer marker (PR 3), which makes an offer id
// required there; a confirm that names an offer is always held to it.
func (g *Gateway) legacyInjectConfirm(msg InboundMessage, backend string) bool {
	return g.cfg.InjectConfirm && backend == injectBackend && msg.OfferID == ""
}

// askForOffer makes a confirm's ask the offer's own summary, whatever text or
// quote the press carried: what the presser confirms is what the agent
// offered, never other text sent beside the offer's id.
func askForOffer(msg *InboundMessage, offer *ConfirmOffer) {
	msg.Text, msg.Quoted = offer.Summary, ""
}
