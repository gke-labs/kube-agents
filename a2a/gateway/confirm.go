package gateway

// A gateway-owned confirm of an exact proposed change: a
// conversation's agent asks, through a tool whose handler runs here, for a
// change the person must confirm first (a schedule's create or update). The
// gateway records the exact change, hashed, single use, with its requester
// and an expiry (Propose), and posts its own card with Confirm and Cancel as
// gateway-owned choices (chatmsg.Choice.Gateway, #8959). The card is composed
// here from the change's canonical bytes, every field in full, never from the
// model's words. A press reaches the gateway as the presser's message
// (answerProposal): only the requester's press counts, the record is consumed
// by a compare-and-set, and the kind's commit hook is handed the stored bytes,
// so what is written is what was shown and hashed.
//
// What it is not: the approval prompt of mutation escalation (#1724). No
// approval history is shown and no drip of approvals is detected; a kind is a
// commit hook and its labels, which is where that would generalize.

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
	"github.com/nats-io/nats.go/jetstream"
)

// ProposalKind names what a proposal changes, and so which commit hook
// applies it.
type ProposalKind string

// ProposalSchedule is a schedule's create or update (scheduling-on-profiles.md
// section 6).
const ProposalSchedule ProposalKind = "schedule"

const (
	// proposalTTL is how long a proposal waits for its requester's confirm.
	proposalTTL = 15 * time.Minute
	// proposalCardMax bounds the card's field block: a proposal that does
	// not fit is refused, never shown in part.
	proposalCardMax = 1800
	// proposalBytesMax bounds the canonical bytes themselves, well inside
	// the bucket's 64KiB value once stored (base64 in the record).
	proposalBytesMax = 16 << 10
	// proposalLinesMax bounds a value's lines, so none hides below a fold.
	proposalLinesMax = 40
	// proposalConfirmPrefix and proposalCancelPrefix begin the two buttons'
	// replies, which the gateway reads back (parseProposalAnswer).
	proposalConfirmPrefix = "Confirm proposal "
	proposalCancelPrefix  = "Cancel proposal "
	// proposalIDRandomBytes is a proposal id's random part, written after
	// its kind as proposalIDHexLen lowercase hex digits.
	proposalIDRandomBytes = 16
	proposalIDHexLen      = 2 * proposalIDRandomBytes
	// proposalCodeLen is how many characters of a proposal's random id its
	// text card prints for the typed reply: enough to tell it from the
	// conversation's previous proposal, short enough to type.
	proposalCodeLen = 6
	// proposalCodePrefix marks a parsed short code, as against a full id.
	proposalCodePrefix = "code:"

	proposalOpen      = "open"
	proposalUsed      = "used"
	proposalCancelled = "cancelled"
	proposalVoided    = "voided"
)

// The card's fixed words. The field values are the proposal's; nothing else
// on the card comes from anywhere but here.
const (
	proposalConfirmLabel       = "Confirm"
	proposalCancelLabel        = "Cancel"
	proposalExpiresLine        = "This proposal lapses in 15 minutes, at %s UTC. Only the person who asked can confirm it."
	proposalNotYoursNotice     = "Only the person who asked for this change can confirm or cancel it."
	proposalLapsedLine         = "ℹ️ This proposal lapsed before it was confirmed. Nothing was changed. Ask again for a new one."
	proposalCancelledLine      = "❎ Cancelled. Nothing was changed."
	proposalReplacedLine       = "ℹ️ Replaced by a newer proposal. Nothing was changed."
	proposalVoidedLine         = "ℹ️ Withdrawn: the conversation was reset or stopped. Nothing was changed."
	proposalGoneNotice         = "That proposal has lapsed, been answered, or been replaced. Nothing was changed. Ask again if you still want the change."
	proposalFailedLine         = "⚠️ This proposal could not be recorded, so it cannot be confirmed. Nothing was changed."
	proposalUncheckedLine      = "⚠️ The proposal could not be checked just now. Nothing was changed. Press the button again in a moment."
	proposalPressTheCardNotice = "To confirm or cancel, press the button on the proposal itself. Nothing was changed."
)

// ErrProposalsUnavailable is Propose's answer on a bus with no proposals
// bucket (an older provisioning): the change cannot be confirmed, so the
// caller refuses it, as before the bucket existed.
var ErrProposalsUnavailable = errors.New("confirming a change is not available on this install yet")

// ProposalRefusedError is a proposal the gateway will not put to a person:
// one whose card could not show it whole and as it is. Reason is one plain
// line for the caller to pass on.
type ProposalRefusedError struct{ Reason string }

func (e *ProposalRefusedError) Error() string { return "proposal refused: " + e.Reason }

