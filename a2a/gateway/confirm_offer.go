package gateway

// A confirm that names the change it approves (#4429). A worker may open a
// pull request only when its task was submitted with
// TaskParameters.ChangeRequested, which the gateway sets for a turn that
// arrives with IntentConfirm. Here that intent is tied to what the agent
// actually offered: a top-level task's final reply that carries a line
// `[confirm: <one-line summary>]` leaves an offer on the conversation's
// record (ConfirmOffer), with an id the gateway minted, and the marker line
// is taken out of the posted reply. A confirm is admitted only when it names
// that offer by id, its whole summary has been posted in the conversation
// (ConfirmOffer.SummaryPosted), the offer is unused and unexpired, and the
// presser is a requester of the thread (mayConfirm); the offer is spent, and the record
// written, before the confirm's turn is submitted, so a second press of the
// same offer confirms nothing.
//
// What the agent can do is offer: the press is a person's, on an identity
// the backend verified, naming an id the gateway minted. A `[next: …]` line
// is a suggestion and never an offer, and a delegated child's reply, a
// wake's and a steer's turn answer never make one: only a top-level task's
// own final reply does.
//
// Slack, Google Chat and Teams draw a Confirm control under the reply that
// made the offer, and Discord posts the summary and reads a typed "confirm"
// (confirm_control.go); the cluster persona writes the marker when it
// proposes a change it did not publish (agents/cluster/persona/instructions.md). The
// console's confirm frame (chat.console.<token>.confirm) keeps its path and
// is not held to an offer (#8812 removes it); the inject door's confirm names its
// offer (injectRequest.OfferID), which its read route reports
// (probeReport.OfferID).

