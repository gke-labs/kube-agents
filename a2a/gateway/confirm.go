package gateway

// A gateway-owned confirm of an exact proposed change (I-453): a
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
	"sort"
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
	proposalCardMax = 2000
	// proposalConfirmPrefix and proposalCancelPrefix begin the two buttons'
	// replies, which the gateway reads back (parseProposalAnswer).
	proposalConfirmPrefix = "Confirm proposal "
	proposalCancelPrefix  = "Cancel proposal "

	proposalOpen       = "open"
	proposalUsed       = "used"
	proposalCancelled  = "cancelled"
	proposalSuperseded = "superseded"
	proposalVoided     = "voided"
)

// The card's fixed words. The field values are the proposal's; nothing else
// on the card comes from anywhere but here.
const (
	proposalConfirmLabel   = "Confirm"
	proposalCancelLabel    = "Cancel"
	proposalExpiresLine    = "This proposal lapses at %s UTC. Only the person who asked can confirm it."
	proposalNotYoursNotice = "Only the person who asked for this change can confirm or cancel it."
	proposalLapsedLine     = "ℹ️ This proposal lapsed before it was confirmed. Nothing was changed."
	proposalCancelledLine  = "❎ Cancelled. Nothing was changed."
	proposalReplacedLine   = "ℹ️ Replaced by a newer proposal. Nothing was changed."
	proposalVoidedLine     = "ℹ️ Withdrawn: the conversation was reset or stopped. Nothing was changed."
	proposalGoneNotice     = "That proposal has lapsed, been answered, or been replaced. Nothing was changed."
	proposalFailedLine     = "⚠️ Not applied: the change could not be recorded. Nothing was changed."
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
	Created      time.Time     `json:"created"`
	Expires      time.Time     `json:"expires"`
	State        string        `json:"state"`
}

// ProposalLabels is how a kind names its card and fields: Headline is the
// card's question, Keys a display label per canonical path (an array's path
// labels each element, numbered). A path with no label shows as itself.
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
func (g *Gateway) RegisterProposalKind(kind ProposalKind, hook CommitHook, labels func(canonical []byte) ProposalLabels) {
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
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	return string(kind) + "-" + hex.EncodeToString(b[:]), nil
}