// Proposal is one stored proposal: the exact change (Canonical) and its
// sha256 (Hash), who may confirm it, where it was asked, the card that shows
// it, and when it lapses.
type Proposal struct {
	ID           string        `json:"id"`
	Kind         ProposalKind  `json:"kind"`
	Hash         string        `json:"hash"`
	Canonical    []byte        `json:"canonical"`
	Requester    TaskRequester `json:"requester"`
	TaskID       string        `json:"taskId"`
	Conversation string        `json:"conversation"`
	MessageID    string        `json:"messageId,omitempty"`
	// TextCard is a card posted as text, on a backend that drew no
	// buttons: only there does a typed reply count as a press.
	TextCard bool      `json:"textCard,omitempty"`
	Created  time.Time `json:"created"`
	Expires  time.Time `json:"expires"`
	State    string    `json:"state"`
}

// ProposalLabels is how a kind names its card and fields: Headline is the
// card's question, Keys a display label per canonical path (an array's path
// labels each element, numbered). A field with no label is refused.
type ProposalLabels struct {
	Headline string
	Keys     map[string]string
}

// CommitOutcome is a commit hook's result: whether the change was made, and
// one plain line the card is edited to.
type CommitOutcome struct {
	Done bool
	Line string
}

// CommitHook applies a confirmed proposal. It is called once, with the
// stored proposal, only after its hash matched, its requester pressed and the
// record was consumed. It stamps any creator from p.Requester.
type CommitHook func(ctx context.Context, p Proposal) CommitOutcome

type proposalKindEntry struct {
	hook   CommitHook
	labels func(canonical []byte) ProposalLabels
}

// proposalKinds holds each registered kind's hook and labels.
type proposalKinds struct {
	mu    sync.Mutex
	kinds map[ProposalKind]proposalKindEntry
}

// RegisterProposalKind makes kind proposable: hook applies a confirmed
// proposal, labels names its card. Registering a kind twice replaces it.
// A kind is lowercase ASCII letters, the shape a press's proposal id is
// read back with (proposalIDShape); any other kind panics here, at
// startup, rather than draw buttons no press could answer.
func (g *Gateway) RegisterProposalKind(kind ProposalKind, hook CommitHook, labels func(canonical []byte) ProposalLabels) {
	if !proposalIDShape(string(kind) + "-" + strings.Repeat("0", proposalIDHexLen)) {
		panic(fmt.Sprintf("proposal kind %q is not lowercase ASCII letters", kind))
	}
	g.proposals.mu.Lock()
	defer g.proposals.mu.Unlock()
	if g.proposals.kinds == nil {
		g.proposals.kinds = map[ProposalKind]proposalKindEntry{}
	}
	g.proposals.kinds[kind] = proposalKindEntry{hook: hook, labels: labels}
}

func (g *Gateway) proposalKind(kind ProposalKind) (proposalKindEntry, bool) {
	g.proposals.mu.Lock()
	defer g.proposals.mu.Unlock()
	e, ok := g.proposals.kinds[kind]
	return e, ok
}

func (g *Gateway) registeredProposalKinds() []ProposalKind {
	g.proposals.mu.Lock()
	defer g.proposals.mu.Unlock()
	out := make([]ProposalKind, 0, len(g.proposals.kinds))
	for k := range g.proposals.kinds {
		out = append(out, k)
	}
	sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	return out
}

// proposalNow is the clock a proposal's expiry is read against.
func (g *Gateway) proposalNow() time.Time {
	if g.proposalClock != nil {
		return g.proposalClock()
	}
	return time.Now()
}

// proposalKey is where a conversation's open proposal of kind lives: one per
// conversation and kind, so a newer one supersedes it.
func proposalKey(kind ProposalKind, conversation string) string {
	sum := sha256.Sum256([]byte(conversation))
	return string(kind) + "." + hex.EncodeToString(sum[:16])
}

// proposalStore binds the proposals bucket, or reports it absent.
func (g *Gateway) proposalStore(ctx context.Context) (jetstream.KeyValue, error) {
	if g.proposalKV != nil {
		return g.proposalKV, nil
	}
	if g.client == nil {
		return nil, ErrProposalsUnavailable
	}
	kv, err := g.client.KV(ctx, lib.ScheduleProposalsBucket)
	if errors.Is(err, jetstream.ErrBucketNotFound) {
		return nil, ErrProposalsUnavailable
	}
	return kv, err
}

// newProposalID is kind, a hyphen and 128 random bits: the kind travels in
// the button's reply, so a press finds its record by conversation and kind.
func newProposalID(kind ProposalKind) (string, error) {
	var b [proposalIDRandomBytes]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return string(kind) + "-" + hex.EncodeToString(b[:]), nil
}