import (
	"context"
	"slices"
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
// (parseConfirmMarker). Requesters are the people who asked for that
// task: its requester and its steer authors, copied when the offer is made,
// and the only people who may confirm it (mayConfirm). Expires is Created
// plus confirmOfferTTL, capped at the session's end (offerExpiry). Used is
// set, and the record written, once every check the confirmed turn meets
// has passed and just before its task is submitted (spendOffer); UsedBy is
// the message that spent it, so a submission that fails puts back only its
// own spend (unspendOffer).
type ConfirmOffer struct {
	ID         string          `json:"id"`
	TaskID     string          `json:"taskId"`
	Summary    string          `json:"summary"`
	Requesters []TaskRequester `json:"requesters,omitempty"`
	Created    time.Time       `json:"created"`
	Expires    time.Time       `json:"expires"`
	Used       bool            `json:"used,omitempty"`
	UsedBy     string          `json:"usedBy,omitempty"`
	// ControlMessageID is the message the backend posted the offer's
	// summary on (postOfferControl), with its Confirm control where it
	// draws one, edited when the offer is spent or replaced so it stops
	// inviting presses (closeOfferControl); empty where nothing was posted
	// or nothing is edited (the inject door).
	ControlMessageID string `json:"controlMessageId,omitempty"`
	// SummaryPosted is set once the offer's whole summary has been posted
	// in its conversation, with the line saying how to confirm it there
	// (postOfferControl). The summary is model text nothing checks against
	// the change, the marker line is taken out of the reply and a button's
	// label is cut, so until it is set no confirm of the offer is admitted
	// (confirmRefusal), on any backend or door. A record written before the
	// field existed decodes without it, and its offer can't be confirmed.
	SummaryPosted bool `json:"summaryPosted,omitempty"`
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
// not the console's (it renders replies off TASKS, so there is no post to
// take the line out of), and not a schedule's or a trigger's run. A reply
// laid out as a chat message makes one too, read off its text by the same
// rules as a plain reply: every executor lays out its answers
// (a2a/lib/chatanswer), and one whose layout reads the marker as plumbing
// shows nothing of it. A layout from an executor that doesn't still shows
// the line, as the text did before offers existed. A newer offer replaces the conversation's older one, and
// a newer such reply with no offer clears it: the conversation has moved
// on, and what was offered before it is no longer the agent's last word.
func (g *Gateway) takeOffer(rec *SessionRecord, ref TaskRef, taskID, result string) string {
	if ref.ID == "" || ref.Role != "" || ref.ParentTaskID != "" ||
		isConsoleConversation(rec.Key) || deliversRunReport(rec, ref) {
		return result
	}
	summary, rest, ok := parseConfirmMarker(result)
	if !ok {
		if rec.Offer != nil {
			g.log.Info("confirm offer cleared: a newer reply offered nothing", "conversation", rec.Key, lib.LogKeyTask, taskID,
				correlationAttr(ref.CorrelationID), "offer", rec.Offer.ID)
			if !rec.Offer.Used {
				g.closeOfferControl(rec.Key, rec.Offer, confirmClosedCleared)
			}
			rec.Offer = nil
		}
		return result
	}
	now := time.Now().UTC()
	replaced := ""
	if rec.Offer != nil {
		replaced = rec.Offer.ID
		if !rec.Offer.Used {
			g.closeOfferControl(rec.Key, rec.Offer, confirmClosedReplaced)
		}
	}
	// Who asked for the turn that offered: its requester and the steer
	// authors whose text reached it. Nobody else in the thread confirms it.
	var requesters []TaskRequester
	if ref.Requester != nil {
		requesters = append(requesters, *ref.Requester)
	}
	requesters = append(requesters, ref.SteerAuthors...)
	rec.Offer = &ConfirmOffer{
		ID:         randHex(confirmOfferIDBytes),
		TaskID:     taskID,
		Summary:    summary,
		Requesters: requesters,
		Created:    now,
		Expires:    g.offerExpiry(now),
	}
	g.log.Info("confirm offer recorded", "conversation", rec.Key, lib.LogKeyTask, taskID, correlationAttr(ref.CorrelationID),
		"offer", rec.Offer.ID, "expires", rec.Offer.Expires, "replaced", replaced)
	return rest
}

// mayConfirm reports whether author may confirm offer: one of the people
// who asked for the turn that made it (ConfirmOffer.Requesters), on every
// backend. Not the thread's requesters at large, as for Stop (mayStop): a
// confirm grants a write permit for that turn's change, so another author
// in the thread, a later asker or a session author, may not grant it. An
// offer that holds nobody (its task's requester was cleared) is confirmed
// by nobody.
func mayConfirm(offer *ConfirmOffer, author TaskRequester) bool {
	return author.Subject != "" && slices.Contains(offer.Requesters, author)
}

// confirmRefusal says why msg, a confirm from presser, may not spend rec's
// offer at now, and "" when it may: the record holds an offer, the press
// names it, its summary was posted in the conversation (SummaryPosted), it
// is unused and unexpired, and the presser may confirm (mayConfirm). The reason is for the log alone; the presser is told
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
	case !offer.SummaryPosted:
		return "the offer's summary was never posted here"
	case offer.Used:
		return "offer already used"
	case !now.Before(offer.Expires):
		return "offer expired"
	case !mayConfirm(offer, presser):
		return "not a requester of the offer's turn"
	}
	return ""
}

// admitConfirm holds a confirm (IntentConfirm, from any backend but the
// console's frame) to its offer, and reports whether its turn may go on: the
// press names rec's offer, whose whole summary was posted in the
// conversation, which is unused and unexpired, and the presser is
// one of the people who asked for the turn that made it (confirmRefusal).
// It only checks: admitted, the turn carries the offer's id
// (InboundMessage.confirmOffer) and asks for the offer's summary, whatever
// text it carried (askForOffer), and the offer is spent only once every
// other check the turn meets has passed, just before its task is submitted
// (spendOffer). A turn refused after this (its route, its tier, the session
// cap, a pod that would not start) leaves the offer live, and a turn parked
// at the session cap is held to it again when it is delivered again.
// Refused here, nothing is submitted and nothing steered: the presser is
// told noticeConfirmRefused, privately where the backend can
// (tellsRefusedPresser, as a refused Stop press is on Google Chat), and in a
// plain post otherwise.
func (g *Gateway) admitConfirm(rec *SessionRecord, msg *InboundMessage, backend string) bool {
	presser := TaskRequester{Backend: backend, Subject: requesterSubject(g.ps, backend, msg.AuthorID)}
	if why := confirmRefusal(rec, *msg, presser, time.Now().UTC()); why != "" {
		g.log.Info("confirm refused", "backend", backend, "conversation", rec.Key, "reason", why)
		g.tellConfirmRefused(rec.Key, *msg, backend, noticeTurnNotStarted+noticeConfirmRefused)
		return false
	}
	msg.confirmOffer = rec.Offer.ID
	askForOffer(msg, rec.Offer)
	g.log.Info("confirm admitted", "backend", backend, "conversation", rec.Key, "offer", rec.Offer.ID)
	return true
}