// Propose records canonical, the exact change of kind that requester asked
// for in conversation (from task taskID), and posts its card there. It
// returns the proposal's id. A proposal already open for kind in the
// conversation is superseded, and its card says so.
func (g *Gateway) Propose(ctx context.Context, kind ProposalKind, requester TaskRequester, taskID, conversation string, canonical []byte) (string, error) {
	entry, ok := g.proposalKind(kind)
	if !ok {
		return "", fmt.Errorf("proposal kind %q is not registered", kind)
	}
	if requester.Backend == "" || requester.Subject == "" || conversation == "" {
		return "", &ProposalRefusedError{Reason: "the change names no requester or conversation to ask in"}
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
	if errors.Is(err, ErrTextOnly) || errors.Is(err, ErrLayoutRefused) {
		// A backend that draws no buttons: the card's text names the two
		// replies, typed, which reach answerProposal the same way.
		msgID, err = g.adapter.PostMessage(conversation, OutMessage{Text: card.Text})
	}
	if err != nil {
		return "", fmt.Errorf("post the confirm card: %w", err)
	}
	p.MessageID = msgID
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
		if !errors.Is(err, jetstream.ErrKeyExists) && !isWrongLastSequence(err) {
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
	g.log.Info("proposal recorded", "kind", kind, "proposal", id, "conversation", conversation, "task", taskID, "hash", p.Hash)
	return id, nil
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

// isWrongLastSequence is a compare-and-set that lost: the key moved since
// it was read.
func isWrongLastSequence(err error) bool {
	var apiErr *jetstream.APIError
	return errors.As(err, &apiErr) && apiErr.ErrorCode == jetstream.JSErrCodeStreamWrongLastSequence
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
	kind, _, found := strings.Cut(id, "-")
	if !found || kind == "" || strings.ContainsAny(id, " \t\n") {
		return "", false, false
	}
	return id, confirm, true
}

// answerProposal takes a press of a proposal's Confirm or Cancel in
// conversation from presser. A press is never authority: it names an id,
// and the record decides who may answer and what is applied.
func (g *Gateway) answerProposal(ctx context.Context, conversation string, presser TaskRequester, msg InboundMessage, backend, id string, confirm bool) {
	kindName, _, _ := strings.Cut(id, "-")
	kind := ProposalKind(kindName)
	entry, ok := g.proposalKind(kind)
	if !ok {
		g.post(conversation, proposalGoneNotice)
		return
	}
	kv, err := g.proposalStore(ctx)
	if err != nil {
		g.log.Warn("proposal answer: no proposals bucket", "conversation", conversation, "err", err)
		g.post(conversation, proposalGoneNotice)
		return
	}
	key := proposalKey(kind, conversation)
	p, rev, err := readProposal(ctx, kv, key)
	if err != nil {
		g.log.Warn("proposal answer: read failed", "conversation", conversation, "err", err)
		return
	}
	if p == nil || p.ID != id || p.State != proposalOpen || p.Conversation != conversation {
		g.post(conversation, proposalGoneNotice)
		return
	}
	if presser != p.Requester {
		g.tellProposalPresser(conversation, msg, backend)
		g.log.Info("proposal answer refused: not the requester", "proposal", id, "conversation", conversation)
		return
	}
	if !g.proposalNow().Before(p.Expires) {
		p.State = proposalVoided
		g.putProposal(ctx, kv, key, *p, rev)
		g.editLine(conversation, p.MessageID, proposalLapsedLine, "")
		return
	}
	next := *p
	if confirm {
		next.State = proposalUsed
	} else {
		next.State = proposalCancelled
	}
	if !g.putProposal(ctx, kv, key, next, rev) {
		// Another press, or a newer proposal, took it first.
		g.post(conversation, proposalGoneNotice)
		return
	}
	if !confirm {
		g.editLine(conversation, p.MessageID, proposalCancelledLine, "")
		g.log.Info("proposal cancelled", "proposal", id, "conversation", conversation)
		return
	}
	sum := sha256.Sum256(p.Canonical)
	if hex.EncodeToString(sum[:]) != p.Hash {
		g.log.Error("proposal refused: stored change does not match its hash", "proposal", id, "conversation", conversation)
		g.editLine(conversation, p.MessageID, proposalFailedLine, "")
		return
	}
	out := entry.hook(ctx, *p)
	line := strings.TrimSpace(out.Line)
	if line == "" {
		line = proposalFailedLine
		if out.Done {
			line = "✅ Done."
		}
	}
	g.editLine(conversation, p.MessageID, line, "")
	g.log.Info("proposal confirmed", "proposal", id, "conversation", conversation, "applied", out.Done, "hash", p.Hash)
}

// putProposal writes p at key over revision rev, reporting whether it won.
func (g *Gateway) putProposal(ctx context.Context, kv jetstream.KeyValue, key string, p Proposal, rev uint64) bool {
	raw, err := json.Marshal(p)
	if err != nil {
		return false
	}
	if _, err := kv.Update(ctx, key, raw, rev); err != nil {
		if !isWrongLastSequence(err) {
			g.log.Warn("proposal write failed", "proposal", p.ID, "err", err)
		}
		return false
	}
	return true
}

// tellProposalPresser tells a presser who is not the requester why nothing
// happened: privately where the backend can, else in the conversation. The
// card is left as it is.
func (g *Gateway) tellProposalPresser(conversation string, msg InboundMessage, backend string) {
	if poster, ok := g.adapter.(PrivatePoster); ok && msg.Viewer != "" {
		if err := poster.PostPrivate(conversation, msg.Viewer, proposalNotYoursNotice); err == nil {
			return
		}
	}
	g.post(conversation, proposalNotYoursNotice)
}

// voidProposals withdraws every open proposal in conversation (a /new or a
// stop): each card says so, and a later press finds nothing to confirm.
func (g *Gateway) voidProposals(ctx context.Context, conversation string) {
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
		if err != nil || p == nil || p.State != proposalOpen {
			continue
		}
		next := *p
		next.State = proposalVoided
		if g.putProposal(ctx, kv, key, next, rev) && p.MessageID != "" {
			g.editLine(conversation, p.MessageID, proposalVoidedLine, "")
		}
	}
}

// proposalField is one leaf of a proposal's canonical JSON: its dotted path
// (an array element as path[i]) and its value as text.
type proposalField struct {
	Path  string
	Index int // -1 outside an array
	Value string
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
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return &ProposalRefusedError{Reason: "the change is not valid JSON"}
		}
		key, _ := tok.(string)
		if err := proposalTextOK("a field name", key); err != nil {
			return err
		}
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
	return nil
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
			return nil
		}
		return &ProposalRefusedError{Reason: "the change is not valid JSON"}
	case string:
		if err := proposalTextOK(path, v); err != nil {
			return err
		}
		*out = append(*out, proposalField{Path: path, Index: index, Value: v})
	case json.Number:
		*out = append(*out, proposalField{Path: path, Index: index, Value: v.String()})
	case bool:
		*out = append(*out, proposalField{Path: path, Index: index, Value: fmt.Sprint(v)})
	case nil:
		*out = append(*out, proposalField{Path: path, Index: index, Value: "(none)"})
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
	for _, r := range s {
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
		case r == 0x115F || r == 0x1160 || r == 0x3164 || r == 0xFFA0 || r == 0x2800:
			return refuse(fmt.Sprintf("an invisible filler (U+%04X)", r))
		case !unicode.In(r, unicode.L, unicode.M, unicode.N, unicode.P, unicode.S, unicode.Zs):
			return refuse(fmt.Sprintf("an unassigned character (U+%04X)", r))
		}
	}
	return nil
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
		label := f.Path
		if l, ok := labels.Keys[f.Path]; ok && strings.TrimSpace(l) != "" {
			label = l
		}
		if f.Index >= 0 {
			label = fmt.Sprintf("%s [%d]", label, f.Index+1)
		}
		fmt.Fprintf(&b, "*%s*\n```\n%s\n```\n", escapeProposalLabel(label), f.Value)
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
	text := headline + "\n\n" + body + "\n" + note + "\n\nReply \"" + proposalConfirmPrefix + id + "\" to confirm, or \"" + proposalCancelPrefix + id + "\" to cancel."
	return OutMessage{Text: text, Chat: msg}, nil
}

// escapeProposalLabel keeps a label to plain text on the card: it is a
// kind's own word or a canonical path, never formatting.
func escapeProposalLabel(s string) string {
	return strings.NewReplacer("*", "", "_", " ", "`", "", "\n", " ").Replace(s)
}