// Propose records canonical, the exact change of kind that requester asked
// for in conversation (from task taskID), and posts its card there. It
// returns a handle for the caller's result: the sha256 of canonical, which
// names the change and carries nothing a press could use. The proposal's
// id, whose random part the buttons' replies and a text card's code are
// drawn from, never leaves the gateway, so a tool result cannot hand the
// model the code. A proposal already open for kind in the conversation is
// superseded, and its card says so.
func (g *Gateway) Propose(ctx context.Context, kind ProposalKind, requester TaskRequester, taskID, conversation string, canonical []byte) (string, error) {
	entry, ok := g.proposalKind(kind)
	if !ok {
		return "", fmt.Errorf("proposal kind %q is not registered", kind)
	}
	if requester.Backend == "" || requester.Subject == "" || conversation == "" {
		return "", &ProposalRefusedError{Reason: "the change names no requester or conversation to ask in"}
	}
	if len(canonical) > proposalBytesMax {
		return "", &ProposalRefusedError{Reason: fmt.Sprintf("the change is too large to confirm (%d bytes, at most %d)", len(canonical), proposalBytesMax)}
	}
	fields, err := proposalFields(canonical)
	if err != nil {
		return "", err
	}
	labels := entry.labels(canonical)
	now := g.proposalNow().UTC()
	expires := now.Add(proposalTTL)
	id, err := newProposalID(kind)
	if err != nil {
		return "", err
	}
	card, err := proposalCard(labels, fields, id, expires)
	if err != nil {
		return "", err
	}
	kv, err := g.proposalStore(ctx)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(canonical)
	p := Proposal{ID: id, Kind: kind, Hash: hex.EncodeToString(sum[:]), Canonical: canonical, Requester: requester,
		TaskID: taskID, Conversation: conversation, Created: now, Expires: expires, State: proposalOpen}
	msgID, err := g.adapter.PostMessage(conversation, card)
	textCard := false
	switch {
	case errors.Is(err, ErrTextOnly):
		// A backend that draws no buttons: the card as text, naming the two
		// replies to type, which reach answerProposal the same way.
		msgID, err = g.adapter.PostMessage(conversation, OutMessage{Text: proposalTextCard(card.Text, id)})
		textCard = true
	case errors.Is(err, ErrLayoutRefused):
		// A backend that draws buttons refused this card: never fall back to
		// typed confirms there, where a look-alike could stand in.
		return "", &ProposalRefusedError{Reason: "the chat backend refused to draw the confirm card"}
	}
	if err != nil {
		return "", fmt.Errorf("post the confirm card: %w", err)
	}
	p.MessageID = msgID
	p.TextCard = textCard
	key := proposalKey(kind, conversation)
	var replaced *Proposal
	for attempt := 0; attempt < 3; attempt++ {
		prev, rev, err := readProposal(ctx, kv, key)
		if err != nil {
			g.editLine(conversation, msgID, proposalFailedLine, "")
			return "", err
		}
		raw, err := json.Marshal(p)
		if err != nil {
			return "", err
		}
		if prev == nil {
			_, err = kv.Create(ctx, key, raw)
		} else {
			_, err = kv.Update(ctx, key, raw, rev)
		}
		if err == nil {
			if prev != nil && prev.State == proposalOpen && prev.Expires.After(now) {
				replaced = prev
			}
			break
		}
		if !isRevisionConflict(err) {
			g.editLine(conversation, msgID, proposalFailedLine, "")
			return "", fmt.Errorf("record the proposal: %w", err)
		}
		if attempt == 2 {
			g.editLine(conversation, msgID, proposalFailedLine, "")
			return "", fmt.Errorf("record the proposal: %w", err)
		}
	}
	if replaced != nil && replaced.MessageID != "" {
		g.editLine(conversation, replaced.MessageID, proposalReplacedLine, "")
	}
	g.log.Info("proposal recorded", "kind", kind, "proposal", id, "conversation", conversation, lib.LogKeyTask, taskID, "hash", p.Hash)
	return p.Hash, nil
}

// readProposal reads key, nil with revision 0 when it holds nothing.
func readProposal(ctx context.Context, kv jetstream.KeyValue, key string) (*Proposal, uint64, error) {
	e, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil, 0, nil
	}
	if err != nil {
		return nil, 0, fmt.Errorf("read the proposal: %w", err)
	}
	var p Proposal
	if err := json.Unmarshal(e.Value(), &p); err != nil {
		// Unreadable: treated as nothing open, and overwritten by revision.
		return &Proposal{State: proposalVoided}, e.Revision(), nil
	}
	return &p, e.Revision(), nil
}

// parseProposalAnswer reads a message as a press of a proposal's button:
// its id and whether it confirms.
func parseProposalAnswer(text string) (id string, confirm, ok bool) {
	t := strings.TrimSpace(text)
	hasPrefix := func(prefix string) bool {
		return len(t) >= len(prefix) && strings.EqualFold(t[:len(prefix)], prefix)
	}
	switch {
	case hasPrefix(proposalConfirmPrefix):
		id, confirm = strings.TrimSpace(t[len(proposalConfirmPrefix):]), true
	case hasPrefix(proposalCancelPrefix):
		id = strings.TrimSpace(t[len(proposalCancelPrefix):])
	default:
		return "", false, false
	}
	if proposalCodeShape(id) {
		// A text card's typed reply: the code printed on that card, which
		// names the one proposal it showed (resolved in answerProposal).
		return proposalCodePrefix + strings.ToUpper(id), confirm, true
	}
	if !proposalIDShape(id) {
		return "", false, false
	}
	return id, confirm, true
}