// spendOffer marks the offer an admitted confirm named used, and writes the
// record, before the confirm's task is submitted: so a double press can't
// confirm twice. It is called once every check the turn meets has passed,
// just before startTask. It reports false, with the offer left unspent and
// the presser told noticeConfirmNotRecorded, when the offer is no longer the
// one admitted or is no longer live, or the record does not take the write;
// the turn then starts nothing.
func (g *Gateway) spendOffer(ctx context.Context, rec *SessionRecord, msg InboundMessage, backend string) bool {
	offer := rec.Offer
	if offer == nil || offer.ID != msg.confirmOffer || !offer.live(time.Now().UTC()) {
		g.log.Info("confirm refused: its offer is no longer live", "backend", backend, "conversation", rec.Key)
		g.tellConfirmRefused(rec.Key, msg, backend, noticeTurnNotStarted+noticeConfirmRefused)
		return false
	}
	offer.Used, offer.UsedBy = true, msg.MessageID
	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		// Not spent: the press is refused and the presser told to press
		// again, so the record the turn writes at its end must not carry
		// the offer as used.
		offer.Used, offer.UsedBy = false, ""
		g.log.Error("confirm refused: the offer could not be marked used", "conversation", rec.Key, "offer", offer.ID, "err", err)
		g.tellConfirmRefused(rec.Key, msg, backend, noticeTurnNotStarted+noticeConfirmNotRecorded)
		return false
	}
	g.log.Info("confirm offer spent", "backend", backend, "conversation", rec.Key, "offer", offer.ID)
	return true
}

// unspendOffer puts back the spend of a confirm whose task did not start
// (startTask returned no task), and writes the record: only the spend this
// message made (UsedBy), never another press's. The offer stays live for a
// press that may start, as a turn refused before the spend leaves it. A
// write that fails leaves it spent, in memory as on the bucket, which fails
// closed.
func (g *Gateway) unspendOffer(ctx context.Context, rec *SessionRecord, msg InboundMessage) {
	offer := rec.Offer
	if offer == nil || offer.ID != msg.confirmOffer || !offer.Used || offer.UsedBy != msg.MessageID {
		return
	}
	offer.Used, offer.UsedBy = false, ""
	if err := withRetry(ctx, kvRetryAttempts, func() error { return g.reg.Put(ctx, rec) }); err != nil {
		offer.Used, offer.UsedBy = true, msg.MessageID
		g.log.Error("confirm offer left spent: its task did not start and the record did not take the put-back", "conversation", rec.Key, "offer", offer.ID, "err", err)
		return
	}
	g.log.Info("confirm offer put back: its task did not start", "conversation", rec.Key, "offer", offer.ID)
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
// for the eval case that confirms without an offer
// (cluster-profile-confirmed-pdb-pull-request) until a follow-up to the
// persona's marker (#4429 PR 3) makes an offer id required there; a confirm
// that names an offer is always held to it.
func (g *Gateway) legacyInjectConfirm(msg InboundMessage, backend string) bool {
	return g.cfg.InjectConfirm && backend == injectBackend && msg.OfferID == ""
}

// askForOffer makes a confirm's ask the offer's own summary, whatever text or
// quote the press carried: what the presser confirms is what the agent
// offered, never other text sent beside the offer's id.
func askForOffer(msg *InboundMessage, offer *ConfirmOffer) {
	msg.Text, msg.Quoted = offer.Summary, ""
}