// proposalCode is the short code a text card prints for proposal id.
func proposalCode(id string) string {
	i := strings.LastIndexByte(id, '-')
	return strings.ToUpper(id[i+1 : i+1+proposalCodeLen])
}

// proposalCodeShape is a typed short code: proposalCodeLen hex digits.
func proposalCodeShape(s string) bool {
	if len(s) != proposalCodeLen {
		return false
	}
	for _, r := range strings.ToLower(s) {
		if !(r >= '0' && r <= '9' || r >= 'a' && r <= 'f') {
			return false
		}
	}
	return true
}

// proposalIDShape is newProposalID's shape: a kind of lowercase letters, a
// hyphen and proposalIDHexLen lowercase hex digits. Anything else typed after the words
// is an ordinary message, not a press.
func proposalIDShape(id string) bool {
	i := strings.LastIndexByte(id, '-')
	if i <= 0 || len(id)-i-1 != proposalIDHexLen {
		return false
	}
	for _, r := range id[:i] {
		if r < 'a' || r > 'z' {
			return false
		}
	}
	for _, r := range id[i+1:] {
		if !(r >= '0' && r <= '9' || r >= 'a' && r <= 'f') {
			return false
		}
	}
	return true
}

// proposalIDKind is the kind an id was minted for.
func proposalIDKind(id string) ProposalKind {
	return ProposalKind(id[:strings.LastIndexByte(id, '-')])
}

// answerProposal takes a press of a proposal's Confirm or Cancel in
// conversation from presser. A press is never authority: it names an id,
// and the record decides who may answer and what is applied.
func (g *Gateway) answerProposal(ctx context.Context, conversation string, presser TaskRequester, msg InboundMessage, backend, id string, confirm bool) {
	kv, err := g.proposalStore(ctx)
	if err != nil {
		g.log.Warn("proposal answer: no proposals bucket", "conversation", conversation, "err", err)
		g.post(conversation, proposalUncheckedLine)
		return
	}
	if code, ok := strings.CutPrefix(id, proposalCodePrefix); ok {
		// A text card's typed code: the conversation's open proposal whose
		// card printed it. A newer proposal has another code, so a reply
		// typed for one card never confirms a card the person didn't read.
		if id = g.openProposalID(ctx, kv, conversation, code); id == "" {
			g.tellPresserOnly(conversation, msg, proposalGoneNotice)
			return
		}
	}
	kind := proposalIDKind(id)
	entry, ok := g.proposalKind(kind)
	if !ok {
		g.tellPresserOnly(conversation, msg, proposalGoneNotice)
		return
	}
	key := proposalKey(kind, conversation)
	p, rev, err := readProposal(ctx, kv, key)
	if err != nil {
		g.log.Warn("proposal answer: read failed", "conversation", conversation, "err", err)
		g.post(conversation, proposalUncheckedLine)
		return
	}
	if p == nil || p.ID != id || p.State != proposalOpen || p.Conversation != conversation {
		if p != nil && p.ID == id && p.State == proposalUsed && presser == p.Requester {
			// The requester's own second press: the card already says
			// what happened.
			return
		}
		g.tellAboutProposal(conversation, msg, presser, p, proposalGoneNotice)
		return
	}
	if !p.TextCard && (msg.GatewayPressOn == "" || msg.GatewayPressOn != p.MessageID) {
		// A card with buttons is answered only by a press on that card: a
		// typed copy of its reply, or a button on another message whose
		// reply looks like it (one a model could have drawn), is refused.
		g.tellAboutProposal(conversation, msg, presser, p, proposalPressTheCardNotice)
		g.log.Info("proposal answer refused: not a press on its card", "proposal", id, "conversation", conversation, taskAttr(p.TaskID))
		return
	}
	if presser != p.Requester {
		g.tellPresserOnly(conversation, msg, proposalNotYoursNotice)
		g.log.Info("proposal answer refused: not the requester", "proposal", id, "conversation", conversation, taskAttr(p.TaskID))
		return
	}
	if !g.proposalNow().Before(p.Expires) {
		p.State = proposalVoided
		_, _ = g.putProposal(ctx, kv, key, *p, rev)
		g.settleProposal(conversation, p, proposalLapsedLine)
		return
	}
	next := *p
	if confirm {
		next.State = proposalUsed
	} else {
		next.State = proposalCancelled
	}
	if won, err := g.putProposal(ctx, kv, key, next, rev); !won {
		if err != nil {
			// A store error may hide a write that landed: only a record
			// still open is worth pressing again.
			if again, _, rerr := readProposal(ctx, kv, key); rerr == nil && again != nil && again.ID == id && again.State == proposalOpen {
				g.post(conversation, proposalUncheckedLine)
			}
		}
		// Otherwise another press of the requester's, or a newer proposal,
		// took it first: nothing to say.
		return
	}
	if !confirm {
		g.settleProposal(conversation, p, proposalCancelledLine)
		g.log.Info("proposal cancelled", "proposal", id, "conversation", conversation, taskAttr(p.TaskID))
		return
	}
	sum := sha256.Sum256(p.Canonical)
	if hex.EncodeToString(sum[:]) != p.Hash {
		g.log.Error("proposal refused: stored change does not match its hash", "proposal", id, "conversation", conversation, taskAttr(p.TaskID))
		g.settleProposal(conversation, p, proposalFailedLine)
		return
	}
	// The hook's own work never parks this press as a turn to retry.
	out := entry.hook(withoutParking(ctx), *p)
	line := strings.TrimSpace(out.Line)
	if line == "" {
		line = proposalFailedLine
		if out.Done {
			line = "✅ Done."
		}
	}
	g.settleProposal(conversation, p, line)
	g.log.Info("proposal confirmed", "proposal", id, "conversation", conversation, taskAttr(p.TaskID), "applied", out.Done, "hash", p.Hash)
}

// settleProposal edits the card to its outcome line. A text card's answer
// was a typed reply, so the line is also posted as the answer to it: the
// edit lands on a message posted in an earlier turn, which a door caller
// (the A2A door, the MCP send_message tool) reads only on that turn.
func (g *Gateway) settleProposal(conversation string, p *Proposal, line string) {
	g.editLine(conversation, p.MessageID, line, "")
	if p.TextCard {
		g.post(conversation, line)
	}
}

// putProposal writes p at key over revision rev, reporting whether it won;
// err is a store failure, nil for a compare-and-set another write won.
func (g *Gateway) putProposal(ctx context.Context, kv jetstream.KeyValue, key string, p Proposal, rev uint64) (bool, error) {
	raw, err := json.Marshal(p)
	if err != nil {
		return false, err
	}
	if _, err := kv.Update(ctx, key, raw, rev); err != nil {
		// A compare-and-set another write won, on a single-replica bucket or
		// a replicated one (isRevisionConflict).
		if isRevisionConflict(err) {
			return false, nil
		}
		g.log.Warn("proposal write failed", "proposal", p.ID, taskAttr(p.TaskID), "err", err)
		return false, err
	}
	return true, nil
}

// tellAboutProposal tells a presser why their press changed nothing: in the
// conversation when they are the proposal's requester (their own control,
// which must not look frozen), and otherwise to them alone (tellPresserOnly).
func (g *Gateway) tellAboutProposal(conversation string, msg InboundMessage, presser TaskRequester, p *Proposal, text string) {
	if p != nil && presser == p.Requester {
		g.post(conversation, text)
		return
	}
	g.tellPresserOnly(conversation, msg, text)
}

// openProposalID is the id of the conversation's open text-card proposal
// whose printed code is code, "" when there is none or more than one.
func (g *Gateway) openProposalID(ctx context.Context, kv jetstream.KeyValue, conversation, code string) string {
	found := ""
	for _, kind := range g.registeredProposalKinds() {
		p, _, err := readProposal(ctx, kv, proposalKey(kind, conversation))
		if err != nil || p == nil || p.State != proposalOpen || !p.TextCard || proposalCode(p.ID) != code {
			continue
		}
		if found != "" {
			return ""
		}
		found = p.ID
	}
	return found
}

// tellPresserOnly tells the presser alone why their press changed nothing,
// where the backend posts to one reader (PrivatePoster), and otherwise says
// nothing in the conversation: a press that is not the requester's, or not
// on the card, concerns the presser only. The card is left as it is.
func (g *Gateway) tellPresserOnly(conversation string, msg InboundMessage, text string) {
	if poster, ok := g.adapter.(PrivatePoster); ok && msg.Viewer != "" {
		if err := poster.PostPrivate(conversation, msg.Viewer, text); err == nil {
			return
		}
	}
	g.log.Info("proposal press not answered: the backend posts no private message", "conversation", conversation)
}

// voidProposals withdraws the open proposals in conversation: every one on
// a /new (by nil by), and on a stop only by's own, so nobody else's stop
// withdraws a person's pending change. Each card says so, and a later press
// finds nothing to confirm.
func (g *Gateway) voidProposals(ctx context.Context, conversation string, by *TaskRequester) {
	kinds := g.registeredProposalKinds()
	if len(kinds) == 0 {
		return
	}
	kv, err := g.proposalStore(ctx)
	if err != nil {
		return
	}
	for _, kind := range kinds {
		key := proposalKey(kind, conversation)
		p, rev, err := readProposal(ctx, kv, key)
		if err != nil {
			g.log.Warn("proposal void: read failed", "conversation", conversation, "err", err)
			continue
		}
		if p == nil || p.State != proposalOpen || (by != nil && *by != p.Requester) {
			continue
		}
		next := *p
		next.State = proposalVoided
		won, err := g.putProposal(ctx, kv, key, next, rev)
		if err != nil {
			g.log.Warn("proposal void: write failed", "proposal", p.ID, "conversation", conversation, taskAttr(p.TaskID), "err", err)
		}
		if won && p.MessageID != "" {
			g.editLine(conversation, p.MessageID, proposalVoidedLine, "")
		}
	}
}

// proposalField is one leaf of a proposal's canonical JSON: its dotted path
// (an array element as path[i]) and its value as text.
type proposalField struct {
	Path   string
	Index  int // -1 outside an array
	Value  string
	String bool // a JSON string, as against a number, true, false or null
}

// proposalFields flattens canonical, a JSON object, into its leaves in order,
// refusing anything a card could not show whole and as it is.
func proposalFields(canonical []byte) ([]proposalField, error) {
	if !utf8.Valid(canonical) {
		return nil, &ProposalRefusedError{Reason: "the change is not valid UTF-8"}
	}
	dec := json.NewDecoder(bytes.NewReader(canonical))
	dec.UseNumber()
	tok, err := dec.Token()
	if err != nil || tok != json.Delim('{') {
		return nil, &ProposalRefusedError{Reason: "the change is not a JSON object"}
	}
	var out []proposalField
	if err := walkProposalObject(dec, "", &out); err != nil {
		return nil, err
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, &ProposalRefusedError{Reason: "the change has data after its JSON object"}
	}
	if len(out) == 0 {
		return nil, &ProposalRefusedError{Reason: "the change is empty"}
	}
	return out, nil
}

func walkProposalObject(dec *json.Decoder, prefix string, out *[]proposalField) error {
	var seen []string
	empty := true
	for dec.More() {
		empty = false
		tok, err := dec.Token()
		if err != nil {
			return &ProposalRefusedError{Reason: "the change is not valid JSON"}
		}
		key, _ := tok.(string)
		if !proposalKeyShape(key) {
			return &ProposalRefusedError{Reason: fmt.Sprintf("the field name %q is not plain letters, digits, - and _", key)}
		}
		for _, k := range seen {
			// A consumer's decoder matches names case aside, and takes the
			// last of two: the card would show one value and write another.
			if strings.EqualFold(k, key) {
				return &ProposalRefusedError{Reason: fmt.Sprintf("the field %q appears twice", key)}
			}
		}
		seen = append(seen, key)
		path := key
		if prefix != "" {
			path = prefix + "." + key
		}
		if err := walkProposalValue(dec, path, -1, out); err != nil {
			return err
		}
	}
	_, err := dec.Token() // '}'
	if err != nil {
		return &ProposalRefusedError{Reason: "the change is not valid JSON"}
	}
	if empty && prefix != "" {
		// An empty object is written too, so the card says so.
		*out = append(*out, proposalField{Path: prefix, Index: -1, Value: "(empty)"})
	}
	return nil
}

// proposalKeyShape is a field name a card can show and every decoder reads
// alike: ASCII letters, digits, '-' and '_', and no dot (which would collide
// with a nested path).
func proposalKeyShape(k string) bool {
	if k == "" {
		return false
	}
	for _, r := range k {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '-' || r == '_') {
			return false
		}
	}
	return true
}

func walkProposalValue(dec *json.Decoder, path string, index int, out *[]proposalField) error {
	tok, err := dec.Token()
	if err != nil {
		return &ProposalRefusedError{Reason: "the change is not valid JSON"}
	}
	switch v := tok.(type) {
	case json.Delim:
		switch v {
		case '{':
			if index >= 0 {
				return &ProposalRefusedError{Reason: fmt.Sprintf("%s holds an object inside a list, which a card cannot show plainly", path)}
			}
			return walkProposalObject(dec, path, out)
		case '[':
			if index >= 0 {
				return &ProposalRefusedError{Reason: fmt.Sprintf("%s holds a list inside a list, which a card cannot show plainly", path)}
			}
			i := 0
			for dec.More() {
				if err := walkProposalValue(dec, path, i, out); err != nil {
					return err
				}
				i++
			}
			if _, err := dec.Token(); err != nil {
				return &ProposalRefusedError{Reason: "the change is not valid JSON"}
			}
			if i == 0 {
				// An empty list is written too, so the card says so.
				*out = append(*out, proposalField{Path: path, Index: -1, Value: "(empty list)"})
			}
			return nil
		}
		return &ProposalRefusedError{Reason: "the change is not valid JSON"}
	case string:
		if err := proposalTextOK(path, v); err != nil {
			return err
		}
		if v == "null" || v == "(empty)" || v == "(empty list)" {
			// Text the card uses for a null, {} or []: a value spelled so
			// would read as one.
			return &ProposalRefusedError{Reason: fmt.Sprintf("%s is the text %q, which a confirm card would show as an empty or missing value", path, v)}
		}
		*out = append(*out, proposalField{Path: path, Index: index, Value: v, String: true})
	case json.Number:
		*out = append(*out, proposalField{Path: path, Index: index, Value: v.String()})
	case bool:
		*out = append(*out, proposalField{Path: path, Index: index, Value: fmt.Sprint(v)})
	case nil:
		*out = append(*out, proposalField{Path: path, Index: index, Value: "null"})
	}
	return nil
}

// proposalTextOK refuses text a card could show differently from its bytes:
// invisible format characters (bidirectional controls, zero-width
// characters), other control characters but a line break or tab, private-use
// and unassigned code points, variation selectors and the invisible fillers,
// and a run of three backticks, which would end the card's code block early.
func proposalTextOK(where, s string) error {
	refuse := func(why string) error {
		return &ProposalRefusedError{Reason: fmt.Sprintf("%s holds %s, which a confirm card would not show as it is", where, why)}
	}
	if strings.Contains(s, "```") {
		return refuse("three backticks in a row")
	}
	if strings.TrimSpace(s) == "" {
		return refuse("nothing but blank space")
	}
	if strings.TrimSpace(s) != s {
		return refuse("leading or trailing blank space, which a card does not show")
	}
	if strings.Contains(s, "\n\n\n") {
		return refuse("more than one blank line in a row, which can push text below the fold")
	}
	if strings.Count(s, "\n") >= proposalLinesMax {
		return refuse(fmt.Sprintf("more than %d lines", proposalLinesMax))
	}
	for _, line := range strings.Split(s, "\n") {
		// Any blank space, not only ASCII: an ideographic space (U+3000),
		// let through between words below, would otherwise end a line, or
		// make a line that looks blank, unseen.
		if strings.TrimRightFunc(line, unicode.IsSpace) != line {
			return refuse("trailing blank space, which a card does not show")
		}
	}
	if strings.Contains(s, "](") || strings.Contains(s, "{{") || proposalAngleLinkRE.MatchString(s) {
		// Link or template markup some backend draws even in a code block,
		// so the card could show words where the value holds a target.
		return refuse("link or template markup")
	}
	if mixedScriptWord(s) {
		return refuse("a word mixing Latin letters with Cyrillic or Greek ones, which can look alike")
	}
	runes := []rune(s)
	for i, r := range runes {
		prev, next := rune(0), rune(0)
		if i > 0 {
			prev = runes[i-1]
		}
		if i+1 < len(runes) {
			next = runes[i+1]
		}
		switch {
		case (r == 0xFE0F || r == 0xFE0E) && (unicode.Is(unicode.So, prev) || next == 0x20E3):
			// An emoji's presentation selector, after the symbol it styles.
			continue
		case r == 0x200D && unicode.Is(unicode.So, prev) && unicode.Is(unicode.So, next):
			// A joiner between two emoji, which draw as one.
			continue
		case r == 0x20E3 && (prev == 0xFE0F || unicode.IsDigit(prev) || prev == '#' || prev == '*'):
			// The keycap mark of an emoji like 1️⃣.
			continue
		case r == 0x3000:
			// The ideographic space CJK input puts between words.
			continue
		}
		switch {
		case r == '\n' || r == '\t':
		case r == utf8.RuneError:
			return refuse("an invalid character")
		case unicode.Is(unicode.Cf, r):
			return refuse(fmt.Sprintf("an invisible formatting character (U+%04X)", r))
		case unicode.IsControl(r):
			return refuse(fmt.Sprintf("a control character (U+%04X)", r))
		case unicode.Is(unicode.Co, r) || unicode.Is(unicode.Cs, r):
			return refuse(fmt.Sprintf("a private-use character (U+%04X)", r))
		case unicode.Is(unicode.Zl, r) || unicode.Is(unicode.Zp, r):
			return refuse(fmt.Sprintf("a line or paragraph separator (U+%04X)", r))
		case unicode.Is(unicode.Zs, r) && r != ' ':
			return refuse(fmt.Sprintf("an unusual space (U+%04X)", r))
		case unicode.Is(unicode.Variation_Selector, r):
			return refuse(fmt.Sprintf("a variation selector (U+%04X)", r))
		case unicode.Is(unicode.Other_Default_Ignorable_Code_Point, r) || r == 0x034F || r == 0x17B4 || r == 0x17B5:
			return refuse(fmt.Sprintf("an invisible character (U+%04X)", r))
		case r >= 0x1D400 && r <= 0x1D7FF || r >= 0xFF01 && r <= 0xFF5E:
			return refuse(fmt.Sprintf("a styled or full-width letter (U+%04X), which looks like a plain one", r))
		case r >= 0x0334 && r <= 0x0338 || r >= 0x20D2 && r <= 0x20D3 || r >= 0x20D8 && r <= 0x20DA || r == 0x20E5 || r == 0x20E6 || r == 0x20EA || r == 0x20EB:
			return refuse(fmt.Sprintf("an overlay mark (U+%04X), which can strike out what it sits on", r))
		case unicode.In(r, unicode.Hebrew, unicode.Arabic, unicode.Syriac, unicode.Thaana, unicode.Nko, unicode.Samaritan, unicode.Mandaic):
			return refuse(fmt.Sprintf("a right-to-left letter (U+%04X), which reorders what is around it", r))
		case r == 0x115F || r == 0x1160 || r == 0x3164 || r == 0xFFA0 || r == 0x2800:
			return refuse(fmt.Sprintf("an invisible filler (U+%04X)", r))
		case !unicode.In(r, unicode.L, unicode.M, unicode.N, unicode.P, unicode.S, unicode.Zs):
			return refuse(fmt.Sprintf("an unassigned character (U+%04X)", r))
		}
	}
	return nil
}

// proposalAngleLinkRE is Slack's and Chat's <target|label> link markup.
var proposalAngleLinkRE = regexp.MustCompile(`<[^<>|]+\|[^<>]*>`)

// mixedScriptWord reports a token (a run between blank spaces, so a host
// name, a path or an address is one token whatever its dots, slashes and
// digits) holding both Latin letters and Cyrillic or Greek ones: the shape of
// a look-alike, a Cyrillic о in prod or google.сом. A Greek letter standing
// alone (π, Δ) or a Russian word beside an English one is no such token.
func mixedScriptWord(s string) bool {
	for _, tok := range strings.FieldsFunc(s, unicode.IsSpace) {
		latin, other := false, false
		for _, r := range tok {
			switch {
			case unicode.Is(unicode.Latin, r):
				latin = true
			case unicode.Is(unicode.Cyrillic, r) || unicode.Is(unicode.Greek, r) || unicode.Is(unicode.Armenian, r):
				other = true
			}
		}
		if latin && other {
			return true
		}
	}
	return false
}

// proposalCard is the card that puts a proposal to its requester: the kind's
// question, every field in full in a code block, the expiry, and the two
// gateway-owned buttons. A proposal too long for one card is refused.
func proposalCard(labels ProposalLabels, fields []proposalField, id string, expires time.Time) (OutMessage, error) {
	headline := strings.TrimSpace(labels.Headline)
	if headline == "" {
		headline = "Confirm this change?"
	}
	var b strings.Builder
	for _, f := range fields {
		label := strings.TrimSpace(labels.Keys[f.Path])
		if label == "" {
			// Every field is named in the person's words, or the change is
			// not put to them: a bare path would be plumbing on the card.
			return OutMessage{}, &ProposalRefusedError{Reason: fmt.Sprintf("the field %s has no label to show it under", f.Path)}
		}
		if f.Index >= 0 {
			label = fmt.Sprintf("%s [%d]", label, f.Index+1)
		}
		fmt.Fprintf(&b, "*%s*\n```\n%s\n```\n", escapeProposalLabel(label), proposalShown(f))
	}
	body := b.String()
	if utf8.RuneCountInString(body) > proposalCardMax {
		return OutMessage{}, &ProposalRefusedError{Reason: fmt.Sprintf("the change is too long to show whole on a confirm card (%d characters, at most %d)", utf8.RuneCountInString(body), proposalCardMax)}
	}
	note := fmt.Sprintf(proposalExpiresLine, expires.UTC().Format("15:04"))
	msg := &chatmsg.Message{Schema: chatmsg.Schema, Headline: headline, Detail: body + "\n" + note,
		Choices: []chatmsg.Choice{
			{Text: proposalConfirmLabel, Reply: proposalConfirmPrefix + id, Primary: true, Gateway: true},
			{Text: proposalCancelLabel, Reply: proposalCancelPrefix + id, Gateway: true},
		}}
	text := headline + "\n\n" + body + "\n" + note
	return OutMessage{Text: text, Chat: msg}, nil
}

// proposalTextCard is a card's text for a backend that draws no buttons: the
// card, then the two replies that answer it, each naming the card's own
// short code (parseProposalAnswer), so a reply binds to the card read.
func proposalTextCard(text, id string) string {
	code := proposalCode(id)
	return text + "\n\nTo confirm, reply \"" + proposalConfirmPrefix + code + "\". To cancel, reply \"" + proposalCancelPrefix + code + "\"."
}

// proposalShown is a field's value as the card shows it: a string that a
// reader would take for a number, true, false or null is quoted, so it is
// told from the literal it looks like.
func proposalShown(f proposalField) string {
	if !f.String {
		return f.Value
	}
	// A string that already starts or ends with a quote is quoted again, so
	// "true" with its quotes is never shown as the quoted form of true.
	if strings.HasPrefix(f.Value, `"`) || strings.HasSuffix(f.Value, `"`) {
		return strconv.Quote(f.Value)
	}
	switch f.Value {
	case "true", "false", "null":
		return strconv.Quote(f.Value)
	}
	var n json.Number
	if json.Unmarshal([]byte(f.Value), &n) == nil {
		return strconv.Quote(f.Value)
	}
	return f.Value
}

// escapeProposalLabel keeps a label to plain text on the card: it is a
// kind's own word or a canonical path, never formatting.
func escapeProposalLabel(s string) string {
	return strings.NewReplacer("*", "", "_", " ", "`", "", "\n", " ").Replace(s)
}
